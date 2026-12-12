"""Qt scanner worker: owns the Scanner and every COM object on one thread.

COM objects are apartment-bound: a DirectShow backend must be created and
used on one thread.  The Qt main thread is an STA and Qt itself is not
thread-safe, so the GUI never touches the scanner.

Instead a single :class:`QThread` owns everything COM related.  It calls
``CoInitialize()`` on its own thread, creates the backend and the
:class:`~filmscan.scanner.Scanner` there, and executes commands received
through a thread-safe queue.  comtypes is imported at module level: the
import itself initializes a COM apartment on the importing
(GUI) thread and registers an atexit uninit, while the worker thread does its
own balanced ``CoInitialize()``/``CoUninitialize()`` pair inside ``run()``.  Status messages,
captures and preview-frame notifications travel back as Qt signals, which are
delivered to the GUI thread as queued events; only plain numpy arrays and
strings cross the thread boundary.  On shutdown the worker closes the device
(which also switches the backlight off), drops the COM objects and calls
``CoUninitialize()``.

The worker deliberately does not auto-connect: the UI starts disconnected and
sends an explicit ``connect`` command.  ``connect`` keeps the video stream
open for the lifetime of the connection so sensor register writes stick and
the backlight follows the connection rather than the preview.
"""
from __future__ import annotations

import dataclasses
import logging
import math
import queue
import sys
import threading
import time
from typing import Any, Callable, Optional, Sequence, Tuple

import numpy as np
from PySide6.QtCore import QThread, Signal

try:
    import comtypes
except ImportError:  # only installed on Windows (KS transport)
    comtypes = None  # type: ignore[assignment]

from filmscan.processing import (
    DEFAULT_MATRIX_SCALE,
    apply_film_output,
    apply_orientation,
    despeckle_chroma,
    flat_field_problem,
    lens_shading_correction,
    process_frame,
)
from filmscan.ui.helpers import CLIP_LEVEL
from filmscan import __version__ as FILMSCAN_VERSION
from filmscan.bracketing import (
    BracketCancelled,
    BracketProfile,
    merge_exposures,
    plan_bracket,
)
from filmscan.registers import FilmMode
from filmscan.scanner import Scanner

logger = logging.getLogger(__name__)

#: Timeout for one capture in the worker thread.
CAPTURE_TIMEOUT = 5.0
#: Minimum seconds between two preview frames shown in the UI.  The USB
#: stream runs faster (~2-4 fps), but every shown frame costs a GUI render;
#: one frame per second keeps the interface responsive.
PREVIEW_INTERVAL = 1.0
#: Maximum time the close path waits for the worker before logging a warning.
CLOSE_TIMEOUT = 10.0
#: A bracket step must be at least this much brighter than the previous one;
#: otherwise the AEC range is probably clipped and the frame is a duplicate.
AEC_CLIP_RATIO = 1.02

Command = Tuple[str, Tuple[Any, ...]]
BackendFactory = Callable[[], Any]
ScannerFactory = Callable[[Any], Any]


@dataclasses.dataclass
class FramePayload:
    """One processed RGB frame plus the statistics shown in the status bar."""

    image: np.ndarray
    mean: float
    fps: float
    width: int
    height: int
    timestamp: float
    std: float = 0.0
    #: Percentage of pixels with a clipped channel (see CLIP_LEVEL).
    clipped: float = 0.0
    #: Film mode the frame was processed for (``"negative"``, ``"slide"``...).
    mode: str = ""
    #: Free-form capture metadata (e.g. the ``"bracket"`` description),
    #: merged into the capture queue entry by the main window.
    metadata: dict = dataclasses.field(default_factory=dict)


def _default_backend_factory() -> Any:
    """Create the platform's scanner backend.

    The imports are delayed so importing this module (and the UI modules that
    depend on it) does not require pyusb or comtypes to be installed.
    """
    if sys.platform == "win32":
        from filmscan.backends.ks_directshow import KsDirectShowBackend

        # Match the old test UI: allow a blank capture graph on Windows, where
        # the driver is the only transport and a missing device should still
        # produce a usable (blank) preview instead of a hard failure.
        return KsDirectShowBackend(allow_blank=True)
    from filmscan.backends.libusb_backend import LibusbBackend

    return LibusbBackend()


def _backend_name(backend: Any) -> str:
    return str(getattr(backend, "name", None) or type(backend).__name__)


