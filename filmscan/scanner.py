"""Device-independent scanner control.

:class:`Scanner` knows the OV550/OV5620 register sequences and film modes and
talks to the hardware through a :class:`ScannerBackend` transport.
"""
from __future__ import annotations

import contextlib
import inspect
import logging
import math
import time
from typing import Callable, Optional, Sequence

import numpy as np

from filmscan.backends.base import ScannerBackend, ScannerError
from filmscan.processing import meter_exposure
from filmscan.registers import (
    MODE_BRIDGE_TABLES,
    MODE_TABLES,
    SENSOR_INIT,
    STREAM_USB_SETTING,
    FilmMode,
)

logger = logging.getLogger(__name__)

#: Seconds during which further button activity counts as the same press.
BUTTON_DEBOUNCE = 0.4
#: OV550 GPIO input register (GPIO_I0) and the scanner button bit.
#: The button is GPIO2, active low: bit 2 clears while it is held.
BUTTON_GPIO_REGISTER = 0x22
BUTTON_GPIO_MASK = 0x04
#: Delay between GPIO reads when poll_button() blocks.
BUTTON_POLL_INTERVAL = 0.01

# -- OV5620 picture-quality registers (datasheet Table 11) -------------------
PQ_GAIN = 0x00      # [6:0] analog gain (AGC)
PQ_BLUE = 0x01      # AWB blue gain
PQ_RED = 0x02       # AWB red gain
PQ_REG04 = 0x04     # [2:0] AEC[2:0]; [7:6] mirror/flip
PQ_AEC = 0x10       # AEC[10:3]
PQ_COM8 = 0x13      # bit0 AEC auto, bit1 AWB auto, bit2 AGC auto, bit7 AEC speed
PQ_COM9 = 0x14      # [7:5] AGC ceiling, bit1 frame drop
PQ_GREEN = 0x16     # AWB green gain
PQ_AEW = 0x24       # luminance high target (AEC/AGC decrease above)
PQ_AEB = 0x25       # luminance low target (AEC/AGC increase below)
PQ_VV = 0x26        # fast-mode large-step thresholds
PQ_YAVG = 0x2F      # measured luminance average (auto-updated)
PQ_REG45 = 0x45     # [7:6] AGC[9:8], [5:0] AEC[16:11]
PQ_COM34 = 0x63    # bit6 de-noise enable, bit5 strength, [4:0] threshold
PQ_DGCTRL = 0x83    # [1:0] digital gain 1x/2x/4x
PQ_DSP09 = 0x89     # bit5 AWB gain enable
PQ_REDLMT = 0xB8    # AWB red gain limits
PQ_GREENLMT = 0xB9
PQ_BLUELMT = 0xBA

#: COM8 mode bits.
PQ_AEC_AUTO = 0x01
PQ_AWB_AUTO = 0x02
PQ_AGC_AUTO = 0x04

#: Largest 17-bit exposure value.
AEC_MAX = 0x1FFFF
#: Usable AEC ceiling: TEX (tLINE x AEC) is capped at one frame period.
#: Measured on the OV5620/OV550 rig: the frame stops changing at AEC ~1984,
#: so 1920 leaves a small margin below the cap.  The ceiling is a property
#: of the frame timing, not of this particular backlight.
AEC_FRAME_PERIOD_LIMIT = 1920
#: COM9[7:5] codes for the analog gain ceiling.
AGC_CEILINGS = {2: 0, 4: 1, 8: 2, 16: 3}
_AGC_CEILING_VALUES = {code: ceiling for ceiling, code in AGC_CEILINGS.items()}
#: Digital gain options in DGCTRL[1:0].
DIGITAL_GAINS = {1: 0, 2: 1, 4: 2}

#: COM34 (0x63) de-noise bits.
COM34_DENOISE = 0x40
COM34_DENOISE_X4 = 0x20
COM34_DENOISE_THRESHOLD = 0x1F

#: Extra grabs allowed while waiting for a changed frame.  The Windows KS
#: Sample Grabber repeats buffers, so a raw grab count is not a frame count;
#: content changes are counted instead, with a hard cap so a stuck stream
#: cannot hang a capture.
SETTLE_GRAB_FACTOR = 3
#: Attempts to find a frame that differs from the previous one in one-shot AE.
FRESH_GRAB_ATTEMPTS = 6
#: p99.5 above this is treated as highlight clipping by the balanced AE.
HIGHLIGHT_GUARD = 245.0
#: Frames discarded after the stream starts: the first frames are dark and
#: unstable (confirmed on Windows; the sensor/driver need a moment), so a
#: capture right after connect could otherwise return a near-black frame.
STREAM_WARMUP_FRAMES = 3


