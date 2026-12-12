"""Unit tests for bracket planning, alignment and exposure fusion."""
from __future__ import annotations

import unittest
from unittest import mock

import cv2
import numpy as np

from filmscan.bracketing import (
    MAX_BRACKET_FRAMES,
    BracketProfile,
    BracketStep,
    align_frames,
    merge_exposures,
    plan_bracket,
)
from filmscan.scanner import AEC_FRAME_PERIOD_LIMIT, AEC_MAX, agc_gain


def scene(height=48, width=64) -> np.ndarray:
    """A horizontal gradient with a colour tint, RGB float32 in [0, 1]."""
    ramp = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :, None]
    colour = np.array([1.0, 0.8, 0.6], dtype=np.float32)
    return np.repeat(np.repeat(ramp, height, axis=0), 3, axis=2) * colour


def textured_scene(height=96, width=128) -> np.ndarray:
    """A blocky uint8 RGB scene with enough edges for ECC to lock onto."""
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:, :] = 30
    image[10:30, 20:50] = 210
    image[40:80, 60:100] = 120
    image[55:70, 10:40] = 245
    image[20:50, 90:120] = 170
    image[72:90, 30:80] = 90
    image[5:15, 100:125] = 60
    return image


def shift_frame(frame: np.ndarray, dx: int, dy: int) -> np.ndarray:
    """Translate *frame* by (dx, dy), replicating the border."""
    return cv2.warpAffine(
        frame,
        np.float32([[1.0, 0.0, dx], [0.0, 1.0, dy]]),
        (frame.shape[1], frame.shape[0]),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )


def mean_abs_diff(first: np.ndarray, second: np.ndarray) -> float:
    return float(
        np.abs(first.astype(np.float32) - second.astype(np.float32)).mean()
    )


def expose(image: np.ndarray, multiplier: float) -> np.ndarray:
    """Render *image* at an exposure multiplier, clipped and quantized."""
    return np.clip(image * multiplier * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)


