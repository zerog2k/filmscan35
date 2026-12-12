"""Tests for the small, widget-free UI helper functions.

They live in their own module (not in a UI test file) so they survive UI
refactors.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from filmscan.ui.helpers import (
    CLIP_LEVEL,
    apply_zebra,
    clipped_percent,
    parse_hex_byte,
    plan_example_names,
)


class ClippingTests(unittest.TestCase):
    def test_clipped_percent(self):
        image = np.zeros((4, 4, 3), dtype=np.uint8)
        image[0, 0] = 255
        image[1, :2] = CLIP_LEVEL
        self.assertAlmostEqual(clipped_percent(image), 100.0 * 3 / 16)
        self.assertEqual(clipped_percent(np.zeros((4, 4, 3), dtype=np.uint8)), 0.0)

    def test_zebra_leaves_unclipped_frames_alone(self):
        image = np.full((4, 4, 3), 20, dtype=np.uint8)
        self.assertIs(apply_zebra(image), image)

    def test_zebra_paints_only_stripes_over_clipped_pixels(self):
        image = np.full((6, 6, 3), 255, dtype=np.uint8)
        out = apply_zebra(image)
        self.assertIsNot(out, image)
        red = (out == (255, 0, 0)).all(axis=2)
        self.assertTrue(red.any())
        self.assertFalse(red.all())  # stripes, not a solid block
        self.assertTrue((out[~red] == 255).all())  # untouched pixels keep value


class SavePlanTests(unittest.TestCase):
    def test_examples_use_plan_save_and_skip_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "scan_001.png").write_bytes(b"x")
            paths = plan_example_names(folder, "scan_NNN", "png", 4)
            self.assertEqual(
                [path.name for path in paths],
                ["scan_002.png", "scan_003.png", "scan_004.png"],
            )

    def test_examples_are_limited_to_three_and_empty_without_captures(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            paths = plan_example_names(folder, "frame_NNNN", "jpg", 10)
            self.assertEqual(
                [path.name for path in paths],
                ["frame_0001.jpg", "frame_0002.jpg", "frame_0003.jpg"],
            )
            self.assertEqual(plan_example_names(folder, "scan_NNN", "png", 0), [])

    def test_invalid_pattern_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                plan_example_names(Path(tmp), "{n:not-a-spec}", "png", 1)


class HexParseTests(unittest.TestCase):
    def test_accepts_common_hex_forms(self):
        self.assertEqual(parse_hex_byte("F6"), 0xF6)
        self.assertEqual(parse_hex_byte("0xf6"), 0xF6)
        self.assertEqual(parse_hex_byte(" 10 "), 0x10)

    def test_rejects_invalid_or_out_of_range_values(self):
        for text in ("", "0x", "xyz", "100"):
            with self.assertRaises(ValueError):
                parse_hex_byte(text)


if __name__ == "__main__":
    unittest.main()
