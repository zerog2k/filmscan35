"""Shared fakes for the UI tests: a fake backend and scanner.

Kept out of the test modules so the worker, widget and helper tests all
share them.
"""
from __future__ import annotations

import contextlib
import threading

import numpy as np

from filmscan.registers import FilmMode
from filmscan.scanner import BracketCancelled, ScannerError


def frame(value: int = 20, shape=(8, 12, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


class FakeBackend:
    """In-memory transport implementing the ScannerBackend surface."""

    name = "fake"
    sensor_configured_by_driver = False

    def __init__(self, image: np.ndarray | None = None, repeat: int = 1) -> None:
        self.image = frame() if image is None else image
        self.opened = 0
        self.closed = 0
        self.started = 0
        self.stopped = 0
        self.streaming = False
        self.bridge: dict = {}
        self.sensor: dict = {}
        self.sensor_writes: list = []
        self.grabs: list = []
        self.grab_error: Exception | None = None
        #: Reject frames whose mean is 0 unless allow_blank=True (KS-like).
        self.reject_blank = False
        #: How often each generated frame is repeated (the KS Sample Grabber
        #: can return the same buffer several times).
        self.repeat = max(1, int(repeat))
        #: Optional callable producing the next frame; called once per new
        #: frame, then repeated ``repeat`` times.
        self.image_factory = None
        self._repeat_left = 0

    def open(self) -> None:
        self.opened += 1

    def close(self) -> None:
        self.closed += 1

    def start_stream(self) -> None:
        self.started += 1
        self.streaming = True

    def stop_stream(self) -> None:
        self.stopped += 1
        self.streaming = False

    def grab_frame(self, timeout: float = 5.0, allow_blank=None) -> np.ndarray:
        self.grabs.append({"timeout": timeout, "allow_blank": allow_blank})
        if self.grab_error is not None:
            raise self.grab_error
        if self.image_factory is not None:
            if self._repeat_left <= 0:
                self.image = self.image_factory(self)
                self._repeat_left = self.repeat
            self._repeat_left -= 1
        if self.reject_blank and not allow_blank and float(self.image.mean()) < 1.0:
            raise ScannerError("all-black frame (pass allow_blank=True)")
        return self.image.copy()

    def write_bridge_register(self, register: int, value: int) -> None:
        self.bridge[register] = value & 0xFF

    def read_bridge_register(self, register: int) -> int:
        if register == 0x22 and register not in self.bridge:
            # GPIO2 bit 2 is the active-low capture button; the hardware reads
            # 0xFD when released, so the fake must not look pressed.
            return 0xFD
        return self.bridge.get(register, 0)

    def write_sensor_register(self, register: int, value: int) -> None:
        self.sensor[register] = value & 0xFF
        self.sensor_writes.append((register, value & 0xFF))

    def read_sensor_register(self, register: int) -> int:
        return self.sensor.get(register, 0)


class FakeScanner:
    """Scanner stand-in with optional button polling and failure injection."""

    def __init__(self, image: np.ndarray | None = None) -> None:
        self.image = frame() if image is None else image
        self.calls: list = []
        self.lamp_calls: list = []
        self.poll_calls = 0
        self.poll_results: list = []
        self.capture_error: Exception | None = None
        self.poll_error: Exception | None = None
        self.closed = 0
        #: Optional flat-field image returned by capture_flat_field().
        self.flat_image: np.ndarray | None = None
        #: Bracket behaviour for the worker tests.
        self.bracket_base = (128, 0)
        self.bracket_frames: list | None = None
        self.bracket_error: Exception | None = None
        self.bracket_error_at = 0
        self.bracket_steps: list = []
        self.bracket_settle = None
        self.bracket_averages = None
        #: Block inside the first frame until ``bracket_release`` is set.
        self.bracket_block = False
        self.bracket_entered = threading.Event()
        self.bracket_release = threading.Event()
        self.debounce_resets = 0

    def open(self) -> None:
        self.calls.append("open")

    def close(self) -> None:
        self.closed += 1

    def start_stream(self) -> None:
        self.calls.append("start_stream")

    def stop_stream(self) -> None:
        self.calls.append("stop_stream")

    def initialize_sensor(self) -> None:
        self.calls.append("initialize_sensor")

    def apply_mode(self, mode: FilmMode) -> None:
        self.calls.append(("apply_mode", FilmMode(mode)))

    def capture(self, timeout: float = 5.0) -> np.ndarray:
        self.calls.append("capture")
        if self.capture_error is not None:
            raise self.capture_error
        return self.image.copy()

    def set_lamp(self, on: bool) -> None:
        self.lamp_calls.append(bool(on))

    def capture_flat_field(self) -> np.ndarray:
        if self.flat_image is not None:
            return self.flat_image.copy()
        return np.full_like(self.image, 200)

    def set_exposure(self, aec: int, gain: int = 0) -> None:
        self.calls.append(("set_exposure", aec, gain))

    def set_aec(self, aec: int) -> None:
        self.calls.append(("set_aec", aec))

    def set_gain(self, gain: int) -> None:
        self.calls.append(("set_gain", gain))

    def auto_exposure(self) -> int:
        return 32

    def bracket_base_exposure(self, highlight=False):
        self.calls.append(("bracket_base_exposure", highlight))
        self.bracket_highlight = highlight
        return self.bracket_base

    @contextlib.contextmanager
    def preserving_picture_state(self):
        state = self.read_picture_quality()
        self.calls.append("preserve_picture_state")
        try:
            yield state
        finally:
            self.restore_picture_state(state)

    def restore_picture_state(self, state):
        self.calls.append(("restore_picture_state", state["aec"], state["gain"]))
        self.restored_state = state

    def capture_bracket(self, steps, *, settle_frames=3, averages=None,
                        timeout=5.0, on_frame=None, should_cancel=None,
                        restore=True):
        steps = [tuple(step) for step in steps]
        self.calls.append(("capture_bracket", tuple(steps)))
        self.bracket_steps = steps
        self.bracket_settle = settle_frames
        self.bracket_averages = averages
        frames = []
        for index, (aec, gain) in enumerate(steps):
            if should_cancel is not None and should_cancel():
                raise BracketCancelled("bracket cancelled")
            if self.bracket_error is not None and index == self.bracket_error_at:
                raise self.bracket_error
            self.calls.append(("bracket_step", aec, gain))
            if self.bracket_frames is not None:
                frame = self.bracket_frames[index].copy()
            else:
                # Model a real bracket: each step is brighter than the last.
                frame = np.clip(
                    self.image.astype(np.float32) * (1 + index), 0, 255
                ).astype(np.uint8)
            frames.append(frame)
            if on_frame is not None:
                on_frame(index, len(steps), frame)
            if self.bracket_block and index == 0:
                self.bracket_entered.set()
                self.bracket_release.wait(5.0)
        return frames

    def reset_button_debounce(self) -> None:
        self.debounce_resets += 1

    def read_picture_quality(self) -> dict:
        self.calls.append("read_picture_quality")
        return {
            "aec": 0x123,
            "gain": 0x20,
            "gain_multiplier": 2.0,
            "agc_high": 0,
            "auto_exposure": True,
            "auto_gain": False,
            "auto_white_balance": True,
            "agc_ceiling": 8,
            "aew": 0x78,
            "aeb": 0x68,
            "yavg": 0x5A,
            "red": 0x80,
            "green": 0x81,
            "blue": 0x82,
            "digital_gain": 1,
            "awb_gain_enable": True,
            "denoise_enabled": True,
            "denoise_threshold": 4,
            "denoise_strength": 1,
        }

    def set_picture_modes(self, auto_exposure=None, auto_gain=None,
                          auto_white_balance=None) -> None:
        self.calls.append(("set_picture_modes", auto_exposure, auto_gain,
                           auto_white_balance))

    def set_white_balance(self, red: int, green: int, blue: int) -> None:
        self.calls.append(("set_white_balance", red, green, blue))

    def set_ae_targets(self, aew, aeb, agc_ceiling) -> None:
        self.calls.append(("set_ae_targets", aew, aeb, agc_ceiling))

    def set_digital_gain(self, gain: int) -> None:
        self.calls.append(("set_digital_gain", gain))

    def set_denoise(self, enabled, threshold=None, strength=None) -> None:
        self.calls.append(("set_denoise", enabled, threshold, strength))

    def poll_button(self, timeout: float = 0.0) -> bool:
        self.poll_calls += 1
        if self.poll_error is not None:
            raise self.poll_error
        return bool(self.poll_results.pop(0)) if self.poll_results else False


class BlockingScanner(FakeScanner):
    """Blocks inside capture() until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def capture(self, timeout: float = 5.0) -> np.ndarray:
        self.entered.set()
        self.release.wait(5.0)
        return super().capture(timeout)