def _backend_info(backend: Any) -> dict:
    """Plain-data description of the backend for the Registers tab."""
    return {
        "backend": _backend_name(backend),
        "class": type(backend).__name__,
        "sensor_configured_by_driver": bool(
            getattr(backend, "sensor_configured_by_driver", False)
        ),
    }


class ScannerThread(QThread):
    """Owns the :class:`Scanner` and every COM object on its own STA thread.

    The GUI talks to it through a thread-safe command queue (the loop blocks
    on USB I/O, so queued Qt slots would not run while waiting) and receives
    everything back through signals:

    * ``event`` (kind, payload): status/error/state messages,
    * ``capture_done`` (FramePayload): a finished capture,
    * ``frame_ready``: a new preview frame is pending - the GUI calls
      :meth:`take_frame` to consume it.  At most one notification is in
      flight and the slot always holds the newest frame, so a slow GUI drops
      stale frames instead of growing memory.

    ``backend_factory`` and ``scanner_factory`` exist for offline tests; the
    defaults create the platform backend and a real :class:`Scanner`.
    """

    #: Status/error/state messages: ``(kind, payload)``.
    event = Signal(str, object)
    #: A preview frame is pending in the slot; consume it with take_frame().
    frame_ready = Signal()
    #: A capture finished; the payload is attached.
    capture_done = Signal(object)

    def __init__(
        self,
        commands: "queue.Queue[Command]",
        *,
        backend_factory: Optional[BackendFactory] = None,
        scanner_factory: Optional[ScannerFactory] = None,
    ) -> None:
        super().__init__()
        self.setObjectName("scanner-worker")
        self._commands = commands
        self._backend_factory = backend_factory or _default_backend_factory
        self._scanner_factory: ScannerFactory = scanner_factory or Scanner

        self._backend: Any = None
        self._scanner: Any = None
        self._preview = False
        self._running = True
        self._closing = False
        self._stop_requested = False
        self._com_initialized = False

        self._mode = FilmMode.NEGATIVE
        self._color_process = False
        self._matrix_scale = float(DEFAULT_MATRIX_SCALE)
        self._shading_enabled = False
        self._shading_strength = 1.0
        self._flat: Optional[np.ndarray] = None
        # Host-side orientation, applied to the preview and to captures.
        self._mirror = False
        self._flip = False
        self._rotation = 0

        self._last_raw: Optional[np.ndarray] = None
        self._fps = 0.0
        self._last_grab_time: Optional[float] = None
        self._last_preview_time = 0.0
        self._processing_error_logged = False
        self._shading_error_logged = False

        #: Active multi-exposure profile, or None for single captures.
        self._bracket_profile: Optional[BracketProfile] = None
        #: Set from the GUI thread to cancel a running burst between frames.
        self._bracket_cancel = threading.Event()

        self._frame_lock = threading.Lock()
        self._pending_frame: Optional[FramePayload] = None
        self._frame_notified = False

    # -- public API ---------------------------------------------------------
    def request_stop(self) -> None:
        """Ask the thread to stop; returns immediately (idempotent).

        The window close path uses this instead of blocking the GUI thread in
        ``wait()``: the app quits when ``finished`` is emitted.
        """
        if self._stop_requested:
            return
        self._stop_requested = True
        self._commands.put(("shutdown", ()))
        self.requestInterruption()

    def take_frame(self) -> Optional[FramePayload]:
        """Take the newest pending preview frame and clear the notification.

        Call it exactly once per ``frame_ready`` emission, from the slot, and
        let it run in a ``try/finally``: a second call can consume and drop a
        newer frame, and skipping it stops preview delivery.
        """
        with self._frame_lock:
            payload = self._pending_frame
            self._pending_frame = None
            self._frame_notified = False
        return payload

    def request_bracket_cancel(self) -> None:
        """Cancel a running bracket after the current frame (thread-safe).

        A queued ``cancel`` command could not be read while the worker is
        inside the burst, so the GUI sets this event directly.
        """
        self._bracket_cancel.set()

    # -- thread entry point -------------------------------------------------
    def run(self) -> None:
        """Initialize COM on this thread, serve commands, release everything."""
        try:
            if comtypes is not None:
                comtypes.CoInitialize()
                self._com_initialized = True
            while self._running and not self.isInterruptionRequested():
                if self._preview:
                    self._drain_commands()
                    if (
                        self._preview
                        and self._running
                        and not self.isInterruptionRequested()
                    ):
                        self._preview_step()
                else:
                    self._wait_for_command()
                    # The physical button must work whenever the scanner
                    # is connected, not only during live preview.
                    if (
                        self._scanner is not None
                        and not self._preview
                        and self._running
                        and not self.isInterruptionRequested()
                    ):
                        self._poll_button()
        except Exception as exc:  # never let the GUI lose its worker silently
            logger.exception("scanner worker crashed")
            self.event.emit("error", "scanner worker stopped: %s" % exc)
        finally:
            self._shutdown()

    # -- command plumbing ---------------------------------------------------
    def _wait_for_command(self) -> None:
        try:
            name, args = self._commands.get(timeout=0.1)
        except queue.Empty:
            return
        self._handle(name, args)

    def _drain_commands(self) -> None:
        # Stop preempting the shutdown: the run loop exits on interruption, so
        # queued captures behind the stop request are deliberately dropped.
        while self._running and not self.isInterruptionRequested():
            try:
                name, args = self._commands.get_nowait()
            except queue.Empty:
                return
            self._handle(name, args)

    def _handle(self, name: str, args: Tuple[Any, ...]) -> None:
        logger.debug("command %s%r", name, args)
        try:
            if name == "connect":
                self._connect()
            elif name == "disconnect":
                self._disconnect()
            elif name == "start_preview":
                self._start_preview()
            elif name == "stop_preview":
                self._stop_preview()
            elif name == "capture":
                self._capture()
            elif name == "capture_bracket":
                self._capture_bracket()
            elif name == "set_bracket_profile":
                self._set_bracket_profile(args[0])
            elif name == "apply_mode":
                self._apply_mode(FilmMode(args[0]))
            elif name == "set_exposure":
                self._set_exposure(int(args[0]), int(args[1]))
            elif name == "set_aec":
                self._set_aec(int(args[0]))
            elif name == "set_gain":
                self._set_gain(int(args[0]))
            elif name == "set_picture_modes":
                self._set_picture_modes(args[0], args[1], args[2])
            elif name == "set_wb":
                self._set_wb(int(args[0]), int(args[1]), int(args[2]))
            elif name == "set_ae_targets":
                aew, aeb, ceiling = args
                self._set_ae_targets(aew, aeb, ceiling)
            elif name == "set_digital_gain":
                self._set_digital_gain(int(args[0]))
            elif name == "set_denoise":
                self._set_denoise(bool(args[0]), args[1], args[2])
            elif name == "read_image_controls":
                self._read_image_controls()
            elif name == "auto_exposure":
                self._auto_exposure()
            elif name == "set_process":
                self._set_process(bool(args[0]), float(args[1]))
            elif name == "calibrate_flat":
                self._calibrate_flat()
            elif name == "set_shading":
                self._set_shading(bool(args[0]), float(args[1]))
            elif name == "set_orientation":
                self._set_orientation(
                    bool(args[0]), bool(args[1]), int(args[2])
                )
            elif name == "register_read":
                self._register_read(str(args[0]), int(args[1]))
            elif name == "register_write":
                self._register_write(str(args[0]), int(args[1]), int(args[2]))
            elif name == "shutdown":
                self._running = False
            else:
                logger.warning("unknown command %r", name)
        except BracketCancelled:
            # Handled before the generic error branch: cancelling a long burst
            # is a normal outcome, not a device failure.
            self._post("status", "bracket cancelled")
        except Exception as exc:  # keep the UI alive whatever the device does
            logger.exception("command %s failed", name)
            self.event.emit("error", "%s failed: %s" % (name.replace("_", " "), exc))

    # -- device lifecycle ---------------------------------------------------
    def _connect(self) -> bool:
        """Open, stream and configure the sensor, then apply the film mode."""
        if self._scanner is not None:
            self._post("status", "already connected")
            return True

        scanner: Any = None
        backend: Any = None
        try:
            backend = self._backend_factory()
            scanner = self._scanner_factory(backend)
            # Scanner.open() delegates to backend.open(); going through the
            # Scanner keeps its bookkeeping in sync so close() releases the
            # backend properly.
            scanner.open()
            scanner.start_stream()
            if not getattr(backend, "sensor_configured_by_driver", False):
                self._post("status", "initializing sensor...")
                scanner.initialize_sensor()
            scanner.apply_mode(self._mode)
            # start_stream() switches the backlight on; keep it lit only
            # while previewing or capturing.
            self._apply_lamp(False, scanner)
            # Fill the advanced panel's readouts with the real sensor state.
            self._post("image_controls", scanner.read_picture_quality())
        except Exception as exc:
            logger.exception("cannot open the scanner")
            self._post("error", "cannot connect: %s" % exc)
            if scanner is not None:
                try:
                    scanner.close()
                except Exception:
                    logger.exception("error while closing a failed connection")
            self._post("device", False)
            return False

        self._backend = backend
        self._scanner = scanner
        self._post("info", _backend_info(backend))
        self._post("device", True)
        self._post("status", "connected to %s" % _backend_name(backend))
        return True

    def _disconnect(self) -> None:
        """Close the scanner (switching the backlight off) and clear state."""
        scanner = self._scanner
        self._preview = False
        self._scanner = None
        self._backend = None
        self._last_raw = None
        self._last_grab_time = None
        self._bracket_cancel.clear()
        if scanner is not None:
            try:
                scanner.close()
            except Exception as exc:
                logger.exception("error while closing the scanner")
                self._post("error", "disconnect failed: %s" % exc)
        self._post("preview", False)
        self._post("device", False)
        if scanner is not None:
            self._post("status", "disconnected")

    def _shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._preview = False
        try:
            self._disconnect()
        finally:
            if self._com_initialized:
                comtypes.CoUninitialize()
                self._com_initialized = False

    def _require_scanner(self) -> Optional[Any]:
        if self._scanner is None:
            self._post("error", "not connected to the scanner")
            return None
        return self._scanner

    # -- preview loop -------------------------------------------------------
    def _start_preview(self) -> None:
        if self._require_scanner() is None:
            self._post("preview", False)
            return
        self._fps = 0.0
        self._last_grab_time = None
        self._last_preview_time = 0.0
        self._apply_lamp(True)
        self._preview = True
        self._post("preview", True)
        self._post("status", "preview running")

    def _stop_preview(self) -> None:
        # The stream stays open: register writes only stick while the driver
        # has it open, and the next preview starts without another sensor
        # initialization.  The backlight still follows the preview, not the
        # connection: it goes off here and on in _start_preview().
        self._preview = False
        self._apply_lamp(False)
        self._post("preview", False)
        self._post("status", "preview paused")

    def _apply_lamp(self, on: bool, scanner: Any = None) -> None:
        """Switch the film backlight, if the scanner exposes it."""
        scanner = scanner if scanner is not None else self._scanner
        if scanner is None:
            return
        set_lamp = getattr(scanner, "set_lamp", None)
        if not callable(set_lamp):
            return
        try:
            set_lamp(on)
        except Exception:
            logger.exception("could not switch the backlight %s", "on" if on else "off")

    def _preview_step(self) -> None:
        """Grab continuously, but display at most one frame per interval.

        Grabbing keeps the isochronous pipeline drained and the physical
        button polled at the stream rate; the color pipeline and the GUI
        render only run for the frames actually shown.
        """
        frame = self._grab_preview()
        if frame is None or self.isInterruptionRequested():
            return
        self._poll_button()
        now = time.monotonic()
        if now - self._last_preview_time < PREVIEW_INTERVAL:
            return
        self._last_preview_time = now
        self._last_raw = frame
        self._update_fps()
        self._put_latest_frame(self._make_payload(frame))

    def _grab_preview(self) -> Optional[np.ndarray]:
        scanner = self._scanner
        if scanner is None:
            self._preview = False
            self._post("preview", False)
            return None
        try:
            return scanner.capture(timeout=CAPTURE_TIMEOUT)
        except Exception as exc:
            logger.exception("preview capture failed")
            self._preview = False
            self._post("preview", False)
            self._post("error", "capture failed: %s" % exc)
            self._recover_after_error()
            return None

    def _recover_after_error(self) -> None:
        """Release a broken backend and try one clean reconnect.

        Preview stays off after recovery so a persistent hardware problem
        cannot turn into a rapid reconnect loop.
        """
        self._post("status", "reconnecting after backend error...")
        self._disconnect()
        if self._connect():
            self._post("status", "reconnected; press Start preview to resume")

    def _update_fps(self) -> None:
        now = time.monotonic()
        if self._last_grab_time is not None:
            delta = now - self._last_grab_time
            if delta > 0.0:
                instant = 1.0 / delta
                self._fps = instant if self._fps <= 0.0 else 0.8 * self._fps + 0.2 * instant
        self._last_grab_time = now

    def _poll_button(self) -> None:
        """Handle a hardware capture button press, if the scanner has one."""
        scanner = self._scanner
        if scanner is None:
            return
        poll = getattr(scanner, "poll_button", None)
        if not callable(poll):
            return
        try:
            pressed = poll(timeout=0)
        except Exception as exc:
            logger.exception("button poll failed")
            self._post("error", "button poll failed: %s" % exc)
            return
        if pressed:
            try:
                self._capture()
            except BracketCancelled:
                self._post("status", "bracket cancelled")
            except Exception as exc:
                logger.exception("capture triggered by the button failed")
                self._post("error", "capture failed: %s" % exc)

    # -- pipeline -----------------------------------------------------------
    def _process(self, frame: np.ndarray) -> np.ndarray:
        flat = self._flat if self._shading_enabled else None
        if flat is not None and flat.shape[:2] != frame.shape[:2]:
            # Calibrated without a frame to compare against: reject the flat
            # now instead of silently doing nothing.
            flat_shape = flat.shape[:2]
            self._shading_enabled = False
            flat = None
            if not self._shading_error_logged:
                self._shading_error_logged = True
                logger.error(
                    "Flat field %r does not match frame %r", flat_shape, frame.shape[:2]
                )
                self._post(
                    "error",
                    "flat field does not match the frame size; shading disabled",
                )
        image = None
        if self._color_process:
            try:
                image = process_frame(
                    frame,
                    self._mode,
                    self._matrix_scale,
                    flat=flat,
                    shading_strength=self._shading_strength,
                )
            except Exception:
                if not self._processing_error_logged:
                    logger.exception("color processing failed")
                    self._processing_error_logged = True
        if image is None:
            image = frame
            if flat is not None:
                try:
                    image = lens_shading_correction(
                        image, flat, strength=self._shading_strength
                    )
                except Exception:
                    if not self._shading_error_logged:
                        logger.exception("lens shading correction failed")
                        self._shading_error_logged = True
            # Polarity/monochrome belong to the film type: switching the mode
            # must change the preview even without the color pipeline.
            image = apply_film_output(image, self._mode)
        # Orientation comes last on every path: it is a display/output
        # transform, the flat field is in sensor space, and process_frame()
        # does not do it - enabling color processing must not lose it.
        return apply_orientation(
            image,
            mirror=self._mirror,
            flip=self._flip,
            rotation=self._rotation,
        )

    def _read_sensor_state(self, scanner: Any) -> dict:
        """Sensor snapshot for the capture metadata (never fails a capture)."""
        try:
            return scanner.read_picture_quality()
        except Exception:
            logger.exception("could not read the sensor state for the capture")
            return {}

    def _capture_metadata(self, sensor_state: Any) -> dict:
        """Sensor snapshot plus the processing context stored with a capture."""
        return {
            "app": {"name": "filmscan", "version": FILMSCAN_VERSION},
            "sensor": dict(sensor_state or {}),
            "context": {
                "mode": self._mode.value,
                "color_process": self._color_process,
                "matrix_scale": self._matrix_scale,
                "shading": {
                    "enabled": self._shading_enabled,
                    "strength": self._shading_strength,
                },
                "orientation": {
                    "mirror": self._mirror,
                    "flip": self._flip,
                    "rotation": self._rotation,
                },
            },
        }

    def _make_payload(self, frame: np.ndarray) -> FramePayload:
        image = self._process(frame)
        height, width = image.shape[:2]
        # Status-bar statistics: a subsample is statistically plenty and
        # avoids a full mean/std pass over 13 MB per shown frame.
        sample = frame[::8, ::8]
        clipped = 100.0 * float(
            (sample.max(axis=2) >= CLIP_LEVEL).mean()
        )
        return FramePayload(
            image=image,
            mean=float(sample.mean()),
            fps=self._fps,
            width=int(width),
            height=int(height),
            timestamp=time.time(),
            std=float(sample.std()),
            clipped=clipped,
            mode=self._mode.value,
        )

    def _reprocess_last(self) -> None:
        """Push the cached raw frame through the current settings."""
        if self._last_raw is not None:
            self._put_latest_frame(self._make_payload(self._last_raw))

    # -- individual controls ------------------------------------------------
    def _grab_with_lamp(self, grab):
        """Run a grab callable, switching the backlight on if preview is off."""
        lit_for_grab = not self._preview
        if lit_for_grab:
            self._apply_lamp(True)
        try:
            return grab()
        finally:
            if lit_for_grab:
                self._apply_lamp(False)

    def _capture(self) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        sensor_state = self._read_sensor_state(scanner)
        frame = self._grab_with_lamp(lambda: scanner.capture(timeout=CAPTURE_TIMEOUT))
        self._last_raw = frame
        payload = self._make_payload(frame)
        payload.metadata = self._capture_metadata(sensor_state)
        # A preview frame grabbed just before the capture must not overwrite
        # the capture on its way to the GUI.
        self._discard_pending_frame()
        self._post("status", "captured %dx%d" % (payload.width, payload.height))
        # Captures travel only through capture_done (never also through the
        # preview slot), so the GUI receives each payload exactly once.
        self.capture_done.emit(payload)

    def _set_bracket_profile(self, profile) -> None:
        """Activate or clear the multi-exposure profile (one source of truth)."""
        if not profile:
            self._bracket_profile = None
            self._post("status", "multi-exposure: off")
            return
        if isinstance(profile, BracketProfile):
            parsed = profile
        else:
            parsed = BracketProfile.from_mapping(dict(profile))
        self._bracket_profile = parsed
        max_ev = max(abs(offset) for offset in parsed.offsets)
        self._post(
            "status",
            "multi-exposure: %d frames at up to \u00b1%g EV"
            % (parsed.frames, max_ev),
        )

    def _capture_bracket(self) -> None:
        """Run one burst, fuse it and emit the same payload a capture does."""
        scanner = self._require_scanner()
        if scanner is None:
            return
        profile = self._bracket_profile
        if profile is None:
            self._post(
                "error",
                "multi-exposure is not configured",
            )
            return
        self._bracket_cancel.clear()
        started = time.monotonic()
        try:
            def run_burst():
                # The base AE pass and the burst both write exposure/gain/WB/
                # mode bits; put the sensor back the way the user had it.
                with scanner.preserving_picture_state() as sensor_state:
                    base_aec, base_gain = scanner.bracket_base_exposure(
                        highlight=profile.highlight_base
                    )
                    steps = plan_bracket(base_aec, base_gain, profile)

                    def on_frame(index, total, _frame):
                        step = steps[index]
                        self._post(
                            "bracket",
                            {
                                "index": index + 1,
                                "total": total,
                                "ev": step.ev,
                                "aec": step.aec,
                                "gain": step.gain,
                            },
                        )

                    frames = scanner.capture_bracket(
                        [(step.aec, step.gain) for step in steps],
                        settle_frames=profile.settle_frames,
                        averages=[
                            profile.average_ev_frames if step.ev > 0 else 1
                            for step in steps
                        ],
                        timeout=CAPTURE_TIMEOUT,
                        on_frame=on_frame,
                        should_cancel=self._bracket_should_cancel,
                    )
                    return base_aec, base_gain, steps, frames, sensor_state

            (
                base_aec,
                base_gain,
                steps,
                frames,
                sensor_state,
            ) = self._grab_with_lamp(run_burst)
            means = [float(frame.mean()) for frame in frames]
            aec_clipped = self._bracket_aec_clipped(means)
            fused = merge_exposures(
                frames, method=profile.method, align=profile.align
            )
            del frames
            if profile.despeckle:
                fused = despeckle_chroma(fused)
            duration = time.monotonic() - started
            self._last_raw = fused
            payload = self._make_payload(fused)
            payload.metadata = {
                "bracket": {
                    "method": profile.method,
                    "frames": len(steps),
                    "ev_offsets": [step.ev for step in steps],
                    "steps": [
                        {
                            "ev": step.ev,
                            "aec": step.aec,
                            "gain": step.gain,
                            "achieved_ev": round(step.achieved_ev, 4),
                        }
                        for step in steps
                    ],
                    "base_aec": base_aec,
                    "base_gain": base_gain,
                    "aligned": bool(profile.align),
                    "despeckle": profile.despeckle,
                    "settle_frames": profile.settle_frames,
                    "average_ev_frames": profile.average_ev_frames,
                    "highlight_base": profile.highlight_base,
                    "duration_s": round(duration, 3),
                    "gain_fallback": any(
                        step.gain != base_gain for step in steps
                    ),
                    "aec_clipped": aec_clipped,
                },
                **self._capture_metadata(sensor_state),
            }
            self._discard_pending_frame()
            self._post(
                "status",
                "bracket captured: %d frames, %.1fs"
                % (len(steps), duration),
            )
            self.capture_done.emit(payload)
        finally:
            # Whether the burst succeeded, was cancelled or failed, the Image
            # tab must show the restored sensor state and a held button must
            # not immediately start a second bracket.
            self._bracket_cancel.clear()
            try:
                self._read_image_controls()
            except Exception:
                # A failing device must not mask cancellation or the original
                # grab error, and it must not skip the debounce reset.
                logger.exception("could not read the image controls after a bracket")
            self._reset_button_debounce(scanner)

    def _bracket_should_cancel(self) -> bool:
        return self._bracket_cancel.is_set() or self.isInterruptionRequested()

    def _bracket_aec_clipped(self, means: Sequence[float]) -> bool:
        """Warn when a higher-EV frame is not measurably brighter.

        The steps are captured in ascending EV order, so a frame that is not
        ``AEC_CLIP_RATIO`` brighter than its predecessor means the sensor ran
        out of usable exposure (the AEC cap).  Recording it in the metadata is
        enough for now; retaking the step with gain is a Phase 4 refinement.
        """
        for index in range(1, len(means)):
            previous, current = means[index - 1], means[index]
            if current < previous * AEC_CLIP_RATIO:
                logger.warning(
                    "bracket: frame %d is not brighter than frame %d "
                    "(mean %.2f vs %.2f); the AEC range may be clipped",
                    index + 1,
                    index,
                    current,
                    previous,
                )
                return True
        return False

    def _reset_button_debounce(self, scanner: Any) -> None:
        reset = getattr(scanner, "reset_button_debounce", None)
        if callable(reset):
            try:
                reset()
            except Exception:
                logger.exception("could not reset the button debounce")

    def _apply_mode(self, mode: FilmMode) -> None:
        self._mode = FilmMode(mode)
        scanner = self._scanner
        if scanner is not None:
            scanner.apply_mode(self._mode)
        self._reprocess_last()
        self._post("status", "film mode: %s" % self._mode.value)

    def _set_exposure(self, aec: int, gain: int) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        scanner.set_exposure(aec, gain)
        self._post("status", "exposure applied: AEC=%d gain=%d" % (aec, gain))
        self._read_image_controls()

    def _set_aec(self, aec: int) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        scanner.set_aec(aec)
        self._post("status", "exposure applied: AEC=%d" % aec)
        self._read_image_controls()

    def _set_gain(self, gain: int) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        scanner.set_gain(gain)
        self._post("status", "gain applied: %d" % gain)
        self._read_image_controls()

    def _set_picture_modes(self, auto_exposure, auto_gain, auto_wb) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return

        def mode(value):
            return None if value is None else bool(value)

        scanner.set_picture_modes(
            auto_exposure=mode(auto_exposure),
            auto_gain=mode(auto_gain),
            auto_white_balance=mode(auto_wb),
        )
        self._post("status", "automatic controls updated")
        self._read_image_controls()

    def _set_wb(self, red: int, green: int, blue: int) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        scanner.set_white_balance(red, green, blue)
        self._post("status", "white balance: R=%d G=%d B=%d" % (red, green, blue))
        self._read_image_controls()

    def _set_ae_targets(self, aew, aeb, ceiling) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        scanner.set_ae_targets(
            None if aew is None else int(aew),
            None if aeb is None else int(aeb),
            None if ceiling is None else int(ceiling),
        )
        self._post("status", "exposure targets updated")
        self._read_image_controls()

    def _set_digital_gain(self, gain: int) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        scanner.set_digital_gain(gain)
        self._post("status", "digital gain: %dx" % gain)
        self._read_image_controls()

    def _set_denoise(self, enabled: bool, threshold, strength) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        scanner.set_denoise(
            enabled,
            None if threshold is None else int(threshold),
            None if strength is None else int(strength),
        )
        self._post(
            "status",
            "de-noise %s (threshold %s, strength %sx)"
            % ("on" if enabled else "off", threshold, strength),
        )
        self._read_image_controls()

    def _read_image_controls(self) -> None:
        scanner = self._scanner
        if scanner is None:
            return
        self._post("image_controls", scanner.read_picture_quality())

    def _auto_exposure(self) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        self._post("status", "auto exposure running...")
        aec = int(self._grab_with_lamp(scanner.auto_exposure))
        self._post("aec", aec)
        self._post("status", "auto exposure: AEC=%d" % aec)

    def _set_process(self, enabled: bool, matrix_scale: float) -> None:
        if not math.isfinite(matrix_scale) or matrix_scale <= 0.0:
            raise ValueError("matrix scale must be a positive number")
        self._color_process = bool(enabled)
        self._matrix_scale = float(matrix_scale)
        self._processing_error_logged = False
        self._reprocess_last()
        self._post(
            "status",
            "processing %s (matrix scale %.0f)"
            % ("on" if self._color_process else "off", self._matrix_scale),
        )

    def _calibrate_flat(self) -> None:
        scanner = self._require_scanner()
        if scanner is None:
            return
        self._post("status", "capturing flat field...")
        capture_flat = getattr(scanner, "capture_flat_field", None)
        if callable(capture_flat):
            flat = self._grab_with_lamp(capture_flat)
        else:  # graceful fallback for backends without the helper
            flat = self._grab_with_lamp(
                lambda: scanner.capture(timeout=CAPTURE_TIMEOUT)
            )
        flat = np.asarray(flat)
        if self._last_raw is not None and flat.shape[:2] != self._last_raw.shape[:2]:
            raise ValueError(
                "flat field %r does not match frame %r"
                % (flat.shape[:2], self._last_raw.shape[:2])
            )
        problem = flat_field_problem(flat)
        if problem is not None:
            self._post("error", "flat field rejected: %s" % problem)
            return
        self._flat = flat
        self._shading_enabled = True
        self._shading_error_logged = False
        self._post(
            "flat",
            {"width": int(flat.shape[1]), "height": int(flat.shape[0])},
        )
        self._post(
            "shading",
            {"enabled": True, "strength": self._shading_strength},
        )
        self._reprocess_last()
        self._post(
            "status",
            "flat field calibrated (%dx%d)" % (flat.shape[1], flat.shape[0]),
        )

    def _set_shading(self, enabled: bool, strength: float) -> None:
        self._shading_enabled = bool(enabled)
        self._shading_strength = max(0.0, min(2.0, float(strength)))
        self._shading_error_logged = False
        self._reprocess_last()
        if self._shading_enabled and self._flat is None:
            self._post("status", "shading enabled; calibrate a flat field")
        else:
            self._post(
                "status",
                "shading %s (strength %.2f)"
                % ("on" if self._shading_enabled else "off", self._shading_strength),
            )

    def _set_orientation(self, mirror: bool, flip: bool, rotation: int) -> None:
        self._mirror = bool(mirror)
        self._flip = bool(flip)
        self._rotation = int(rotation) % 360
        self._reprocess_last()
        self._post("status", "orientation updated")

    # -- register access ----------------------------------------------------
    def _register_access(self, target: str) -> Tuple[Callable[[int], int], Callable[[int, int], None]]:
        backend = self._backend
        if backend is None or self._scanner is None:
            raise RuntimeError("not connected to the scanner")
        target = target.lower()
        if target == "bridge":
            return backend.read_bridge_register, backend.write_bridge_register
        if target == "sensor":
            return backend.read_sensor_register, backend.write_sensor_register
        raise ValueError("unknown register target %r" % target)

    def _register_read(self, target: str, register: int) -> None:
        read, _write = self._register_access(target)
        value = int(read(register))
        self._post(
            "register",
            {
                "target": target.lower(),
                "register": int(register),
                "value": value,
                "operation": "read",
            },
        )
        self._post(
            "status",
            "read %s 0x%02X = 0x%02X" % (target.lower(), register, value),
        )

    def _register_write(self, target: str, register: int, value: int) -> None:
        _read, write = self._register_access(target)
        write(register, value)
        self._post(
            "register",
            {
                "target": target.lower(),
                "register": int(register),
                "value": int(value),
                "operation": "write",
            },
        )
        self._post(
            "status",
            "wrote %s 0x%02X = 0x%02X" % (target.lower(), register, value),
        )

    # -- output -------------------------------------------------------------
    def _post(self, kind: str, payload: Any = None) -> None:
        self.event.emit(kind, payload)

    def _put_latest_frame(self, payload: FramePayload) -> None:
        """Store *payload* as the newest frame, replacing an older one."""
        with self._frame_lock:
            self._pending_frame = payload
            if self._frame_notified:
                return
            self._frame_notified = True
        self.frame_ready.emit()

    def _discard_pending_frame(self) -> None:
        """Drop a pending preview frame (a capture supersedes it)."""
        with self._frame_lock:
            self._pending_frame = None
            self._frame_notified = False
