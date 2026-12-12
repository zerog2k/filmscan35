"""Tests for embedding capture metadata in PNG and JPEG files."""
import unittest

import numpy as np

from filmscan.metadata import (
    METADATA_KEY,
    encode_jpeg,
    encode_png,
    metadata_json,
    read_metadata,
)


def frame(value: int = 40, shape=(24, 32, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


class MetadataTests(unittest.TestCase):
    METADATA = {
        "sensor": {"aec": 960, "gain": 0, "auto_exposure": False},
        "bracket": {"ev_offsets": [-1.0, 0.0, 1.0]},
        "note": "caf\u00e9",
    }

    def test_png_round_trip(self):
        data = encode_png(frame(), self.METADATA)
        self.assertEqual(read_metadata(data), self.METADATA | {"schema": 1})

    def test_jpeg_round_trip(self):
        data = encode_jpeg(frame(), 90, self.METADATA)
        self.assertEqual(read_metadata(data), self.METADATA | {"schema": 1})

    def test_without_metadata_reads_empty(self):
        self.assertEqual(read_metadata(encode_png(frame())), {})
        self.assertEqual(read_metadata(encode_jpeg(frame())), {})

    def test_png_uses_a_single_text_key(self):
        data = encode_png(frame(), self.METADATA)
        marker = METADATA_KEY.encode("ascii")
        self.assertIn(marker + b"\x00", data)

    def test_json_is_ascii(self):
        text = metadata_json({"note": "caf\u00e9"})
        self.assertNotIn("\u00e9", text)
        self.assertIn("caf\\u00e9", text)

    def test_rejects_non_rgb_uint8(self):
        with self.assertRaises(ValueError):
            encode_png(frame().astype(np.float32))
        with self.assertRaises(ValueError):
            encode_jpeg(frame()[:, :, 0])


if __name__ == "__main__":
    unittest.main()