def _frame_fingerprint(frame: np.ndarray) -> bytes:
    """Cheap content fingerprint used to recognise repeated frames.

    Comparing a subsample is enough to tell an exact duplicate from a new
    frame and costs far less than comparing 13 MB.
    """
    return np.asarray(frame)[::8, ::8].tobytes()


class BracketCancelled(ScannerError):
    """A multi-exposure burst was cancelled between frames."""


def agc_gain(raw: int) -> float:
    """Analog gain multiplier for GAIN[6:0] (datasheet formula, 1x-16x).

    ``Gain = (Bit[6]+1) x (Bit[5]+1) x (Bit[4]+1) x (1 + Bit[3:0]/16)``
    """
    raw &= 0x7F
    return (
        ((raw >> 6) & 1) + 1
    ) * (
        ((raw >> 5) & 1) + 1
    ) * (
        ((raw >> 4) & 1) + 1
    ) * (1.0 + (raw & 0x0F) / 16.0)


class Scanner:
    """High-level control of the OV550/OV5620 film scanner."""

    def __init__(self, backend: ScannerBackend) -> None:
        self.backend = backend
        self._opened = False
        self._streaming = False
        # -inf so the very first press is reported regardless of uptime.
        self._last_button = float("-inf")
        self._button_down = False
        #: User de-noise choice re-applied after the film-mode tables.
        self._denoise_override: Optional[tuple] = None
        #: Whether backend.grab_frame() accepts allow_blank (probed lazily).
        self._allow_blank_supported: Optional[bool] = None
        #: Dark frames still to discard after the stream started.
        self._warmup_left = 0

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> "Scanner":
        self.backend.open()
        self._opened = True
        logger.info("opened scanner via %s backend", self.backend.name)
        return self

    def close(self) -> None:
        try:
            if self._streaming:
                try:
                    self.stop_stream()
                except Exception:  # never mask the error that led here
                    logger.exception("stopping the stream during close failed")
        finally:
            if self._opened:
                self.backend.close()
                self._opened = False

    def __enter__(self) -> "Scanner":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- register sequences ------------------------------------------------
    def initialize_sensor(self) -> None:
        """Send the bridge settings and the full 101-entry OV5620 power-up table.

        On the Windows KS backend the driver already performs this when the
        stream is opened, so this is only needed for raw transports. The table
        starts with a sensor soft reset (COM7[7]); the sensor needs a short
        settle time before the following writes.
        """
        logger.info("writing OV550 stream settings (%d registers)", len(STREAM_USB_SETTING))
        for reg, value in STREAM_USB_SETTING:
            self.backend.write_bridge_register(reg, value)
        logger.info("writing OV5620 power-up table (%d registers)", len(SENSOR_INIT))
        for addr, value in SENSOR_INIT:
            self.backend.write_sensor_register(addr, value)
            if addr == 0x12 and value & 0x80:
                time.sleep(0.05)

    def apply_mode(self, mode: FilmMode) -> None:
        """Apply the sensor register table for a film type."""
        mode = FilmMode(mode)
        logger.info("applying %s mode (%d sensor writes)", mode.value, len(MODE_TABLES[mode]))
        for addr, value in MODE_TABLES[mode]:
            self.backend.write_sensor_register(addr, value)
        if self._denoise_override is not None:
            # The vendor tables force de-noise on (0x63 = 0x44); keep the
            # user's explicit choice instead.
            self.set_denoise(*self._denoise_override)

    def apply_bridge_mode(self, mode: FilmMode) -> None:
        """Apply the config's 0x01XX bridge-register values for a film type.

        These were never observed on the wire from the vendor application; use
        with care.
        """
        mode = FilmMode(mode)
        for reg, value in MODE_BRIDGE_TABLES[mode].items():
            self.backend.write_bridge_register(reg, value)

    # -- lamp / exposure ---------------------------------------------------
    def set_lamp(self, on: bool) -> None:
        """Turn the film backlight on or off (OV550 GPIO4).

        GPIO4 is the backlight enable: direction in ``0x21`` bit4, output
        value in ``0x23`` bit4 (verified on the scanner: bit4 switches the
        frame mean between ~3 and ~78).  Left as an input, the pin floats
        high and the lamp stays on.

        Applications normally never call this: :meth:`start_stream` switches
        the backlight on and :meth:`stop_stream` switches it off.
        """
        self.backend.write_bridge_register(0x21, 0x10)  # GPIO4 = output
        self.backend.write_bridge_register(0x23, 0x10 if on else 0x00)

    def set_exposure(self, aec: int, gain: int | None = None) -> None:
        """Set the 17-bit manual exposure and optionally the analog gain.

        AEC is split over three registers (datasheet Table 11: ``0x10`` =
        AEC[10:3], ``0x04[2:0]`` = AEC[2:0], ``0x45[5:0]`` = AEC[16:11]) and
        the exposure is switched to manual (COM8[0] = 0).  Without *gain* the
        AGC stays automatic; with it AGC is switched to manual and GAIN[6:0]
        is written.
        """
        aec = max(0, min(AEC_MAX, int(aec)))
        reg04 = self.backend.read_sensor_register(PQ_REG04)
        reg45 = self.backend.read_sensor_register(PQ_REG45)
        com8 = self.backend.read_sensor_register(PQ_COM8)
        self.backend.write_sensor_register(PQ_AEC, (aec >> 3) & 0xFF)
        self.backend.write_sensor_register(PQ_REG04, (reg04 & 0xF8) | (aec & 0x07))
        if gain is None:
            com8 |= PQ_AGC_AUTO
        else:
            com8 &= ~PQ_AGC_AUTO
            gain = int(gain) & 0xFF
            self.backend.write_sensor_register(PQ_GAIN, gain & 0x7F)
            reg45 = (reg45 & 0x3F) | (((gain >> 8) & 0x03) << 6)
        self.backend.write_sensor_register(
            PQ_REG45, (reg45 & 0xC0) | ((aec >> 11) & 0x3F)
        )
        self.backend.write_sensor_register(PQ_COM8, com8 & ~PQ_AEC_AUTO)

    def set_aec(self, aec: int) -> None:
        """Set the 17-bit exposure, leaving gain and the other auto bits alone.

        Unlike :meth:`set_exposure` this never touches AGC, so applying an AEC
        value while automatic gain is running does not switch gain to manual.
        """
        aec = max(0, min(AEC_MAX, int(aec)))
        reg04 = self.backend.read_sensor_register(PQ_REG04)
        reg45 = self.backend.read_sensor_register(PQ_REG45)
        com8 = self.backend.read_sensor_register(PQ_COM8)
        self.backend.write_sensor_register(PQ_AEC, (aec >> 3) & 0xFF)
        self.backend.write_sensor_register(PQ_REG04, (reg04 & 0xF8) | (aec & 0x07))
        self.backend.write_sensor_register(
            PQ_REG45, (reg45 & 0xC0) | ((aec >> 11) & 0x3F)
        )
        self.backend.write_sensor_register(PQ_COM8, com8 & ~PQ_AEC_AUTO)

    def set_gain(self, gain: int) -> None:
        """Set the analog gain, leaving exposure and the other auto bits alone."""
        gain = int(gain) & 0xFF
        reg45 = self.backend.read_sensor_register(PQ_REG45)
        com8 = self.backend.read_sensor_register(PQ_COM8)
        self.backend.write_sensor_register(PQ_GAIN, gain & 0x7F)
        self.backend.write_sensor_register(
            PQ_REG45, (reg45 & 0x3F) | (((gain >> 8) & 0x03) << 6)
        )
        self.backend.write_sensor_register(PQ_COM8, com8 & ~PQ_AGC_AUTO)

    def read_exposure(self) -> dict:
        """Read back AEC, gain, AE targets and the auto/manual mode bits."""
        reg04 = self.backend.read_sensor_register(PQ_REG04)
        reg10 = self.backend.read_sensor_register(PQ_AEC)
        reg45 = self.backend.read_sensor_register(PQ_REG45)
        gain = self.backend.read_sensor_register(PQ_GAIN)
        com8 = self.backend.read_sensor_register(PQ_COM8)
        com9 = self.backend.read_sensor_register(PQ_COM9)
        aec = (reg10 << 3) | ((reg45 & 0x3F) << 11) | (reg04 & 0x07)
        return {
            "aec": aec,
            "gain": gain,
            "gain_multiplier": agc_gain(gain),
            "agc_high": (reg45 >> 6) & 0x03,
            "auto_exposure": bool(com8 & PQ_AEC_AUTO),
            "auto_gain": bool(com8 & PQ_AGC_AUTO),
            "auto_white_balance": bool(com8 & PQ_AWB_AUTO),
            "agc_ceiling": _AGC_CEILING_VALUES.get((com9 >> 5) & 0x07),
            "aew": self.backend.read_sensor_register(PQ_AEW),
            "aeb": self.backend.read_sensor_register(PQ_AEB),
            "yavg": self.backend.read_sensor_register(PQ_YAVG),
        }

    def read_white_balance(self) -> dict:
        """Read the AWB red/green/blue gain registers."""
        return {
            "red": self.backend.read_sensor_register(PQ_RED),
            "green": self.backend.read_sensor_register(PQ_GREEN),
            "blue": self.backend.read_sensor_register(PQ_BLUE),
        }

    def read_picture_quality(self) -> dict:
        """Read every AEC/AGC/AWB control and readout in one pass."""
        state = self.read_exposure()
        state.update(self.read_white_balance())
        state.update(self.read_denoise())
        dgctrl = self.backend.read_sensor_register(PQ_DGCTRL)
        dsp09 = self.backend.read_sensor_register(PQ_DSP09)
        state["digital_gain"] = {0: 1, 1: 2, 2: 4, 3: 4}[dgctrl & 0x03]
        state["awb_gain_enable"] = bool(dsp09 & 0x20)
        return state

    def set_picture_modes(self, auto_exposure: bool | None = None,
                          auto_gain: bool | None = None,
                          auto_white_balance: bool | None = None) -> None:
        """Switch AEC / AGC / AWB between automatic and manual (COM8 bits)."""
        com8 = self.backend.read_sensor_register(PQ_COM8)
        for value, bit in (
            (auto_exposure, PQ_AEC_AUTO),
            (auto_gain, PQ_AGC_AUTO),
            (auto_white_balance, PQ_AWB_AUTO),
        ):
            if value is None:
                continue
            com8 = (com8 | bit) if value else (com8 & ~bit)
        self.backend.write_sensor_register(PQ_COM8, com8)

    def set_white_balance(self, red: int, green: int, blue: int) -> None:
        """Set manual AWB gains (0x01/0x02/0x16) and switch AWB to manual."""
        com8 = self.backend.read_sensor_register(PQ_COM8)
        self.backend.write_sensor_register(PQ_COM8, com8 & ~PQ_AWB_AUTO)
        self.backend.write_sensor_register(PQ_RED, int(red) & 0xFF)
        self.backend.write_sensor_register(PQ_GREEN, int(green) & 0xFF)
        self.backend.write_sensor_register(PQ_BLUE, int(blue) & 0xFF)

    def set_ae_targets(self, aew: int | None = None, aeb: int | None = None,
                       agc_ceiling: int | None = None) -> None:
        """Set the AEC/AGC luminance targets and the AGC gain ceiling."""
        if aew is not None:
            self.backend.write_sensor_register(PQ_AEW, max(0, min(0xFF, int(aew))))
        if aeb is not None:
            self.backend.write_sensor_register(PQ_AEB, max(0, min(0xFF, int(aeb))))
        if agc_ceiling is not None:
            try:
                code = AGC_CEILINGS[int(agc_ceiling)]
            except KeyError:
                raise ValueError(
                    "AGC ceiling must be one of %s, got %r"
                    % (sorted(AGC_CEILINGS), agc_ceiling)
                ) from None
            com9 = self.backend.read_sensor_register(PQ_COM9)
            self.backend.write_sensor_register(PQ_COM9, (com9 & 0x1F) | (code << 5))

    def set_digital_gain(self, gain: int) -> None:
        """Set the digital gain (DGCTRL[1:0]: 1x, 2x or 4x)."""
        try:
            code = DIGITAL_GAINS[int(gain)]
        except KeyError:
            raise ValueError(
                "digital gain must be one of %s, got %r"
                % (sorted(DIGITAL_GAINS), gain)
            ) from None
        reg = self.backend.read_sensor_register(PQ_DGCTRL)
        self.backend.write_sensor_register(PQ_DGCTRL, (reg & 0xFC) | code)

    def set_denoise(self, enabled: bool, threshold: int | None = None,
                    strength: int | None = None) -> None:
        """Configure COM34 (``0x63``): de-noise enable, strength and threshold.

        Bit 6 enables de-noise, bit 5 selects ``DNSTH x 4`` instead of x 1, and
        bits [4:0] are the threshold.  The film-mode tables write ``0x63 =
        0x44`` (enabled, threshold 4); an explicit setting here is remembered
        and re-applied after a film-mode change.
        """
        reg = self.backend.read_sensor_register(PQ_COM34)
        reg = (reg | COM34_DENOISE) if enabled else (reg & ~COM34_DENOISE)
        if threshold is not None:
            reg = (reg & ~COM34_DENOISE_THRESHOLD) | (
                max(0, min(COM34_DENOISE_THRESHOLD, int(threshold)))
            )
        if strength is not None:
            if int(strength) not in (1, 4):
                raise ValueError(
                    "de-noise strength must be 1 or 4, got %r" % (strength,)
                )
            if int(strength) == 4:
                reg |= COM34_DENOISE_X4
            else:
                reg &= ~COM34_DENOISE_X4
        self.backend.write_sensor_register(PQ_COM34, reg)
        self._denoise_override = (bool(enabled), threshold, strength)

    def read_denoise(self) -> dict:
        """Read the COM34 de-noise enable, strength and threshold."""
        reg = self.backend.read_sensor_register(PQ_COM34)
        return {
            "denoise_enabled": bool(reg & COM34_DENOISE),
            "denoise_threshold": reg & COM34_DENOISE_THRESHOLD,
            "denoise_strength": 4 if reg & COM34_DENOISE_X4 else 1,
        }

    def auto_exposure(self, target_low: float = 85.0, target_high: float = 105.0,
                      lo: int = 0x01, hi: int = AEC_FRAME_PERIOD_LIMIT,
                      max_iterations: int = 8, timeout: float = 5.0) -> int:
        """Converge the manual exposure on a balanced histogram.

        The controlled value is the **median** grey level (robust to small
        specular spots, unlike the mean), with a highlight guard: when p99.5
        exceeds :data:`HIGHLIGHT_GUARD` the frame is treated as too bright even
        if the median is in range, so a bright patch cannot be blown out by a
        dark surround.

        Uses manual sensor gain (0) because the auto-gain interaction makes the
        brightness non-monotonic at high exposure values. Returns the chosen
        AEC value and leaves the exposure set to it.
        """
        def balanced(frame: np.ndarray) -> float:
            meter = meter_exposure(frame)
            # The median is the goal; highlight clipping is a soft penalty
            # (half weight per level).  Absolute protection would drive the
            # exposure to near-black on slides with a clear border, where
            # p99.5 saturates long before the midtones are usable - the
            # *Protect highlights* mode is for that.
            penalty = 0.5 * max(0.0, meter["p99_5"] - HIGHLIGHT_GUARD)
            return max(1.0, meter["median"] - penalty)

        return self._converge_exposure(
            balanced,
            target_low,
            target_high,
            lo,
            hi,
            max_iterations,
            timeout,
            "balanced auto exposure",
        )

    def auto_exposure_highlight(self, target_low: float = 205.0,
                                target_high: float = 230.0,
                                percentile: float = 99.5,
                                lo: int = 0x01,
                                hi: int = AEC_FRAME_PERIOD_LIMIT,
                                max_iterations: int = 8,
                                timeout: float = 5.0) -> int:
        """Converge the exposure on a target highlight level.

        The metric is the ``percentile``-th grey level, so a small specular
        spot or the clear film border does not dominate the way the maximum
        would.  This protects the brightest real highlights from clipping at
        the cost of a darker 0 EV frame than the balanced search - the
        bracket's +EV frames cover the shadows.
        """
        def metric(frame: np.ndarray) -> float:
            sample = np.asarray(frame)[::4, ::4]
            if sample.ndim == 3:
                sample = sample.astype(np.float32).mean(axis=2)
            else:
                sample = sample.astype(np.float32)
            return float(np.percentile(sample, percentile))

        return self._converge_exposure(
            metric,
            target_low,
            target_high,
            lo,
            hi,
            max_iterations,
            timeout,
            "highlight auto exposure (p%g)" % percentile,
        )

    def _converge_exposure(self, metric, target_low: float, target_high: float,
                           lo: int, hi: int, max_iterations: int,
                           timeout: float, label: str,
                           damping: float = 0.6,
                           settle_frames: int = 3) -> int:
        """Damped proportional search in log-AEC space.

        Exposure is linear in AEC, so ``aec * 2**(damping * log2(target /
        measured))`` steps directly toward the target without assuming a
        response curve.  The step is clamped to ``[lo, hi]`` and damped so a
        noisy measurement cannot oscillate; the best-visited exposure is kept
        (ties prefer the darker one).

        Every step change is followed by *settle_frames* discarded frames:
        the sensor applies a new exposure with a delay of about two frames (and
        the KS transport repeats buffers), so measuring immediately would
        control on a stale image.
        """
        if not self._streaming:
            self.start_stream()
        self._warmup(timeout)
        previous_com8 = self.backend.read_sensor_register(PQ_COM8)
        self.backend.write_sensor_register(0x13, 0x02)  # AGC manual, AWB auto, exposure manual
        self.backend.write_sensor_register(0x00, 0x00)  # gain 0
        target = (target_low + target_high) / 2.0
        # Start from the current exposure when it is usable: the sensor's own
        # AE usually already landed near the right value.
        current = self.backend.read_sensor_register(PQ_AEC) << 3
        aec = max(lo, min(hi, current if current >= lo else 0x20))
        best = None
        last_frame = None
        direction = 0
        flips = 0
        for _ in range(max_iterations):
            self.set_exposure(aec, gain=0)
            # Settle past the exposure latency and repeated KS buffers.
            frame = self._grab_settled(settle_frames, timeout, last_frame)
            last_frame = frame
            value = max(1.0, float(metric(frame)))
            logger.debug("%s: AEC=0x%02X value=%.1f", label, aec, value)
            distance = abs(value - target)
            if (
                best is None
                or distance < best[0] - 1e-9
                or (abs(distance - best[0]) <= 1e-9 and aec < best[1])
            ):
                best = (distance, aec)
            if target_low <= value <= target_high:
                break
            step = damping * math.log2(target / value)
            # Ignore tiny corrections (rounding noise) and clamp the move.
            new_aec = int(round(aec * 2.0 ** step))
            new_aec = max(lo, min(hi, new_aec))
            if new_aec == aec:
                break
            new_direction = 1 if new_aec > aec else -1
            if direction and new_direction != direction:
                flips += 1
                if flips >= 2:
                    # Bouncing between two populations (e.g. a bright spot and
                    # a dark surround): keep the closest one instead of
                    # spending the remaining grabs.
                    break
            direction = new_direction
            aec = new_aec
        chosen = best[1] if best else 0x20
        # Leave AGC manual at gain 0 (the metered result) and put the AWB mode
        # back: the search forced it auto, and callers should not find their
        # white-balance lock silently changed.
        self.set_exposure(chosen, gain=0)
        self.set_picture_modes(auto_white_balance=bool(previous_com8 & PQ_AWB_AUTO))
        logger.info("%s settled at AEC=0x%02X", label, chosen)
        return chosen

    # -- streaming ---------------------------------------------------------
    def start_stream(self) -> None:
        """Start the video stream and switch the backlight on.

        The backlight follows the stream automatically: it is on whenever the
        sensor is running (preview or scan) and off otherwise, so callers never
        have to manage it.
        """
        self.backend.start_stream()
        self._streaming = True
        self._warmup_left = STREAM_WARMUP_FRAMES
        self.set_lamp(True)

    def stop_stream(self) -> None:
        """Switch the backlight off and stop the video stream."""
        try:
            self.set_lamp(False)
        finally:
            try:
                self.backend.stop_stream()
            finally:
                self._streaming = False

    def capture(self, timeout: float = 5.0) -> np.ndarray:
        """Return one frame as HxWx3 RGB uint8, starting the stream if needed."""
        if not self._streaming:
            self.start_stream()
        self._warmup(timeout)
        return self.backend.grab_frame(timeout=timeout)

    def capture_settled(self, settle: float = 0.5, timeout: float = 5.0) -> np.ndarray:
        """Discard frames for ``settle`` seconds, then return a frame.

        Useful after a mode change because the sensor needs time to apply the
        new exposure/gain settings.
        """
        if not self._streaming:
            self.start_stream()
        self._warmup(timeout)
        deadline = time.monotonic() + settle
        while time.monotonic() < deadline:
            self.backend.grab_frame(timeout=timeout)
        return self.backend.grab_frame(timeout=timeout)

    def _warmup(self, timeout: float) -> None:
        """Discard the first dark frames after the stream starts (once)."""
        while self._warmup_left > 0:
            self._warmup_left -= 1
            self._grab_bracket_frame(timeout)

    # -- multi-exposure bracket --------------------------------------------
    def bracket_base_exposure(self, highlight: bool = False) -> tuple[int, int]:
        """Return the ``(aec, gain)`` the bracket should be centred on.

        When the sensor is in continuous AE a single host-side one-shot AE pass
        is run first - targeting the brightest highlights instead of the mean
        when *highlight* is true.  ``auto_exposure()`` has side effects (it
        switches AWB on and leaves AGC automatic), so the pre-bracket AWB gains
        and mode are restored immediately afterwards.  The burst takes the
        AEC/AGC/AWB lock around the frames and restores the state it found
        there.
        """
        if not self._streaming:
            self.start_stream()
        com8 = self.backend.read_sensor_register(PQ_COM8)
        if com8 & PQ_AEC_AUTO:
            wb = self.read_white_balance()
            awb_auto = bool(com8 & PQ_AWB_AUTO)
            logger.info(
                "bracket: running one-shot auto exposure (%s) for the base",
                "highlight" if highlight else "mean",
            )
            try:
                if highlight:
                    self.auto_exposure_highlight()
                else:
                    self.auto_exposure()
            finally:
                # auto_exposure() starts with COM8 = 0x02 and re-enables AGC;
                # put the saved AWB gains/mode back even when it fails.
                try:
                    self.set_white_balance(wb["red"], wb["green"], wb["blue"])
                    if awb_auto:
                        self.set_picture_modes(auto_white_balance=True)
                except Exception:
                    logger.exception("could not restore the white balance after auto exposure")
        state = self.read_exposure()
        return max(1, int(state["aec"])), int(state["gain"]) & 0x7F

    @contextlib.contextmanager
    def preserving_picture_state(self):
        """Snapshot the picture state and restore it afterwards (best effort).

        Wrap a whole bracket with this: the base one-shot AE pass and the
        burst both write exposure, gain, white balance and mode bits, and the
        preview should look the same afterwards.  The context yields the
        snapshot (a :meth:`read_picture_quality` dict).
        """
        state = self.read_picture_quality()
        try:
            yield state
        finally:
            self.restore_picture_state(state)

    def restore_picture_state(self, state: dict) -> None:
        """Best-effort restore of AEC, gain, WB gains and the auto mode bits."""
        actions = (
            ("exposure", lambda: self.set_aec(max(1, int(state["aec"])))),
            ("gain", lambda: self.set_gain(int(state["gain"]) & 0x7F)),
            (
                "white balance",
                lambda: self.set_white_balance(
                    int(state["red"]),
                    int(state["green"]),
                    int(state["blue"]),
                ),
            ),
            (
                "picture modes",
                lambda: self.set_picture_modes(
                    auto_exposure=bool(state["auto_exposure"]),
                    auto_gain=bool(state["auto_gain"]),
                    auto_white_balance=bool(state["auto_white_balance"]),
                ),
            ),
        )
        for label, action in actions:
            try:
                action()
            except Exception:
                logger.exception(
                    "could not restore the %s after a bracket", label
                )

    def capture_bracket(
        self,
        steps: Sequence[tuple[int, int]],
        *,
        settle_frames: int = 3,
        averages: Optional[Sequence[int]] = None,
        timeout: float = 5.0,
        on_frame: Optional[Callable[[int, int, np.ndarray], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
        restore: bool = True,
    ) -> list[np.ndarray]:
        """Grab one frame per ``(aec, gain)`` step with manual AEC/AGC/AWB.

        After each exposure write ``settle_frames`` *new* frames are discarded
        before the kept frame.  A frame only counts as new when its content
        changes, because the Windows KS Sample Grabber repeats buffers; this
        keeps the settle count meaningful on every transport.  ``averages``
        optionally gives a per-step frame count: extra frames are grabbed and
        averaged, which cuts noise at gain-limited +EV steps.  The pre-bracket
        AEC/gain/COM8 state is restored in a ``finally`` block on success, on
        cancellation and on a grab error.  ``should_cancel`` is checked between
        steps; returning True raises :class:`BracketCancelled`.
        """
        steps = [(int(aec), int(gain)) for aec, gain in steps]
        if not steps:
            raise ValueError("a bracket needs at least one step")
        if averages is not None:
            averages = [max(1, int(value)) for value in averages]
            if len(averages) != len(steps):
                raise ValueError("averages must have one entry per step")
        settle_frames = max(0, int(settle_frames))
        if not self._streaming:
            self.start_stream()
        self._warmup(timeout)

        previous = self.read_exposure()
        base_aec = max(1, int(previous["aec"]))
        base_gain = int(previous["gain"]) & 0x7F
        com8 = self.backend.read_sensor_register(PQ_COM8)
        frames: list[np.ndarray] = []
        total = len(steps)
        try:
            # Freeze AEC, AGC and AWB.  The WB gains are deliberately not
            # rewritten: clearing COM8[1] freezes whatever the sensor uses.
            self.set_picture_modes(
                auto_exposure=False, auto_gain=False, auto_white_balance=False
            )
            last_frame = None
            for index, (aec, gain) in enumerate(steps):
                if should_cancel is not None and should_cancel():
                    raise BracketCancelled("bracket cancelled")
                self.set_exposure(aec, gain)
                frame = self._grab_settled(settle_frames, timeout, last_frame)
                count = 1 if averages is None else averages[index]
                if count > 1:
                    stack = [frame]
                    for _ in range(count - 1):
                        frame = self._grab_fresh(timeout, frame)
                        stack.append(frame)
                    frame = np.clip(
                        np.mean(stack, axis=0, dtype=np.float32) + 0.5, 0, 255
                    ).astype(np.uint8)
                last_frame = frame
                frames.append(frame)
                if on_frame is not None:
                    on_frame(index, total, frame)
        finally:
            if restore:
                self._restore_bracket_state(base_aec, base_gain, com8)
        return frames

    def _grab_bracket_frame(self, timeout: float) -> np.ndarray:
        """Grab one frame, accepting an all-black exposure when supported.

        The Windows KS backend rejects blank frames by default; a legitimate
        ``-EV`` frame of a dark slide can be black, so the burst opts in when
        the backend understands the argument (libusb does not).
        """
        grab = self.backend.grab_frame
        supported = getattr(self, "_allow_blank_supported", None)
        if supported is None:
            try:
                supported = "allow_blank" in inspect.signature(grab).parameters
            except (TypeError, ValueError):
                supported = False
            self._allow_blank_supported = supported
        if supported:
            return grab(timeout=timeout, allow_blank=True)
        return grab(timeout=timeout)

    def _grab_settled(
        self,
        settle_frames: int,
        timeout: float,
        previous: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """Discard *settle_frames* new frames and return the next new one.

        "New" means the content changed since the previous grab.  Counting
        content changes instead of grabs makes the settle count mean the same
        on libusb and on the KS Sample Grabber (which repeats buffers).  The
        loop is capped so a frozen stream cannot hang a capture.
        """
        settle_frames = max(0, int(settle_frames))
        last = previous
        seen = 0
        limit = (settle_frames + 1) * SETTLE_GRAB_FACTOR + 2
        frame = last
        for _ in range(limit):
            frame = self._grab_bracket_frame(timeout)
            if last is None or _frame_fingerprint(frame) != _frame_fingerprint(last):
                seen += 1
                if seen > settle_frames:
                    return frame
            last = frame
        return frame

    def _grab_fresh(
        self, timeout: float, previous: Optional[np.ndarray] = None
    ) -> np.ndarray:
        """Return a frame whose content differs from *previous* (capped).

        Used by the one-shot exposure search: the KS Sample Grabber can hand
        back the same buffer again, and measuring it would evaluate the
        previous AEC value.
        """
        last = previous
        frame = None
        for _ in range(FRESH_GRAB_ATTEMPTS):
            frame = self._grab_bracket_frame(timeout)
            if last is None or _frame_fingerprint(frame) != _frame_fingerprint(last):
                return frame
            last = frame
        return frame

    def _restore_bracket_state(self, aec: int, gain: int, com8: int) -> None:
        """Best-effort restore of AEC/gain and the exact pre-bracket COM8."""
        try:
            self.set_exposure(aec, gain)
        except Exception:
            logger.exception("could not restore the exposure after a bracket")
        try:
            self.backend.write_sensor_register(PQ_COM8, com8)
        except Exception:
            logger.exception("could not restore the picture modes after a bracket")

    def reset_button_debounce(self) -> None:
        """Start a fresh debounce window after a long capture.

        The physical button may still be held when a bracket finishes; this
        prevents the release/repress edge from starting a second burst
        immediately.
        """
        self._last_button = time.monotonic()

    # -- still capture -----------------------------------------------------
    @property
    def button_available(self) -> bool:
        """Always True: the button is on OV550 GPIO2, readable on every transport."""
        return True

    def poll_button(self, timeout: float = 0.0) -> bool:
        """Return True exactly once per physical button press.

        The button is OV550 GPIO2, active low: bit 2 of the GPIO input
        register (0x22) clears while it is held - verified on the scanner,
        where 0x22 toggles between 0xFD (released) and 0xF9 (pressed).  Every
        transport can read bridge registers, so this works through libusb and
        the Windows KS driver alike.  When the transport also provides the
        interrupt event pipe (endpoint 0x83), it is drained as a second
        trigger, because the firmware does not raise it in every setup.

        Reports a press only on the released -> pressed edge, debounced, and
        blocks at most *timeout* seconds.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            now = time.monotonic()
            activity = False
            pressed = not (self.backend.read_bridge_register(BUTTON_GPIO_REGISTER)
                           & BUTTON_GPIO_MASK)
            if pressed and not self._button_down:
                activity = True
            self._button_down = pressed
            if getattr(self.backend, "event_source", None) == "button":
                if self.backend.read_event(0.0):
                    activity = True
            if activity and now - self._last_button >= BUTTON_DEBOUNCE:
                self._last_button = now
                logger.info("scanner button pressed")
                return True
            if now >= deadline:
                return False
            time.sleep(BUTTON_POLL_INTERVAL)

    def trigger_still(self) -> None:
        """Clear the OV550 GPIO pulse-detect latches, as the vendor app does at capture.

        Register ``0x31`` (GPIO_P) bits 0-3 clear pulses on GPIO0-3; the INF's
        still-image configuration uses GPIO2 (mask ``0x04``).
        """
        self.backend.write_bridge_register(0x31, 0x07)

    def capture_still(self, settle: float = 0.3, timeout: float = 5.0) -> np.ndarray:
        """Trigger a still capture and return the following frame."""
        self.trigger_still()
        return self.capture_settled(settle=settle, timeout=timeout)

    def capture_flat_field(self, blur: int = 31) -> np.ndarray:
        """Capture a blurred frame of uniform illumination (for lens shading).

        Point the scanner at an empty, backlit film gate (no film/slide) and
        pass the result as ``flat`` to filmscan.processing.process_frame.
        """
        import cv2

        frame = self.capture_settled(settle=0.2)
        k = max(3, blur | 1)
        return cv2.GaussianBlur(frame, (k, k), 0)

    def wait_stable(self, timeout: float = 8.0, tolerance: float = 1.0,
                    needed: int = 3) -> float:
        """Grab frames until the mean brightness stops changing.

        Returns the last mean. Used after a sensor soft reset, when auto
        exposure needs a few seconds to converge.
        """
        if not self._streaming:
            self.start_stream()
        self._warmup(5.0)
        deadline = time.monotonic() + timeout
        last = None
        stable = 0
        while time.monotonic() < deadline:
            frame = self.backend.grab_frame(timeout=5.0)
            mean = float(frame.mean())
            if last is not None and abs(mean - last) < tolerance:
                stable += 1
                if stable >= needed:
                    return mean
            else:
                stable = 0
            last = mean
        return last if last is not None else 0.0
