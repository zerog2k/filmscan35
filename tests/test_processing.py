"""Offline tests for the color / shading processing pipeline."""
import unittest

import cv2
import numpy as np

from filmscan.processing import (
    apply_color_matrix,
    apply_film_output,
    apply_orientation,
    auto_level,
    despeckle_chroma,
    flat_field_problem,
    lens_shading_correction,
    meter_exposure,
    process_frame,
)
from filmscan.registers import FilmMode


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(7)
        self.frame = rng.integers(20, 200, (48, 64, 3), dtype=np.uint8)

    def test_color_matrix_identity(self):
        out = apply_color_matrix(self.frame, [[1, 0, 0], [0, 1, 0], [0, 0, 1]], scale=1.0)
        np.testing.assert_array_equal(out, self.frame)

    def test_color_matrix_returns_uint8(self):
        out = apply_color_matrix(self.frame, [[395, -90, -10], [-30, 395, -70], [-10, -90, 375]])
        self.assertEqual(out.dtype, np.uint8)
        self.assertEqual(out.shape, self.frame.shape)

    def test_auto_level_range(self):
        out = auto_level(self.frame)
        self.assertEqual(out.dtype, np.uint8)
        self.assertGreaterEqual(out.min(), 0)
        self.assertLessEqual(out.max(), 255)

    def test_auto_level_uniform_frame_unchanged(self):
        uniform = np.full((16, 16, 3), 42, dtype=np.uint8)
        np.testing.assert_array_equal(auto_level(uniform), uniform)

    def test_lens_shading_compensates_vignette(self):
        yy, xx = np.mgrid[0:48, 0:64]
        radius = np.sqrt(((yy - 24) / 24) ** 2 + ((xx - 32) / 32) ** 2)
        gain = np.clip(1.0 - 0.6 * radius ** 2, 0.1, 1.0)
        flat = (gain * 200).astype(np.uint8)[:, :, None].repeat(3, axis=2)
        vignetted = (self.frame.astype(np.float32) * gain[:, :, None]).astype(np.uint8)
        corrected = lens_shading_correction(vignetted, flat)
        centre = corrected[16:32, 20:44].astype(np.float32).std()
        corner = corrected[:8, :8].astype(np.float32).std()
        self.assertGreater(corner, 0)
        self.assertLess(abs(centre - corner), max(centre, corner))

    def test_lens_shading_shape_mismatch(self):
        with self.assertRaises(ValueError):
            lens_shading_correction(self.frame, np.zeros((10, 10, 3), np.uint8))

    def test_process_frame_modes(self):
        for mode in FilmMode:
            out = process_frame(self.frame, mode)
            self.assertEqual(out.shape, self.frame.shape)
            self.assertEqual(out.dtype, np.uint8)

    def test_film_output_negative_inverts(self):
        np.testing.assert_array_equal(
            apply_film_output(self.frame, FilmMode.NEGATIVE), 255 - self.frame
        )

    def test_film_output_slide_is_identity(self):
        np.testing.assert_array_equal(
            apply_film_output(self.frame, FilmMode.SLIDE), self.frame
        )

    def test_film_output_bw_is_monochrome_and_inverted(self):
        out = apply_film_output(self.frame, FilmMode.BW)
        self.assertEqual(out.dtype, np.uint8)
        self.assertTrue(np.array_equal(out[..., 0], out[..., 1]))
        self.assertTrue(np.array_equal(out[..., 1], out[..., 2]))
        neutral = np.full((8, 8, 3), 10, dtype=np.uint8)
        np.testing.assert_array_equal(
            apply_film_output(neutral, FilmMode.BW), np.full((8, 8, 3), 245, np.uint8)
        )

    def test_film_output_handles_float_frames(self):
        out = apply_film_output(self.frame.astype(np.float32), FilmMode.NEGATIVE)
        self.assertEqual(out.dtype, np.float32)

    def test_process_frame_bw_is_monochrome(self):
        out = process_frame(self.frame, FilmMode.BW)
        self.assertTrue(np.array_equal(out[..., 0], out[..., 1]))
        self.assertTrue(np.array_equal(out[..., 1], out[..., 2]))

    def test_process_frame_negative_is_inverted_slide_like(self):
        # Same neutral input: negative output must be the inverse of the
        # non-inverting slide stage (before auto level).
        neutral = np.full((8, 8, 3), 80, dtype=np.uint8)
        neg = process_frame(neutral, FilmMode.NEGATIVE, do_auto_level=False)
        slide = process_frame(neutral, FilmMode.SLIDE, do_auto_level=False)
        self.assertGreater(neg.mean(), 128)
        self.assertLess(slide.mean(), 128)