class BracketProfileTests(unittest.TestCase):
    def test_offsets_are_centred_and_ascending(self):
        self.assertEqual(BracketProfile(3, 2.0).offsets, (-2.0, 0.0, 2.0))
        self.assertEqual(BracketProfile(5, 2.0).offsets, (-4.0, -2.0, 0.0, 2.0, 4.0))
        self.assertEqual(BracketProfile(5, 1.0).offsets, (-2.0, -1.0, 0.0, 1.0, 2.0))

    def test_defaults(self):
        profile = BracketProfile()
        self.assertEqual(profile.frames, 3)
        self.assertEqual(profile.ev_step, 1.0)
        self.assertFalse(profile.align)
        self.assertEqual(profile.method, "mertens")

    def test_validation(self):
        for frames in (0, MAX_BRACKET_FRAMES + 1):
            with self.assertRaises(ValueError):
                BracketProfile(frames=frames)
        for step in (0.0, -1.0, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                BracketProfile(ev_step=step)
        with self.assertRaises(ValueError):
            BracketProfile(settle_frames=-1)
        with self.assertRaises(ValueError):
            BracketProfile(method="debevec")

    def test_from_mapping(self):
        profile = BracketProfile.from_mapping(
            {"frames": 5, "ev_step": 1, "align": True, "settle_frames": 2}
        )
        self.assertEqual(profile, BracketProfile(5, 1.0, align=True, settle_frames=2))

    def test_explicit_offsets_override_the_symmetric_layout(self):
        profile = BracketProfile(explicit_offsets=(-1.0, 0.0, 1.5))
        self.assertEqual(profile.frames, 3)
        self.assertEqual(profile.offsets, (-1.0, 0.0, 1.5))
        mapped = BracketProfile.from_mapping({"offsets": [-1, 0, 1.5]})
        self.assertEqual(mapped.offsets, (-1.0, 0.0, 1.5))

    def test_explicit_offsets_are_validated(self):
        for bad in ((), (-1.0, -2.0), (0.0, float("nan")), tuple(range(6))):
            with self.assertRaises(ValueError):
                BracketProfile(explicit_offsets=bad)

    def test_average_frames_are_validated(self):
        for count in (0, 5):
            with self.assertRaises(ValueError):
                BracketProfile(average_ev_frames=count)


class PlanBracketTests(unittest.TestCase):
    def test_three_frame_two_ev_plan(self):
        steps = plan_bracket(128, 0, BracketProfile(3, 2.0))
        self.assertEqual(
            [(step.ev, step.aec, step.gain) for step in steps],
            [(-2.0, 32, 0), (0.0, 128, 0), (2.0, 512, 0)],
        )
        for step in steps:
            self.assertAlmostEqual(step.achieved_ev, step.ev)
        self.assertTrue(all(isinstance(step, BracketStep) for step in steps))

    def test_five_frame_plans(self):
        wide = plan_bracket(128, 0, BracketProfile(5, 2.0))
        # +4 EV would need AEC 2048, above the measured frame-period cap: the
        # last step is clamped and the remainder comes from analog gain.
        self.assertEqual([step.aec for step in wide], [8, 32, 128, 512, 1920])
        self.assertEqual(wide[-1].aec, AEC_FRAME_PERIOD_LIMIT)
        self.assertGreater(wide[-1].gain, 0)
        self.assertGreaterEqual(wide[-1].achieved_ev, 4.0)
        smooth = plan_bracket(128, 0, BracketProfile(5, 1.0))
        self.assertEqual([step.aec for step in smooth], [32, 64, 128, 256, 512])

    def test_rounding_of_the_requested_exposure(self):
        steps = plan_bracket(10, 0, BracketProfile(3, 0.5))
        # round(10 * 2**-0.5) = 7, round(10 * 2**0.5) = 14
        self.assertEqual([step.aec for step in steps], [7, 10, 14])
        self.assertAlmostEqual(steps[0].achieved_ev, -0.5, places=1)
        self.assertAlmostEqual(steps[2].achieved_ev, 0.5, places=1)

    def test_explicit_offsets_drive_the_plan(self):
        steps = plan_bracket(
            128, 0, BracketProfile(explicit_offsets=(-1.0, 0.0, 1.5))
        )
        self.assertEqual([step.ev for step in steps], [-1.0, 0.0, 1.5])
        self.assertEqual([step.aec for step in steps], [64, 128, 362])

    def test_low_clamp(self):
        steps = plan_bracket(1, 0, BracketProfile(3, 2.0))
        # -2 EV rounds to zero and is clamped; the 0 EV step is an exact
        # duplicate and is removed with a warning.
        self.assertEqual([(step.ev, step.aec) for step in steps], [(0.0, 1), (2.0, 4)])

    def test_high_clamp_uses_gain_fallback(self):
        steps = plan_bracket(128, 0, BracketProfile(3, 3.0), aec_limit=133)
        top = steps[-1]
        self.assertEqual(top.ev, 3.0)
        self.assertEqual(top.aec, 133)  # limited by the frame period
        self.assertEqual(top.gain, 63)  # 7.75x, the smallest code that fits
        self.assertAlmostEqual(agc_gain(top.gain), 7.75)
        self.assertGreaterEqual(top.achieved_ev, 3.0)
        self.assertLess(top.achieved_ev, 3.1)

    def test_gain_search_scans_the_non_monotonic_curve(self):
        # A slightly smaller cap needs 7.758x.  Code 96 is numerically next to
        # 95 but its multiplier is only 4x, so the scan must continue to 112.
        steps = plan_bracket(128, 0, BracketProfile(3, 3.0), aec_limit=132)
        top = steps[-1]
        self.assertEqual(top.gain, 112)
        self.assertEqual(agc_gain(top.gain), 8.0)
        self.assertGreaterEqual(top.achieved_ev, 3.0)

    def test_every_step_carries_the_base_gain(self):
        steps = plan_bracket(128, 0x20, BracketProfile(3, 2.0))
        self.assertEqual([step.gain for step in steps], [0x20, 0x20, 0x20])
        zero_ev = next(step for step in steps if step.ev == 0.0)
        self.assertEqual(zero_ev.achieved_ev, 0.0)
        self.assertEqual(zero_ev.aec, 128)

    def test_duplicate_exposures_are_removed_with_a_warning(self):
        with self.assertLogs("filmscan.bracketing", level="WARNING") as logs:
            steps = plan_bracket(1, 0, BracketProfile(5, 2.0))
        self.assertEqual([(step.ev, step.aec) for step in steps],
                         [(0.0, 1), (2.0, 4), (4.0, 16)])
        self.assertIn("duplicate", "\n".join(logs.output))

    def test_aec_limit_is_clamped_to_the_register_range(self):
        steps = plan_bracket(128, 0, BracketProfile(3, 2.0), aec_limit=10 ** 9)
        self.assertEqual(steps[-1].aec, min(512, AEC_MAX))

    def test_default_limit_is_the_measured_frame_period_cap(self):
        # Phase 0 measured the cap at ~1984; the default is the conservative
        # 1920.  A +2 EV request that fits stays on the shutter...
        steps = plan_bracket(480, 0, BracketProfile(3, 2.0))
        self.assertEqual([step.aec for step in steps], [120, 480, 1920])
        self.assertTrue(all(step.gain == 0 for step in steps))
        # ...and anything above it is covered by gain instead of silently
        # saturating at the cap.
        top = plan_bracket(600, 0, BracketProfile(3, 2.0))[-1]
        self.assertEqual(top.aec, AEC_FRAME_PERIOD_LIMIT)
        self.assertGreater(top.gain, 0)

    def test_rejects_non_profiles(self):
        with self.assertRaises(TypeError):
            plan_bracket(128, 0, None)


class MergeExposuresTests(unittest.TestCase):
    def setUp(self):
        self.scene = scene()
        self.frames = [expose(self.scene, factor) for factor in (0.25, 1.0, 4.0)]

    def test_output_is_uint8_rgb(self):
        fused = merge_exposures(self.frames)
        self.assertEqual(fused.shape, self.frames[0].shape)
        self.assertEqual(fused.dtype, np.uint8)

    def test_single_frame_is_a_passthrough(self):
        frame = self.frames[0]
        self.assertIs(merge_exposures([frame]), frame)

    def test_fusion_recovers_highlights_and_shadows(self):
        fused = merge_exposures(self.frames)
        brightest = self.frames[-1]
        darkest = self.frames[0]
        # The bright source clips a large part of the gradient; fusion does not.
        self.assertLess(
            int((fused == 255).sum()), int((brightest == 255).sum())
        )
        # In the dark quarter the darkest source is nearly black while the
        # fusion is closer to the ideal exposure.
        dark_slice = slice(0, fused.shape[1] // 4)
        ideal = float((self.scene[:, dark_slice].mean()) * 255.0)
        fused_error = abs(float(fused[:, dark_slice].mean()) - ideal)
        darkest_error = abs(float(darkest[:, dark_slice].mean()) - ideal)
        self.assertLess(fused_error, darkest_error)

    def test_align_keeps_the_frame_size(self):
        self.assertEqual(merge_exposures(self.frames, align=False).shape,
                         self.frames[0].shape)
        self.assertEqual(merge_exposures(self.frames, align=True).shape,
                         self.frames[0].shape)

    def test_align_frames_returns_the_same_count_and_shape(self):
        shifted = [np.roll(frame, 2, axis=1) for frame in self.frames]
        aligned = align_frames(shifted)
        self.assertEqual(len(aligned), len(shifted))
        for source, result in zip(shifted, aligned):
            self.assertEqual(result.shape, source.shape)
            self.assertEqual(result.dtype, source.dtype)

    def test_align_frames_recovers_a_known_shift(self):
        reference = textured_scene()
        shifted = shift_frame(reference, 5, -4)
        aligned = align_frames([shifted, reference])
        before = mean_abs_diff(shifted, reference)
        after = mean_abs_diff(aligned[0], reference)
        self.assertGreater(before, 10.0)  # the shift is real
        self.assertLess(after, before * 0.25)  # and alignment removes it
        self.assertEqual(aligned[0].shape, reference.shape)
        self.assertEqual(aligned[0].dtype, np.uint8)
        np.testing.assert_array_equal(aligned[1], reference)

    def test_align_frames_aligns_every_non_reference_frame(self):
        reference = textured_scene()
        frames = [
            shift_frame(reference, -6, 3),
            reference,
            shift_frame(reference, 4, 5),
        ]
        aligned = align_frames(frames)
        for index in (0, 2):
            before = mean_abs_diff(frames[index], reference)
            after = mean_abs_diff(aligned[index], reference)
            self.assertLess(after, before * 0.25, "frame %d" % index)

    def test_align_frames_tolerates_exposure_differences(self):
        reference = textured_scene()
        darker = np.clip(
            reference.astype(np.float32) * 0.5, 0, 255
        ).astype(np.uint8)
        shifted = shift_frame(darker, 5, -4)
        aligned = align_frames([shifted, reference])
        before = mean_abs_diff(shifted, darker)
        after = mean_abs_diff(aligned[0], darker)
        self.assertLess(after, before * 0.25)

    def test_align_frames_keeps_the_frame_when_ecc_fails(self):
        reference = textured_scene()
        shifted = shift_frame(reference, 5, -4)
        with mock.patch(
            "cv2.findTransformECC", side_effect=cv2.error("no convergence")
        ):
            with self.assertLogs("filmscan.bracketing", level="WARNING"):
                aligned = align_frames([shifted, reference])
        np.testing.assert_array_equal(aligned[0], shifted)
        np.testing.assert_array_equal(aligned[1], reference)

    def test_unknown_method_is_rejected(self):
        with self.assertRaises(ValueError):
            merge_exposures(self.frames, method="debevec")

    def test_input_validation(self):
        with self.assertRaises(ValueError):
            merge_exposures([])
        with self.assertRaises(ValueError):
            merge_exposures([self.frames[0]] * (MAX_BRACKET_FRAMES + 1))
        with self.assertRaises(ValueError):
            merge_exposures([self.frames[0], self.frames[1][:-1]])
        with self.assertRaises(ValueError):
            merge_exposures([self.frames[0].astype(np.float32)])
        with self.assertRaises(ValueError):
            merge_exposures([self.frames[0][:, :, 0]])


if __name__ == "__main__":
    unittest.main()
