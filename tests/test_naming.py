"""Tests for output filename patterns."""
import tempfile
import unittest
from pathlib import Path

from filmscan.naming import (
    DEFAULT_PATTERN,
    expand_pattern,
    next_free_index,
    normalize_extension,
    plan_save,
)


class NamingTests(unittest.TestCase):
    def test_default_pattern_pads_to_three_digits(self):
        self.assertEqual(expand_pattern(DEFAULT_PATTERN, 1), "scan_001")
        self.assertEqual(expand_pattern(DEFAULT_PATTERN, 42), "scan_042")

    def test_long_run_of_n_keeps_its_width(self):
        self.assertEqual(expand_pattern("frame_NNNN", 7), "frame_0007")

    def test_counter_is_the_longest_n_run_not_the_first(self):
        # A capital N in the prefix must not be taken for the counter.
        self.assertEqual(expand_pattern("NIKON_NNN", 3), "NIKON_003")
        self.assertEqual(expand_pattern("NEGATIVE_NNN", 2), "NEGATIVE_002")
        self.assertEqual(expand_pattern("NNN_NIKON", 5), "005_NIKON")

    def test_format_token_style(self):
        self.assertEqual(expand_pattern("file_{n:04d}", 12), "file_0012")
        self.assertEqual(expand_pattern("{n}-raw", 3), "3-raw")

    def test_pattern_without_token_gets_a_counter(self):
        self.assertEqual(expand_pattern("holiday", 5), "holiday_005")

    def test_empty_pattern_falls_back_to_default(self):
        self.assertEqual(expand_pattern("", 2), "scan_002")

    def test_invalid_format_token_raises(self):
        with self.assertRaises(ValueError):
            expand_pattern("{n:not-a-spec}", 1)

    def test_normalize_extension(self):
        self.assertEqual(normalize_extension("JPG"), ".jpg")
        self.assertEqual(normalize_extension(".png"), ".png")
        with self.assertRaises(ValueError):
            normalize_extension("  ")

    def test_next_free_index_skips_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "scan_001.jpg").write_bytes(b"x")
            (folder / "scan_002.jpg").write_bytes(b"x")
            self.assertEqual(next_free_index(folder, "scan_NNN", "jpg"), 3)
            self.assertEqual(next_free_index(folder, "scan_NNN", "png"), 1)

    def test_plan_save_is_contiguous_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "scan_003.png").write_bytes(b"x")
            paths = plan_save(folder, "scan_NNN", "png", 4)
            self.assertEqual(
                [p.name for p in paths],
                ["scan_001.png", "scan_002.png", "scan_004.png", "scan_005.png"],
            )


if __name__ == "__main__":
    unittest.main()
