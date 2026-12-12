"""Offline tests for the Scanner lifecycle: the backlight follows the stream."""
import unittest
from unittest import mock
from unittest.mock import MagicMock

import numpy as np

from fakes import FakeBackend, frame
from filmscan.backends.base import ScannerBackend, ScannerError
from filmscan.bracketing import BracketCancelled
from filmscan.processing import meter_exposure
from filmscan.scanner import (
    AEC_FRAME_PERIOD_LIMIT,
    HIGHLIGHT_GUARD,
    STREAM_WARMUP_FRAMES,
    Scanner,
)


class ExposureFakeBackend(FakeBackend):
    """Fake whose frame brightness follows the AEC registers (mean = AEC/8).

    ``repeat`` models the KS Sample Grabber handing out the same buffer
    several times.
    """

    def __init__(self, repeat: int = 1) -> None:
        super().__init__()
        self.repeat = max(1, int(repeat))
        self._repeat_left = 0
        self._cached = np.zeros((8, 12, 3), dtype=np.uint8)
        self._generated = 0

    def grab_frame(self, timeout: float = 5.0, allow_blank=None) -> np.ndarray:
        self.grabs.append({"timeout": timeout, "allow_blank": allow_blank})
        if self._repeat_left <= 0:
            aec = (
                (self.sensor.get(0x10, 0) << 3)
                | (self.sensor.get(0x04, 0) & 0x07)
                | ((self.sensor.get(0x45, 0) & 0x3F) << 11)
            )
            value = min(255, max(0, aec // 8))
            self._cached = np.full((8, 12, 3), value, dtype=np.uint8)
            # Real frames differ from each other (noise); only repeated KS
            # buffers are byte-identical.  One evolving pixel models that.
            self._cached[0, 0, 0] = (self._generated * 37) % 251
            self._generated += 1
            self._repeat_left = self.repeat
        self._repeat_left -= 1
        return self._cached.copy()


class HighlightExposureBackend(FakeBackend):
    """Dark frame with a small bright patch, both scaled by the AEC."""

    def __init__(self) -> None:
        super().__init__()
        self._generated = 0

    def grab_frame(self, timeout: float = 5.0, allow_blank=None) -> np.ndarray:
        self.grabs.append({"timeout": timeout, "allow_blank": allow_blank})
        aec = (
            (self.sensor.get(0x10, 0) << 3)
            | (self.sensor.get(0x04, 0) & 0x07)
            | ((self.sensor.get(0x45, 0) & 0x3F) << 11)
        )
        scale = aec / 512.0
        image = np.full((32, 32, 3), min(255, int(40 * scale)), dtype=np.uint8)
        # 6x6 = 3.5% of the frame: enough that p99.5 lands inside the patch.
        image[0:6, 0:6] = min(255, int(255 * scale))
        image[7, 7, 0] = (self._generated * 37) % 251  # per-frame noise
        self._generated += 1
        return image


class LatencyFakeBackend(FakeBackend):
    """Frame brightness lags the AEC writes by ``latency`` grabs, like real hardware."""

    def __init__(self, latency: int = 2) -> None:
        super().__init__()
        self.latency = int(latency)
        self._pending = [0] * self.latency
        self._generated = 0

    def grab_frame(self, timeout: float = 5.0, allow_blank=None) -> np.ndarray:
        self.grabs.append({"timeout": timeout, "allow_blank": allow_blank})
        aec = (
            (self.sensor.get(0x10, 0) << 3)
            | (self.sensor.get(0x04, 0) & 0x07)
            | ((self.sensor.get(0x45, 0) & 0x3F) << 11)
        )
        # The frame shows the exposure written `latency` grabs ago.
        shown = self._pending.pop(0) if self._pending else 0
        self._pending.append(aec)
        value = min(255, max(0, shown // 8))
        image = np.full((8, 12, 3), value, dtype=np.uint8)
        image[0, 0, 0] = (self._generated * 37) % 251  # per-frame noise
        self._generated += 1
        return image


class AutoExposureRangeTests(unittest.TestCase):
    def test_auto_exposure_reaches_targets_above_the_old_0x40_bound(self):
        # The old search range stopped at AEC 0x40 (mean 8 here); the measured
        # frame-period limit is what makes dark scenes reachable.
        scanner = Scanner(ExposureFakeBackend())
        scanner.open()
        scanner.start_stream()
        chosen = scanner.auto_exposure()
        self.assertGreater(chosen, 0x40)
        self.assertLessEqual(chosen, AEC_FRAME_PERIOD_LIMIT)
        self.assertGreaterEqual(chosen // 8, 85)
        self.assertLessEqual(chosen // 8, 105)

    def test_auto_exposure_skips_repeated_frames(self):
        # The KS Sample Grabber repeats buffers; measuring them would evaluate
        # the previous AEC and mis-converge the search.
        scanner = Scanner(ExposureFakeBackend(repeat=3))
        scanner.open()
        scanner.start_stream()
        chosen = scanner.auto_exposure()
        self.assertGreaterEqual(chosen // 8, 85)
        self.assertLessEqual(chosen // 8, 105)

    def test_auto_exposure_converges_before_the_iteration_limit(self):
        backend = ExposureFakeBackend()
        scanner = Scanner(backend)
        scanner.open()
        scanner.start_stream()
        before = len(backend.grabs)
        chosen = scanner.auto_exposure()
        # 3 warmup grabs plus the settled steps; bounded by the 12-iteration
        # budget of the search.
        self.assertLess(len(backend.grabs) - before, 3 + 9 * 3)
        self.assertGreaterEqual(chosen // 8, 85)
        self.assertLessEqual(chosen // 8, 105)

    def test_the_settle_count_covers_the_exposure_latency(self):
        # The fake shows each exposure two grabs late; measuring immediately
        # would control on stale frames (this was a real hardware failure).
        scanner = Scanner(LatencyFakeBackend(latency=2))
        scanner.open()
        scanner.start_stream()
        chosen = scanner.auto_exposure()
        self.assertGreaterEqual(chosen // 8, 85)
        self.assertLessEqual(chosen // 8, 105)

    def test_balanced_ae_keeps_midtones_despite_clipping(self):
        # The patch scene saturates at most exposures; the median must still
        # reach its band instead of the AE collapsing to the darkest point.
        scanner = Scanner(HighlightExposureBackend())
        scanner.open()
        scanner.start_stream()
        scanner.auto_exposure()
        meter = meter_exposure(scanner.backend.grab_frame(timeout=5.0))
        self.assertGreaterEqual(meter["median"], 70)

    def test_balanced_ae_never_overshoots_the_median_only_search(self):
        # The guard is a soft bias: it must not push the exposure brighter
        # than the plain median search, and the median must stay in band.
        scanner = Scanner(HighlightExposureBackend())
        scanner.open()
        scanner.start_stream()
        guarded = scanner.auto_exposure()
        meter = meter_exposure(scanner.backend.grab_frame(timeout=5.0))
        median_only = scanner._converge_exposure(
            lambda frame: meter_exposure(frame)["median"],
            85.0, 105.0, 0x01, AEC_FRAME_PERIOD_LIMIT, 12, 5.0, "median only",
        )
        self.assertLessEqual(guarded, median_only * 1.1)
        self.assertGreaterEqual(meter["median"], 70)


class HighlightExposureTests(unittest.TestCase):
    def test_highlight_target_uses_a_lower_exposure_than_the_mean(self):
        # The balanced search is already highlight-guarded, so compare the
        # highlight search with the same controller on the median alone.
        scanner = Scanner(HighlightExposureBackend())
        scanner.open()
        scanner.start_stream()
        highlight_aec = scanner.auto_exposure_highlight()
        meter = meter_exposure(scanner.backend.grab_frame(timeout=5.0))
        self.assertGreaterEqual(meter["p99_5"], 205)
        self.assertLessEqual(meter["p99_5"], 230)
        median_only = scanner._converge_exposure(
            lambda frame: meter_exposure(frame)["median"],
            85.0, 105.0, 0x01, AEC_FRAME_PERIOD_LIMIT, 12, 5.0, "median only",
        )
        self.assertLess(highlight_aec, median_only)


class StreamWarmupTests(unittest.TestCase):
    """The first frames after the stream starts are dark; discard them once."""

    def setUp(self):
        self.backend = FakeBackend()
        self.scanner = Scanner(self.backend)
        self.scanner.open()

    def test_first_capture_discards_the_dark_frames_once(self):
        self.scanner.start_stream()
        self.scanner.capture()
        self.assertEqual(len(self.backend.grabs), 1 + STREAM_WARMUP_FRAMES)
        self.scanner.capture()
        self.assertEqual(len(self.backend.grabs), 2 + STREAM_WARMUP_FRAMES)

    def test_warmup_repeats_after_a_stream_restart(self):
        self.scanner.start_stream()
        self.scanner.capture()
        self.scanner.stop_stream()
        self.scanner.start_stream()
        before = len(self.backend.grabs)
        self.scanner.capture()
        self.assertEqual(
            len(self.backend.grabs), before + 1 + STREAM_WARMUP_FRAMES
        )


class PictureStatePreservationTests(unittest.TestCase):
    """A bracket puts the sensor back exactly as it found it."""

    def setUp(self):
        self.backend = FakeBackend()
        self.scanner = Scanner(self.backend)
        self.scanner.open()
        self.scanner.start_stream()
        self.scanner.capture()  # consume the post-start dark frames
        self.scanner.set_exposure(128, 5)
        self.backend.sensor.update(
            {0x13: 0x07, 0x02: 0x70, 0x16: 0x60, 0x01: 0x50}
        )

    def snapshot(self):
        state = self.scanner.read_exposure()
        return (
            state["aec"],
            state["gain"],
            self.backend.sensor[0x13],
            self.backend.sensor[0x02],
            self.backend.sensor[0x16],
            self.backend.sensor[0x01],
        )

    def test_context_restores_everything_after_the_block(self):
        before = self.snapshot()
        with self.scanner.preserving_picture_state():
            self.scanner.set_exposure(900, 40)
            self.scanner.set_white_balance(1, 2, 3)
            self.scanner.set_picture_modes(False, False, False)
        self.assertEqual(self.snapshot(), before)

    def test_context_restores_on_an_exception(self):
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            with self.scanner.preserving_picture_state():
                self.scanner.set_exposure(900, 40)
                raise RuntimeError("boom")
        self.assertEqual(self.snapshot(), before)


class CaptureBracketTests(unittest.TestCase):
    """Manual-exposure bursts: sequencing, locking and state restore."""

    def setUp(self):
        self.backend = FakeBackend()
        self.scanner = Scanner(self.backend)
        self.scanner.open()
        self.scanner.start_stream()
        # Consume the post-start dark frames so grab counts below are exact.
        self.scanner.capture()
        self.backend.grabs.clear()
        # Pre-bracket sensor state: AEC 128, analog gain 5, all auto modes on.
        self.scanner.set_exposure(128, 5)
        self.backend.sensor.update({0x13: 0x07, 0x02: 0x70, 0x16: 0x60, 0x01: 0x50})

    def state(self):
        return self.scanner.read_exposure()

    def test_one_frame_per_step_with_settle_frames(self):
        values = iter(range(1, 100))
        self.backend.image_factory = lambda _backend: frame(next(values))
        frames = self.scanner.capture_bracket(
            [(32, 0), (128, 5), (512, 5)], settle_frames=2
        )
        self.assertEqual(len(frames), 3)
        # Three steps, each preceded by two discarded frames.
        self.assertEqual(len(self.backend.grabs), 3 * 3)
        self.assertTrue(all(g["allow_blank"] for g in self.backend.grabs))
        for result in frames:
            self.assertEqual(result.shape, frame().shape)

    def test_every_step_is_written_and_on_frame_reports_progress(self):
        progress = []
        with mock.patch.object(
            self.scanner, "set_exposure", wraps=self.scanner.set_exposure
        ) as set_exposure:
            self.scanner.capture_bracket(
                [(32, 0), (128, 5), (512, 5)],
                settle_frames=0,
                on_frame=lambda index, total, _frame: progress.append(
                    (index, total)
                ),
            )
        for step in ((32, 0), (128, 5), (512, 5)):
            set_exposure.assert_any_call(*step)
        self.assertEqual(progress, [(0, 3), (1, 3), (2, 3)])

    def test_settling_counts_new_frames_not_repeated_grabs(self):
        values = iter(range(1, 100))
        self.backend.image_factory = lambda _backend: frame(next(values))
        self.backend.repeat = 2  # each buffer delivered twice, like KS
        self.scanner.capture_bracket([(64, 0)], settle_frames=2)
        # Two discarded + one kept new frame, each delivered twice.
        self.assertEqual(len(self.backend.grabs), 5)

    def test_settling_is_bounded_when_frames_never_change(self):
        self.scanner.capture_bracket([(64, 0)], settle_frames=3)
        self.assertLessEqual(len(self.backend.grabs), (3 + 1) * 3 + 2)

    def test_averages_extra_frames_at_a_step(self):
        values = iter(range(10, 200, 10))
        self.backend.image_factory = lambda _backend: frame(next(values))
        frames = self.scanner.capture_bracket(
            [(64, 0)], settle_frames=0, averages=[3]
        )
        # The kept frame plus two more new frames, averaged together.
        self.assertEqual(len(self.backend.grabs), 3)
        self.assertEqual(int(frames[0][0, 0, 0]), 20)  # (10 + 20 + 30) / 3

    def test_state_is_restored_after_a_successful_burst(self):
        self.scanner.capture_bracket([(32, 0), (512, 0)], settle_frames=0)
        self.assertEqual(self.backend.sensor[0x13], 0x07)
        state = self.state()
        self.assertEqual((state["aec"], state["gain"]), (128, 5))
        # The burst locks the modes but never rewrites the WB gains.
        self.assertEqual(
            (self.backend.sensor[0x02], self.backend.sensor[0x16],
             self.backend.sensor[0x01]),
            (0x70, 0x60, 0x50),
        )

    def test_state_is_restored_when_the_burst_is_cancelled(self):
        calls = []

        def should_cancel():
            calls.append(True)
            return len(calls) > 1

        with self.assertRaises(BracketCancelled):
            self.scanner.capture_bracket(
                [(32, 0), (512, 0)], settle_frames=1, should_cancel=should_cancel
            )
        self.assertEqual(len(calls), 2)  # cancelled before the second frame
        self.assertEqual(self.backend.sensor[0x13], 0x07)
        state = self.state()
        self.assertEqual((state["aec"], state["gain"]), (128, 5))

    def test_cancelling_before_the_first_frame_grabs_nothing(self):
        with self.assertRaises(BracketCancelled):
            self.scanner.capture_bracket(
                [(32, 0)], settle_frames=0, should_cancel=lambda: True
            )
        self.assertEqual(self.backend.grabs, [])
        self.assertEqual(self.backend.sensor[0x13], 0x07)

    def test_state_is_restored_after_a_grab_error(self):
        self.backend.grab_error = ScannerError("usb gone")
        with self.assertRaises(ScannerError):
            self.scanner.capture_bracket([(32, 0)], settle_frames=0)
        self.assertEqual(self.backend.sensor[0x13], 0x07)
        state = self.state()
        self.assertEqual((state["aec"], state["gain"]), (128, 5))

    def test_a_black_frame_is_allowed_when_the_backend_supports_it(self):
        backend = FakeBackend(image=frame(0))
        backend.reject_blank = True
        scanner = Scanner(backend)
        scanner.open()
        scanner.start_stream()
        frames = scanner.capture_bracket([(1, 0), (2, 0)], settle_frames=0)
        self.assertEqual(len(frames), 2)
        self.assertTrue(all(g["allow_blank"] for g in backend.grabs))

    def test_restore_can_be_switched_off(self):
        self.scanner.capture_bracket(
            [(32, 0), (512, 0)], settle_frames=0, restore=False
        )
        self.assertEqual(self.backend.sensor[0x13] & 0x07, 0x00)
        self.assertEqual(self.state()["aec"], 512)

    def test_bracket_base_skips_auto_exposure_when_aec_is_manual(self):
        self.backend.sensor[0x13] = 0x06  # AEC and AGC manual
        with mock.patch.object(self.scanner, "auto_exposure") as auto:
            self.assertEqual(self.scanner.bracket_base_exposure(), (128, 5))
        auto.assert_not_called()

    def test_bracket_base_uses_the_highlight_search_when_requested(self):
        self.backend.sensor[0x13] = 0x03  # AEC auto

        def fake_highlight():
            self.backend.sensor[0x13] = 0x06
            self.scanner.set_exposure(300, 0)
            return 300

        with mock.patch.object(
            self.scanner, "auto_exposure_highlight", side_effect=fake_highlight
        ) as highlight, mock.patch.object(self.scanner, "auto_exposure") as mean:
            base = self.scanner.bracket_base_exposure(highlight=True)
        highlight.assert_called_once_with()
        mean.assert_not_called()
        self.assertEqual(base[0], 300)

    def test_bracket_base_runs_one_shot_ae_and_restores_the_awb_gains(self):
        def fake_auto():
            # auto_exposure() really starts with COM8 = 0x02 and leaves AGC
            # automatic; the bracket base must undo the WB side effect.
            self.backend.sensor[0x13] = 0x06
            self.scanner.set_exposure(77, 0)
            return 77

        with mock.patch.object(self.scanner, "auto_exposure", side_effect=fake_auto) as auto:
            base = self.scanner.bracket_base_exposure()
        auto.assert_called_once_with()
        self.assertEqual(base, (77, 0))
        self.assertEqual(self.backend.sensor[0x13] & 0x02, 0x02)  # AWB back on
        self.assertEqual(
            (self.backend.sensor[0x02], self.backend.sensor[0x16],
             self.backend.sensor[0x01]),
            (0x70, 0x60, 0x50),
        )

    def test_an_ae_first_burst_restores_the_pre_bracket_modes(self):
        def fake_auto():
            self.backend.sensor[0x13] = 0x02
            self.scanner.set_exposure(77, 0)
            return 77

        with mock.patch.object(self.scanner, "auto_exposure", side_effect=fake_auto):
            base_aec, base_gain = self.scanner.bracket_base_exposure()
            self.scanner.capture_bracket(
                [(32, base_gain), (base_aec, base_gain)], settle_frames=0
            )
        # The AE pass leaves AEC/AGC manual, but AWB mode and all gains return
        # to their pre-bracket values.
        self.assertEqual(self.backend.sensor[0x13] & 0x02, 0x02)
        self.assertEqual(
            (self.backend.sensor[0x02], self.backend.sensor[0x16],
             self.backend.sensor[0x01]),
            (0x70, 0x60, 0x50),
        )

    def test_zero_aec_is_planned_as_one(self):
        for register in (0x10, 0x04, 0x45):
            self.backend.sensor[register] = 0
        self.backend.sensor[0x13] = 0x06
        self.assertEqual(self.scanner.bracket_base_exposure(), (1, 5))

    def test_a_failed_ae_pass_still_restores_the_awb_gains(self):
        def broken_auto():
            self.backend.sensor[0x13] = 0x02
            raise ScannerError("ae failed")

        with mock.patch.object(self.scanner, "auto_exposure", side_effect=broken_auto):
            with self.assertRaises(ScannerError):
                self.scanner.bracket_base_exposure()
        self.assertEqual(
            (self.backend.sensor[0x02], self.backend.sensor[0x16],
             self.backend.sensor[0x01]),
            (0x70, 0x60, 0x50),
        )

    def test_reset_button_debounce_suppresses_an_immediate_press(self):
        self.scanner.reset_button_debounce()
        self.backend.bridge[0x22] = 0xF9  # pressed
        self.assertFalse(self.scanner.poll_button(timeout=0))


class ScannerLampTests(unittest.TestCase):
    def setUp(self):
        self.backend = MagicMock(spec=ScannerBackend)
        self.scanner = Scanner(self.backend)

    def test_start_stream_turns_the_backlight_on(self):
        self.scanner.start_stream()
        self.backend.start_stream.assert_called_once_with()
        self.backend.write_bridge_register.assert_any_call(0x21, 0x10)
        self.backend.write_bridge_register.assert_any_call(0x23, 0x10)

    def test_stop_stream_turns_the_backlight_off(self):
        self.scanner.start_stream()
        self.backend.write_bridge_register.reset_mock()
        self.scanner.stop_stream()
        self.backend.write_bridge_register.assert_any_call(0x23, 0x00)
        self.backend.stop_stream.assert_called_once_with()

    def test_stop_stream_still_stops_after_a_failed_lamp_write(self):
        self.scanner.start_stream()
        self.backend.write_bridge_register.side_effect = ScannerError("usb gone")
        with self.assertRaises(ScannerError):
            self.scanner.stop_stream()
        self.backend.stop_stream.assert_called_once_with()
        self.assertFalse(self.scanner._streaming)

    def test_close_turns_the_backlight_off_and_releases_the_device(self):
        self.scanner.open()
        self.scanner.start_stream()
        self.backend.write_bridge_register.reset_mock()
        self.scanner.close()
        self.backend.write_bridge_register.assert_any_call(0x23, 0x00)
        self.backend.stop_stream.assert_called_once_with()
        self.backend.close.assert_called_once_with()

    def test_capture_starts_the_stream_with_the_backlight_on(self):
        self.scanner.capture()
        self.backend.start_stream.assert_called_once_with()
        self.backend.write_bridge_register.assert_any_call(0x23, 0x10)


class PictureQualityTests(unittest.TestCase):
    """AEC / AGC / AWB register handling (datasheet Table 11)."""

    def setUp(self):
        self.backend = MagicMock(spec=ScannerBackend)
        self.registers = {}
        self.backend.read_sensor_register.side_effect = (
            lambda reg: self.registers.get(reg, 0)
        )

        def write(reg, value):
            self.registers[reg] = value & 0xFF

        self.backend.write_sensor_register.side_effect = write
        self.scanner = Scanner(self.backend)

    def test_set_exposure_splits_the_17_bit_value(self):
        self.scanner.set_exposure(0x12345)
        self.assertEqual(self.registers[0x10], 0x68)  # AEC[10:3]
        self.assertEqual(self.registers[0x04], 0x05)  # AEC[2:0]
        self.assertEqual(self.registers[0x45], 0x24)  # AEC[16:11]
        self.assertEqual(self.registers[0x13] & 0x05, 0x04)  # AEC manual, AGC auto

    def test_set_exposure_preserves_mirror_and_flip(self):
        self.registers[0x04] = 0xC0
        self.scanner.set_exposure(0x2)
        self.assertEqual(self.registers[0x04], 0xC2)

    def test_set_exposure_with_gain_switches_agc_to_manual(self):
        self.registers[0x13] = 0x06
        self.scanner.set_exposure(0x20, gain=0x20)
        self.assertEqual(self.registers[0x00], 0x20)
        self.assertEqual(self.registers[0x13] & 0x04, 0x00)
        self.assertEqual(self.registers[0x13] & 0x01, 0x00)

    def test_set_exposure_keeps_the_awb_bit(self):
        self.registers[0x13] = 0x02
        self.scanner.set_exposure(0x10)
        self.assertEqual(self.registers[0x13] & 0x02, 0x02)
        self.assertEqual(self.registers[0x13] & 0x04, 0x04)

    def test_set_aec_preserves_gain_and_awb_modes(self):
        self.registers.update({0x13: 0x07, 0x45: 0x80, 0x04: 0xF5})
        self.scanner.set_aec(0x1234)
        state = self.scanner.read_exposure()
        self.assertEqual(state["aec"], 0x1234)
        # AEC auto cleared; AGC auto and AWB auto untouched.
        self.assertEqual(self.registers[0x13], 0x06)
        self.assertEqual(self.registers[0x45] & 0xC0, 0x80)
        self.assertEqual(self.registers[0x04] & 0xF8, 0xF0)

    def test_set_gain_preserves_exposure_and_awb_modes(self):
        self.registers.update({0x13: 0x07, 0x45: 0x03})
        self.scanner.set_gain(0x30)
        self.assertEqual(self.registers[0x00], 0x30)
        # AGC auto cleared; AEC auto and AWB auto untouched.
        self.assertEqual(self.registers[0x13], 0x03)
        self.assertEqual(self.registers[0x45] & 0x3F, 0x03)

    def test_read_exposure_reassembles_aec(self):
        self.registers.update({0x10: 0x68, 0x04: 0x45, 0x45: 0x24, 0x00: 0x20})
        state = self.scanner.read_exposure()
        self.assertEqual(state["aec"], 0x12345)
        self.assertEqual(state["gain"], 0x20)
        self.assertAlmostEqual(state["gain_multiplier"], 2.0)
        self.assertEqual(state["agc_high"], 0)

    def test_read_exposure_reports_mode_bits_and_targets(self):
        self.registers.update({0x13: 0x07, 0x14: 0x40, 0x24: 0x78, 0x25: 0x68})
        state = self.scanner.read_exposure()
        self.assertTrue(state["auto_exposure"])
        self.assertTrue(state["auto_gain"])
        self.assertTrue(state["auto_white_balance"])
        self.assertEqual(state["agc_ceiling"], 8)  # COM9[7:5] = 010
        self.assertEqual((state["aew"], state["aeb"]), (0x78, 0x68))

    def test_set_picture_modes_keeps_other_bits(self):
        self.registers[0x13] = 0x80  # AEC speed bit
        self.scanner.set_picture_modes(auto_exposure=True, auto_gain=False)
        self.assertEqual(self.registers[0x13], 0x81)
        self.scanner.set_picture_modes(auto_white_balance=False)
        self.assertEqual(self.registers[0x13], 0x81)

    def test_set_white_balance_writes_gains_and_disables_awb(self):
        self.registers[0x13] = 0x02
        self.scanner.set_white_balance(red=0x70, green=0x60, blue=0x50)
        self.assertEqual(self.registers[0x02], 0x70)
        self.assertEqual(self.registers[0x16], 0x60)
        self.assertEqual(self.registers[0x01], 0x50)
        self.assertEqual(self.registers[0x13] & 0x02, 0x00)

    def test_read_white_balance(self):
        self.registers.update({0x01: 1, 0x02: 2, 0x16: 3})
        self.assertEqual(
            self.scanner.read_white_balance(), {"red": 2, "green": 3, "blue": 1}
        )

    def test_set_ae_targets_and_ceiling(self):
        self.registers[0x14] = 0x02  # frame-drop bit must survive
        self.scanner.set_ae_targets(aew=0x90, aeb=0x40, agc_ceiling=16)
        self.assertEqual(self.registers[0x24], 0x90)
        self.assertEqual(self.registers[0x25], 0x40)
        self.assertEqual(self.registers[0x14], 0x62)

    def test_set_ae_targets_rejects_an_unknown_ceiling(self):
        with self.assertRaises(ValueError):
            self.scanner.set_ae_targets(agc_ceiling=3)

    def test_set_digital_gain(self):
        self.registers[0x83] = 0xFC
        self.scanner.set_digital_gain(2)
        self.assertEqual(self.registers[0x83], 0xFD)
        with self.assertRaises(ValueError):
            self.scanner.set_digital_gain(3)

    def test_read_picture_quality_includes_wb_and_digital_gain(self):
        self.registers.update({0x01: 1, 0x02: 2, 0x16: 3, 0x83: 0x02, 0x89: 0x29})
        state = self.scanner.read_picture_quality()
        self.assertEqual(state["digital_gain"], 4)
        self.assertTrue(state["awb_gain_enable"])
        self.assertIn("aec", state)

    def test_agc_gain_formula(self):
        from filmscan.scanner import agc_gain

        self.assertEqual(agc_gain(0x00), 1.0)
        self.assertEqual(agc_gain(0x10), 2.0)
        self.assertEqual(agc_gain(0x70), 8.0)
        self.assertAlmostEqual(agc_gain(0x7F), 15.5)

    def test_set_denoise_read_modify_write(self):
        self.registers[0x63] = 0x44  # vendor film-mode value: on, x1, threshold 4
        self.scanner.set_denoise(False, threshold=9, strength=4)
        self.assertEqual(self.registers[0x63], 0x20 | 9)

    def test_set_denoise_rejects_unknown_strength(self):
        with self.assertRaises(ValueError):
            self.scanner.set_denoise(True, strength=2)

    def test_read_denoise(self):
        self.registers[0x63] = 0x44
        self.assertEqual(
            self.scanner.read_denoise(),
            {
                "denoise_enabled": True,
                "denoise_threshold": 4,
                "denoise_strength": 1,
            },
        )

    def test_film_mode_reapplies_the_denoise_override(self):
        self.scanner.set_denoise(False, threshold=2, strength=1)
        self.scanner.apply_mode("negative")  # the table writes 0x63 = 0x44
        self.assertEqual(self.registers[0x63], 0x02)


if __name__ == "__main__":
    unittest.main()
