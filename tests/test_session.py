"""Tests for the persisted capture queue."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from filmscan.metadata import read_metadata
from filmscan.session import THUMB_WIDTH, CaptureQueue


def frame(value: int, shape=(12, 16, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


class CaptureQueueTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name) / "captures"
        self.queue = CaptureQueue(self.folder)

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_and_get(self):
        self.queue.add(frame(10), mode="negative", label="Negative 1")
        self.assertEqual(len(self.queue), 1)
        capture = self.queue[0]
        self.assertEqual(capture.mode, "negative")
        np.testing.assert_array_equal(capture.image, frame(10))
        self.assertTrue((self.folder / "images" / "capture_0001.png").is_file())

    def test_thumbnail_is_stored_next_to_the_capture(self):
        self.queue.add(frame(10, shape=(100, 400, 3)))
        capture = self.queue[0]
        self.assertTrue(capture.thumb_path.is_file())
        self.assertEqual(capture.thumbnail.shape[1], THUMB_WIDTH)
        entry = json.loads((self.folder / "index.json").read_text())["captures"][0]
        self.assertEqual(entry["thumb"], "images/capture_0001_thumb.jpg")

    def test_transform_rewrites_the_image_and_thumbnail(self):
        self.queue.add(frame(10))
        self.queue.transform(0, lambda image: image[:, ::-1])
        capture = self.queue[0]
        np.testing.assert_array_equal(capture.image, frame(10)[:, ::-1])
        self.assertTrue(capture.thumb_path.is_file())
        reopened = CaptureQueue(self.folder)
        self.assertEqual(len(reopened), 1)
        np.testing.assert_array_equal(reopened[0].image, frame(10)[:, ::-1])

    def test_transform_rejects_a_bad_result_without_writing(self):
        self.queue.add(frame(10))
        before = self.queue[0].path.read_bytes()
        with self.assertRaises(ValueError):
            self.queue.transform(0, lambda image: image.astype(np.float32))
        self.assertEqual(self.queue[0].path.read_bytes(), before)

    def test_reopened_queue_loads_images_lazily(self):
        self.queue.add(frame(10))
        reopened = CaptureQueue(self.folder)
        self.assertIsNone(reopened[0]._image)
        np.testing.assert_array_equal(reopened[0].image, frame(10))
        self.assertIsNotNone(reopened[0]._image)

    def test_full_images_are_evicted_lru(self):
        queue = CaptureQueue(self.folder, max_cached_images=2)
        for value in (1, 2, 3):
            queue.add(frame(value))
        self.assertIsNone(queue._captures[0]._image)
        self.assertIsNotNone(queue._captures[2]._image)
        np.testing.assert_array_equal(queue[0].image, frame(1))
        # Loading capture 1 evicted capture 2, the least recently used.
        self.assertIsNone(queue._captures[1]._image)
        self.assertIsNotNone(queue._captures[0]._image)

    def test_thumbnail_falls_back_to_the_full_image(self):
        self.queue.add(frame(10, shape=(100, 400, 3)))
        self.queue[0].thumb_path.unlink()
        fresh = CaptureQueue(self.folder)[0]
        self.assertEqual(fresh.thumbnail.shape[1], THUMB_WIDTH)
        self.assertEqual(fresh.thumbnail.shape[:2], (40, 160))

    def test_thumbnail_never_upscales_a_tiny_frame(self):
        self.queue.add(frame(10, shape=(8, 12, 3)))
        self.assertEqual(self.queue[0].thumbnail.shape[:2], (8, 12))

    def test_rejects_non_rgb8(self):
        with self.assertRaises(ValueError):
            self.queue.add(np.zeros((4, 4), dtype=np.uint8))

    def test_persists_across_instances(self):
        self.queue.add(frame(11), mode="slide")
        self.queue.add(frame(12), mode="bw")
        reopened = CaptureQueue(self.folder)
        self.assertEqual(len(reopened), 2)
        np.testing.assert_array_equal(reopened[0].image, frame(11))
        np.testing.assert_array_equal(reopened[1].image, frame(12))
        self.assertEqual(reopened[1].mode, "bw")

    def test_bracket_metadata_round_trips(self):
        bracket = {
            "bracket": {
                "method": "mertens",
                "frames": 3,
                "ev_offsets": [-2.0, 0.0, 2.0],
                "base_aec": 128,
                "base_gain": 0,
                "steps": [
                    {"ev": -2.0, "aec": 32, "gain": 0, "achieved_ev": -2.0},
                    {"ev": 0.0, "aec": 128, "gain": 0, "achieved_ev": 0.0},
                    {"ev": 2.0, "aec": 512, "gain": 0, "achieved_ev": 2.0},
                ],
                "aligned": False,
                "settle_frames": 3,
                "duration_s": 3.4,
                "gain_fallback": False,
            }
        }
        self.queue.add(frame(20), mode="slide", metadata=bracket)
        reopened = CaptureQueue(self.folder)
        self.assertEqual(reopened[0].metadata, bracket)

    def test_numbering_continues_after_reload(self):
        self.queue.add(frame(1))
        self.queue.remove(0)
        reopened = CaptureQueue(self.folder)
        reopened.add(frame(2))
        self.assertTrue((self.folder / "images" / "capture_0002.png").is_file())

    def test_remove_and_move(self):
        for value in (1, 2, 3):
            self.queue.add(frame(value))
        self.queue.move(2, 0)
        self.assertEqual([int(c.image[0, 0, 0]) for c in self.queue], [3, 1, 2])
        self.queue.remove(1)
        self.assertEqual([int(c.image[0, 0, 0]) for c in self.queue], [3, 2])
        self.assertFalse((self.folder / "images" / "capture_0001.png").exists())

    def test_detach_moves_files_to_trash_and_drops_the_cache(self):
        self.queue.add(frame(10), mode="negative", label="Negative 1")
        capture = self.queue[0]
        self.assertIsNotNone(capture._image)
        self.assertIn(capture, self.queue._recent)
        original_path = capture.path
        original_thumb = capture.thumb_path

        removed = self.queue.detach(0)

        self.assertEqual(len(self.queue), 0)
        self.assertIsNone(capture._image)
        self.assertNotIn(capture, self.queue._recent)
        self.assertEqual(removed.capture, capture)
        self.assertEqual(removed.index, 0)
        self.assertFalse(original_path.exists())
        self.assertFalse(original_thumb.exists())
        self.assertTrue((removed.trash_dir / original_path.name).is_file())
        self.assertTrue((removed.trash_dir / original_thumb.name).is_file())
        index = json.loads((self.folder / "index.json").read_text())
        self.assertEqual(index["captures"], [])

    def test_restore_reloads_lazily_and_keeps_metadata(self):
        metadata = {"bracket": {"frames": 3, "method": "mertens"}}
        self.queue.add(frame(11), mode="slide", label="Slide 1", metadata=metadata)
        self.queue.add(frame(12), mode="bw")
        removed = self.queue.detach(0)

        restored = self.queue.restore(removed)

        self.assertEqual(len(self.queue), 2)
        self.assertIs(self.queue[0], restored)
        self.assertIsNone(restored._image)  # reloaded only when the frame is used
        self.assertEqual(restored.mode, "slide")
        self.assertEqual(restored.label, "Slide 1")
        self.assertEqual(restored.metadata, metadata)
        np.testing.assert_array_equal(restored.image, frame(11))
        self.assertFalse(removed.trash_dir.exists())

        reopened = CaptureQueue(self.folder)
        self.assertEqual(reopened[0].mode, "slide")
        self.assertEqual(reopened[0].metadata, metadata)
        np.testing.assert_array_equal(reopened[0].image, frame(11))

    def test_restore_clamps_the_index_at_both_ends(self):
        for value in (1, 2, 3):
            self.queue.add(frame(value))
        removed_high = self.queue.detach(2)
        self.queue.detach(1)
        self.queue.detach(0)
        self.queue.restore(removed_high)
        self.assertEqual(len(self.queue), 1)  # index 2 clamped to the empty end
        self.assertEqual(int(self.queue[0].image[0, 0, 0]), 3)

        removed_low = self.queue.detach(-1)
        self.queue.add(frame(9))
        self.queue.restore(removed_low)
        self.assertEqual(
            [int(c.image[0, 0, 0]) for c in self.queue], [3, 9]
        )  # index -1 clamped to 0

    def test_failed_detach_move_reinserts_the_capture(self):
        self.queue.add(frame(10))
        capture = self.queue[0]
        original_path = capture.path
        original_thumb = capture.thumb_path
        real_move = shutil.move
        calls = []

        def failing_move(source, destination):
            calls.append(source)
            if len(calls) == 2:
                raise OSError("disk full")
            return real_move(source, destination)

        with mock.patch("filmscan.session.shutil.move", side_effect=failing_move):
            with self.assertRaises(OSError):
                self.queue.detach(0)

        self.assertEqual(len(self.queue), 1)
        self.assertIs(self.queue[0], capture)
        self.assertTrue(original_path.is_file())
        self.assertTrue(original_thumb.is_file())
        self.assertEqual(len(CaptureQueue(self.folder)), 1)

    def test_detach_and_restore_without_a_thumbnail(self):
        self.queue.add(frame(10))
        self.queue[0].thumb_path = None
        (self.folder / "images" / "capture_0001_thumb.jpg").unlink()
        self.queue.save()
        reopened = CaptureQueue(self.folder)
        self.assertIsNone(reopened[0].thumb_path)

        removed = reopened.detach(0)
        self.assertTrue(
            (removed.trash_dir / "capture_0001.png").is_file()
        )
        reopened.restore(removed)
        self.assertEqual(len(reopened), 1)
        np.testing.assert_array_equal(reopened[0].image, frame(10))

    def test_detached_id_is_not_reissued_after_reload(self):
        self.queue.add(frame(1))
        self.queue.detach(0)
        reopened = CaptureQueue(self.folder)
        reopened.add(frame(2))
        self.assertFalse((self.folder / "images" / "capture_0001.png").exists())
        self.assertTrue((self.folder / "images" / "capture_0002.png").is_file())

    def test_clear_removes_the_trash_but_remove_is_destructive(self):
        self.queue.add(frame(1))
        self.queue.detach(0)
        self.assertTrue(self.queue.trash_dir.is_dir())
        self.queue.clear()
        self.assertFalse(self.queue.trash_dir.exists())

        self.queue.add(frame(2))
        capture = self.queue.remove(0)
        self.assertFalse(capture.path.exists())
        self.assertFalse(self.queue.trash_dir.exists())

    def test_load_sweeps_stale_trash(self):
        self.queue.add(frame(1))
        self.queue.detach(0)
        stale = next(self.queue.trash_dir.iterdir())
        old = 0  # 1970: definitely older than 24 hours
        os.utime(stale, (old, old))
        CaptureQueue(self.folder)
        self.assertFalse(stale.exists())

    def test_load_keeps_recent_trash(self):
        self.queue.add(frame(1))
        self.queue.detach(0)
        fresh = next(self.queue.trash_dir.iterdir())
        CaptureQueue(self.folder)
        self.assertTrue(fresh.exists())

    def test_clear_removes_files(self):
        self.queue.add(frame(1))
        self.queue.clear()
        self.assertEqual(len(self.queue), 0)
        self.assertFalse(self.folder.joinpath("index.json").exists())
        self.assertFalse(self.folder.joinpath("images").exists())

    def test_corrupt_index_starts_empty(self):
        self.folder.mkdir(parents=True)
        (self.folder / "index.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(len(CaptureQueue(self.folder)), 0)

    def test_malformed_index_values_start_empty(self):
        self.folder.mkdir(parents=True)
        for index in (
            {"version": 1, "next_id": None, "captures": []},
            {"version": 1, "next_id": 1, "captures": "nope"},
            {"version": 1, "next_id": 1, "captures": [42]},
            [],
        ):
            (self.folder / "index.json").write_text(json.dumps(index), encoding="utf-8")
            self.assertEqual(len(CaptureQueue(self.folder)), 0, index)

    def test_next_id_never_overwrites_an_orphaned_capture(self):
        self.queue.add(frame(1))
        original = (self.folder / "images" / "capture_0001.png").read_bytes()
        (self.folder / "index.json").unlink()  # e.g. corrupted or lost index
        reopened = CaptureQueue(self.folder)
        reopened.add(frame(2))
        self.assertEqual(
            (self.folder / "images" / "capture_0001.png").read_bytes(), original
        )
        self.assertTrue((self.folder / "images" / "capture_0002.png").is_file())

    def test_index_entry_outside_the_queue_is_dropped(self):
        self.queue.add(frame(1))
        outside = Path(self._tmp.name) / "outside.png"
        outside.write_bytes((self.folder / "images" / "capture_0001.png").read_bytes())
        index_path = self.folder / "index.json"
        index = json.loads(index_path.read_text())
        index["captures"][0]["file"] = "../outside.png"
        index_path.write_text(json.dumps(index), encoding="utf-8")
        self.assertEqual(len(CaptureQueue(self.folder)), 0)

    def test_failed_clear_keeps_the_queue(self):
        self.queue.add(frame(1))
        with mock.patch("filmscan.session.shutil.rmtree", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                self.queue.clear()
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(len(CaptureQueue(self.folder)), 1)

    def test_missing_image_is_dropped(self):
        self.queue.add(frame(1))
        (self.folder / "images" / "capture_0001.png").unlink()
        self.assertEqual(len(CaptureQueue(self.folder)), 0)

    def test_save_images_png_and_jpeg(self):
        self.queue.add(frame(30), metadata={"sensor": {"aec": 960}})
        self.queue.add(frame(31))
        with tempfile.TemporaryDirectory() as out:
            out = Path(out)
            written = self.queue.save_images(
                out, [out / "a.png", out / "b.jpg"], quality=60
            )
            self.assertEqual([p.name for p in written], ["a.png", "b.jpg"])
            self.assertTrue((out / "a.png").stat().st_size > 0)
            self.assertTrue((out / "b.jpg").stat().st_size > 0)
            embedded = read_metadata((out / "a.png").read_bytes())
            self.assertEqual(embedded["sensor"], {"aec": 960})
            self.assertEqual(embedded["schema"], 1)
            # A capture without metadata gets no embedded blob.
            self.assertEqual(read_metadata((out / "b.jpg").read_bytes()), {})

    def test_stored_png_carries_the_capture_metadata(self):
        self.queue.add(frame(30), metadata={"bracket": {"frames": 3}})
        embedded = read_metadata(self.queue[0].path.read_bytes())
        self.assertEqual(embedded["bracket"], {"frames": 3})
        self.assertEqual(embedded["schema"], 1)

    def test_save_images_requires_one_name_per_capture(self):
        self.queue.add(frame(30))
        with tempfile.TemporaryDirectory() as out:
            with self.assertRaises(ValueError):
                self.queue.save_images(out, [Path(out) / "a.png", Path(out) / "b.png"])

    def test_save_images_rejects_unknown_extension(self):
        self.queue.add(frame(30))
        with tempfile.TemporaryDirectory() as out:
            with self.assertRaises(ValueError):
                self.queue.save_images(out, [Path(out) / "a.gif"])


if __name__ == "__main__":
    unittest.main()
