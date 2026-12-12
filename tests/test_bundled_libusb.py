"""The frozen-application libusb lookup (no display or hardware needed)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from filmscan.backends.libusb_backend import (
    _bundled_libusb_path,
    _candidate_libusb_names,
)


class BundledLibusbTests(unittest.TestCase):
    def test_nothing_is_bundled_in_a_normal_install(self):
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertIsNone(_bundled_libusb_path())

    def test_finds_the_library_in_the_frozen_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / _candidate_libusb_names()[0]
            library.write_bytes(b"fake library")
            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "_MEIPASS", tmp, create=True):
                self.assertEqual(_bundled_libusb_path(), str(library))

    def test_missing_library_in_the_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(sys, "_MEIPASS", tmp, create=True):
                self.assertIsNone(_bundled_libusb_path())


if __name__ == "__main__":
    unittest.main()
