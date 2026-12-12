"""Offline tests for timestamp-delimited OV550 frame assembly."""
import unittest

from filmscan.backends.libusb_backend import FrameAssembler


def segment(payload: bytes, timestamp: int) -> bytes:
    """One OV550 segment: 12-byte header (0x0C, timestamp at offset 2) + payload."""
    return b"\x0c\x8c" + timestamp.to_bytes(4, "little") + b"\x00" * 6 + payload


class FrameAssemblerTests(unittest.TestCase):
    def setUp(self):
        self.assembler = FrameAssembler(frame_bytes=8)

    def test_segments_of_one_frame_share_the_timestamp(self):
        self.assertEqual(self.assembler.feed(segment(b"ABCD", 100)), [])
        self.assertEqual(self.assembler.feed(segment(b"EFGH", 100)), [b"ABCDEFGH"])
        self.assertEqual(self.assembler.frames_assembled, 1)

    def test_a_new_timestamp_starts_a_new_frame(self):
        self.assertEqual(
            self.assembler.feed(segment(b"ABCDEFGH", 100)), [b"ABCDEFGH"]
        )
        self.assertEqual(
            self.assembler.feed(segment(b"IJKLMNOP", 200)), [b"IJKLMNOP"]
        )

    def test_torn_frame_is_dropped_at_the_next_timestamp(self):
        self.assembler.feed(segment(b"ABCD", 100))
        # The new timestamp discards the incomplete previous frame.
        self.assertEqual(self.assembler.feed(segment(b"EFGH", 200)), [])
        self.assertEqual(self.assembler.frames_dropped, 1)
        self.assertEqual(self.assembler.feed(segment(b"IJKL", 200)), [b"EFGHIJKL"])

    def test_extra_bytes_do_not_corrupt_the_next_frame(self):
        # 10 payload bytes for an 8-byte frame: one frame plus 2 stray bytes.
        self.assertEqual(
            self.assembler.feed(segment(b"ABCDEFGHIJ", 100)), [b"ABCDEFGH"]
        )
        self.assembler.feed(segment(b"KLMN", 200))
        self.assertEqual(self.assembler.frames_dropped, 1)
        self.assertEqual(self.assembler.feed(segment(b"OPQR", 200)), [b"KLMNOPQR"])

    def test_segment_without_a_header_raises(self):
        # Every real packet carries a header; a stray 0x0C in image data must
        # not be mistaken for one.
        with self.assertRaises(ValueError):
            self.assembler.feed(b"image data without a header")

    def test_truncated_header_raises(self):
        with self.assertRaises(ValueError):
            self.assembler.feed(b"\x0c\x00")

    def test_timestamp_wrap_still_delimits_frames(self):
        self.assembler.feed(segment(b"ABCD", 0xFFFFFFF0))
        # Wrap to a small value still counts as a new frame: drop the torn one.
        self.assertEqual(self.assembler.feed(segment(b"EFGH", 0x00000010)), [])
        self.assertEqual(self.assembler.frames_dropped, 1)
        self.assertEqual(
            self.assembler.feed(segment(b"IJKL", 0x00000010)), [b"EFGHIJKL"]
        )

    def test_metadata_segment_dropped_by_caller_does_not_shift_frames(self):
        # The backend filters metadata before feeding the assembler; if a
        # stray 60 bytes did arrive with the frame's timestamp, they are cut
        # off at the frame boundary instead of shifting the next frame.
        self.assembler.feed(segment(b"ABCDEFGH" + b"x" * 6, 100))
        frames = self.assembler.feed(segment(b"IJKLMNOP", 200))
        self.assertEqual(frames, [b"IJKLMNOP"])

    def test_reset_starts_over(self):
        self.assembler.feed(segment(b"ABCD", 100))
        self.assembler.reset()
        self.assertEqual(self.assembler.pending_bytes, 0)
        self.assertEqual(self.assembler.feed(segment(b"EFGH", 100)), [])
        self.assertEqual(self.assembler.feed(segment(b"IJKL", 100)), [b"EFGHIJKL"])


if __name__ == "__main__":
    unittest.main()