class DespeckleTests(unittest.TestCase):
    def test_removes_colored_sprites_but_keeps_luminance(self):
        rng = np.random.default_rng(5)
        base = rng.integers(60, 200, (32, 48, 1), dtype=np.uint8)
        image = np.repeat(base, 3, axis=2)
        noisy = image.copy()
        noisy[10, 10] = (0, 255, 0)   # a green sprite
        noisy[20, 30] = (255, 0, 0)   # a red one
        cleaned = despeckle_chroma(noisy)
        y_noisy = cv2.cvtColor(noisy, cv2.COLOR_RGB2GRAY)
        y_clean = cv2.cvtColor(cleaned, cv2.COLOR_RGB2GRAY)
        # Luminance is untouched, so the sprite's luma survives...
        np.testing.assert_array_equal(y_noisy, y_clean)
        # ...but its chroma is pulled back to the neighbours' neutral value.
        cr_noisy = cv2.cvtColor(noisy, cv2.COLOR_RGB2YCrCb)[..., 1]
        cr_clean = cv2.cvtColor(cleaned, cv2.COLOR_RGB2YCrCb)[..., 1]
        self.assertGreater(abs(int(cr_noisy[10, 10]) - 128), 40)
        self.assertLess(abs(int(cr_clean[10, 10]) - 128), 5)

    def test_rejects_non_rgb(self):
        with self.assertRaises(ValueError):
            despeckle_chroma(np.zeros((8, 8), dtype=np.uint8))


class MeterExposureTests(unittest.TestCase):
    def test_reports_histogram_statistics(self):
        ramp = np.linspace(0, 255, 64, dtype=np.float32).astype(np.uint8)
        frame = np.repeat(np.repeat(ramp[None, :, None], 32, axis=0), 3, axis=2)
        meter = meter_exposure(frame, subsample=1)
        self.assertAlmostEqual(meter["median"], 128.0, delta=4.0)
        self.assertGreater(meter["p95"], meter["median"])
        self.assertGreaterEqual(meter["p99_5"], meter["p95"])
        self.assertAlmostEqual(meter["mean"], 127.5, delta=2.0)
        # The top of the 0-255 ramp is at or above the clipping level.
        self.assertAlmostEqual(meter["clipped"], 100.0 * 2 / 64)

    def test_counts_clipped_pixels(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        frame[:2] = 255  # 2 of 8 rows = 25%
        self.assertAlmostEqual(meter_exposure(frame, subsample=1)["clipped"], 25.0)


class FlatFieldGuardTests(unittest.TestCase):
    def test_smooth_bright_flat_is_accepted(self):
        y, x = np.mgrid[0:48, 0:64]
        vignette = 220.0 - 20.0 * (((x - 32) / 32.0) ** 2 + ((y - 24) / 24.0) ** 2)
        flat = np.repeat(np.clip(vignette, 0, 255)[..., None], 3, axis=2)
        self.assertIsNone(flat_field_problem(flat.astype(np.uint8)))

    def test_textured_flat_is_rejected(self):
        pattern = np.tile(np.array([20, 220], dtype=np.uint8), (48, 32))
        content = np.repeat(pattern[:, :64, None], 3, axis=2)
        self.assertIn("empty film gate", flat_field_problem(content))

    def test_dark_flat_is_rejected(self):
        self.assertIn(
            "backlight", flat_field_problem(np.zeros((8, 12, 3), dtype=np.uint8))
        )


class OrientationTests(unittest.TestCase):
    def setUp(self):
        self.frame = np.arange(2 * 3 * 3, dtype=np.uint8).reshape(2, 3, 3)

    def test_rotation_is_clockwise(self):
        rotated = apply_orientation(self.frame, rotation=90)
        np.testing.assert_array_equal(rotated, np.rot90(self.frame, k=-1))
        self.assertEqual(rotated.shape, (3, 2, 3))

    def test_mirror_and_flip(self):
        np.testing.assert_array_equal(
            apply_orientation(self.frame, mirror=True), self.frame[:, ::-1]
        )
        np.testing.assert_array_equal(
            apply_orientation(self.frame, flip=True), self.frame[::-1]
        )

    def test_rotation_then_mirror_in_display_space(self):
        combined = apply_orientation(self.frame, mirror=True, rotation=90)
        np.testing.assert_array_equal(
            combined, np.rot90(self.frame, k=-1)[:, ::-1]
        )

    def test_contiguous_copy_only_when_transformed(self):
        self.assertIs(apply_orientation(self.frame), self.frame)
        self.assertTrue(
            apply_orientation(self.frame, mirror=True).flags["C_CONTIGUOUS"]
        )

    def test_rejects_non_right_angle_rotation(self):
        with self.assertRaises(ValueError):
            apply_orientation(self.frame, rotation=45)


if __name__ == "__main__":
    unittest.main()
