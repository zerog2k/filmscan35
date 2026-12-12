"""Offline tests for the command-line interface.

Everything hardware-facing is mocked: no test opens the USB device or starts a
GUI.  Captured frames are synthetic numpy arrays.
"""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import cv2
import numpy as np

import filmscan.cli as cli
from filmscan import __version__
from filmscan.naming import DEFAULT_PATTERN
from filmscan.registers import FilmMode
from filmscan.session import CaptureQueue


def frame(value: int = 42, shape=(8, 10, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


class CliTestCase(unittest.TestCase):
    """Base class with a temp directory and a mocked scanner harness."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def run_cli(self, argv, frames=None, setup=None):
        """Run :func:`filmscan.cli.main` with a mocked backend and Scanner.

        ``frames`` becomes the side effect of ``capture_settled`` (one frame
        per capture) and ``setup`` may customise the scanner mock before the
        command runs.  Returns ``(exit_code, scanner_context, scanner_mock)``.
        """
        scanner = MagicMock(name="ScannerMock")
        scanner.return_value.__exit__.return_value = False
        sc = scanner.return_value.__enter__.return_value
        if frames is None:
            sc.capture_settled.return_value = frame()
        else:
            sc.capture_settled.side_effect = list(frames)
        if setup is not None:
            setup(sc)

        backend = MagicMock(name="BackendMock")
        with patch("filmscan.cli.build_backend", return_value=backend), \
                patch("filmscan.cli.Scanner", scanner):
            with redirect_stdout(io.StringIO()) as out, \
                    redirect_stderr(io.StringIO()) as err:
                code = cli.main(argv)
        self.last_stdout = out.getvalue()
        self.last_stderr = err.getvalue()
        return code, sc, scanner


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.parser = cli.build_parser()

    def test_version_flag(self):
        buffer = io.StringIO()
        with self.assertRaises(SystemExit) as caught, redirect_stdout(buffer):
            self.parser.parse_args(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn(__version__, buffer.getvalue())

    def test_capture_defaults(self):
        args = self.parser.parse_args(["capture"])
        self.assertIs(args.func, cli.cmd_capture)
        self.assertEqual(args.mode, FilmMode.NEGATIVE.value)
        self.assertEqual(args.out, "capture.png")
        self.assertIsNone(args.format)
        self.assertEqual(args.quality, 85)
        self.assertEqual(args.settle, 0.5)
        self.assertEqual(args.timeout, 5.0)
        self.assertIsNone(args.bracket)
        self.assertEqual(args.bracket_step, 1.0)
        self.assertFalse(args.bracket_align)
        self.assertEqual(args.bracket_settle, 3)
        self.assertFalse(args.process)
        self.assertFalse(args.init)
        self.assertFalse(args.auto_exposure)
        self.assertIsNone(args.aec)
        self.assertIsNone(args.gain)

    def test_scan_defaults(self):
        args = self.parser.parse_args(["scan"])
        self.assertIs(args.func, cli.cmd_scan)
        self.assertEqual(args.folder, ".")
        self.assertEqual(args.pattern, DEFAULT_PATTERN)
        self.assertEqual(args.count, 1)
        self.assertIsNone(args.format)
        self.assertEqual(args.quality, 85)
        self.assertFalse(hasattr(args, "still"))

    def test_flat_defaults(self):
        args = self.parser.parse_args(["flat"])
        self.assertIs(args.func, cli.cmd_flat)
        self.assertEqual(args.out, "flat.png")
        self.assertEqual(args.blur, 31)
        self.assertIsNone(args.format)

    def test_backend_platform_default(self):
        expected = "ks" if sys.platform == "win32" else "libusb"
        self.assertEqual(self.parser.parse_args(["info"]).backend, expected)

    def test_register_syntax_is_unchanged(self):
        args = self.parser.parse_args(["regread", "0xF6"])
        self.assertIs(args.func, cli.cmd_regread)
        self.assertEqual(args.reg, 0xF6)

        args = self.parser.parse_args(["regwrite", "0x23", "0x10"])
        self.assertIs(args.func, cli.cmd_regwrite)
        self.assertEqual((args.reg, args.value), (0x23, 0x10))

        args = self.parser.parse_args(["sensorread", "0x0A"])
        self.assertIs(args.func, cli.cmd_sensorread)
        self.assertEqual(args.reg, 0x0A)

        args = self.parser.parse_args(["sensorwrite", "0x0A", "0x01"])
        self.assertIs(args.func, cli.cmd_sensorwrite)
        self.assertEqual((args.reg, args.value), (0x0A, 0x01))

    def test_queue_subcommands_dispatch(self):
        cases = {
            "list": cli.cmd_queue_list,
            "add": cli.cmd_queue_add,
            "save": cli.cmd_queue_save,
            "remove": cli.cmd_queue_remove,
            "clear": cli.cmd_queue_clear,
        }
        for name, func in cases.items():
            extra = ["0"] if name == "remove" else []
            args = self.parser.parse_args(["queue", name, *extra])
            self.assertIs(args.func, func, name)
            self.assertEqual(args.queue_command, name)

    def test_queue_dir_is_accepted_on_either_side_of_the_subcommand(self):
        before = self.parser.parse_args(["queue", "--queue-dir", "/tmp/q", "list"])
        self.assertEqual(before.queue_dir, Path("/tmp/q"))
        after = self.parser.parse_args(["queue", "list", "--queue-dir", "/tmp/q"])
        self.assertEqual(after.queue_dir, Path("/tmp/q"))
        self.assertFalse(hasattr(self.parser.parse_args(["queue", "list"]), "queue_dir"))

    def test_invalid_format_and_count_are_rejected(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["capture", "--format", "gif"])
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["scan", "--count", "0"])
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["queue"])
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["capture", "--quality", "101"])
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["capture", "--bracket", "4"])
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["capture", "--bracket-step", "0"])
            with self.assertRaises(SystemExit):
                self.parser.parse_args(["capture", "--bracket-settle", "-1"])

    def test_bracket_options(self):
        args = self.parser.parse_args(
            ["capture", "--bracket", "5", "--bracket-step", "1.5",
             "--bracket-align", "--bracket-settle", "5",
             "--bracket-average", "3"]
        )
        self.assertEqual(args.bracket, 5)
        self.assertEqual(args.bracket_step, 1.5)
        self.assertTrue(args.bracket_align)
        self.assertEqual(args.bracket_settle, 5)
        self.assertEqual(args.bracket_average, 3)
        with self.assertRaises(SystemExit):
            self.parser.parse_args(["capture", "--bracket-average", "5"])


class InfoCommandTests(CliTestCase):
    def test_info_opens_and_closes_the_scanner(self):
        def setup(sc):
            sc.backend.name = "fake"
            sc.backend.read_bridge_register.return_value = 0x12

        code, _, scanner = self.run_cli(["info"], setup=setup)
        self.assertEqual(code, 0)
        self.assertIn("backend: fake", self.last_stdout)
        self.assertIn("register F1: 0x12", self.last_stdout)
        scanner.return_value.__exit__.assert_called_once()


class CaptureCommandTests(CliTestCase):
    def test_capture_infers_png_and_saves_the_file(self):
        out = self.tmp / "frame.png"
        code, sc, scanner = self.run_cli(
            ["capture", "--out", str(out), "--settle", "0"]
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.is_file())
        self.assertGreater(out.stat().st_size, 0)
        sc.start_stream.assert_called_once_with()
        sc.apply_mode.assert_called_once_with(FilmMode.NEGATIVE)
        sc.capture_settled.assert_called_once_with(settle=0.0, timeout=5.0)
        scanner.return_value.__exit__.assert_called_once()

    def test_capture_saves_a_real_jpg_file(self):
        out = self.tmp / "frame.jpg"
        code, _, _ = self.run_cli(["capture", "--out", str(out)])
        self.assertEqual(code, 0)
        self.assertTrue(out.is_file())
        self.assertGreater(out.stat().st_size, 0)
        self.assertIsNotNone(cv2.imread(str(out)))

    def test_capture_infers_jpg_and_passes_quality_through(self):
        out = self.tmp / "frame.jpg"
        encoded = (True, np.array([1, 2, 3], dtype=np.uint8))
        with patch("filmscan.cli.cv2.imencode", return_value=encoded) as imencode:
            code, _, _ = self.run_cli(
                ["capture", "--out", str(out), "--quality", "73"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(imencode.call_count, 1)
        args, _kwargs = imencode.call_args
        self.assertEqual(args[0], ".jpg")
        self.assertEqual(args[2], [cv2.IMWRITE_JPEG_QUALITY, 73])
        self.assertEqual(out.read_bytes(), b"\x01\x02\x03")

    def test_explicit_format_overrides_the_out_suffix(self):
        out = self.tmp / "frame.png"
        code, _, _ = self.run_cli(
            ["capture", "--out", str(out), "--format", "jpg"]
        )
        self.assertEqual(code, 0)
        self.assertTrue((self.tmp / "frame.jpg").is_file())
        self.assertFalse(out.exists())

    def test_mode_and_manual_exposure_are_applied(self):
        code, sc, _ = self.run_cli(
            ["capture", "--mode", "bw", "--aec", "0x08", "--gain", "4",
             "--out", str(self.tmp / "bw.png")]
        )
        self.assertEqual(code, 0)
        sc.apply_mode.assert_called_once_with(FilmMode.BW)
        sc.set_exposure.assert_called_once_with(0x08, 4)
        sc.auto_exposure.assert_not_called()

    def test_auto_exposure_is_used_before_capturing(self):
        code, sc, _ = self.run_cli(
            ["capture", "--auto-exposure", "--out", str(self.tmp / "auto.png")]
        )
        self.assertEqual(code, 0)
        sc.wait_stable.assert_called_once_with()
        sc.auto_exposure.assert_called_once_with()
        sc.set_exposure.assert_not_called()

    def test_failure_reports_friendly_error_and_still_closes_the_device(self):
        def setup(sc):
            sc.capture_settled.side_effect = RuntimeError("usb gone")

        code, _, scanner = self.run_cli(
            ["capture", "--out", str(self.tmp / "fail.png")], setup=setup
        )
        self.assertEqual(code, 1)
        self.assertIn("error: usb gone", self.last_stderr)
        scanner.return_value.__exit__.assert_called_once()


class BracketCommandTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.frames = [frame(10), frame(20), frame(30)]

    def bracket_setup(self, frames=None):
        frames = list(frames if frames is not None else self.frames)

        def setup(sc):
            sc.bracket_base_exposure.return_value = (128, 0)
            sc.capture_bracket.return_value = frames

        return setup

    def test_capture_runs_a_bracket_and_saves_the_fused_frame(self):
        out = self.tmp / "bracket.png"
        code, sc, _ = self.run_cli(
            ["capture", "--bracket", "3", "--out", str(out)],
            setup=self.bracket_setup(),
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.is_file())
        sc.capture_settled.assert_not_called()
        sc.bracket_base_exposure.assert_called_once_with()
        steps = sc.capture_bracket.call_args.args[0]
        self.assertEqual(steps, [(64, 0), (128, 0), (256, 0)])
        self.assertEqual(sc.capture_bracket.call_args.kwargs["settle_frames"], 3)
        self.assertEqual(sc.capture_bracket.call_args.kwargs["timeout"], 5.0)

    def test_bracket_options_reach_the_burst(self):
        code, sc, _ = self.run_cli(
            ["capture", "--bracket", "5", "--bracket-step", "1",
             "--bracket-settle", "5", "--out", str(self.tmp / "b.png")],
            setup=self.bracket_setup([frame(10)] * 5),
        )
        self.assertEqual(code, 0)
        steps = sc.capture_bracket.call_args.args[0]
        self.assertEqual([aec for aec, _gain in steps],
                         [32, 64, 128, 256, 512])
        self.assertEqual(sc.capture_bracket.call_args.kwargs["settle_frames"], 5)

    def test_scan_brackets_every_frame(self):
        folder = self.tmp / "scans"
        code, sc, _ = self.run_cli(
            ["scan", "--bracket", "3", "--count", "2", "--folder", str(folder)],
            setup=self.bracket_setup(),
        )
        self.assertEqual(code, 0)
        self.assertEqual(sc.capture_bracket.call_count, 2)
        sc.capture_settled.assert_not_called()
        self.assertEqual(
            sorted(path.name for path in folder.iterdir()),
            ["scan_001.png", "scan_002.png"],
        )

    def test_auto_exposure_first_then_a_bracket(self):
        code, sc, _ = self.run_cli(
            ["capture", "--auto-exposure", "--bracket", "3",
             "--out", str(self.tmp / "a.png")],
            setup=self.bracket_setup(),
        )
        self.assertEqual(code, 0)
        sc.auto_exposure.assert_called_once_with()
        sc.bracket_base_exposure.assert_called_once_with()

    def test_bracket_failure_closes_the_device(self):
        def setup(sc):
            sc.bracket_base_exposure.return_value = (128, 0)
            sc.capture_bracket.side_effect = RuntimeError("usb gone")

        code, _sc, scanner = self.run_cli(
            ["capture", "--bracket", "3", "--out", str(self.tmp / "f.png")],
            setup=setup,
        )
        self.assertEqual(code, 1)
        self.assertIn("error: usb gone", self.last_stderr)
        scanner.return_value.__exit__.assert_called_once()


class ScanCommandTests(CliTestCase):
    def test_scan_skips_existing_names(self):
        folder = self.tmp / "scans"
        folder.mkdir()
        (folder / "scan_002.png").write_bytes(b"existing")

        code, sc, _ = self.run_cli(
            ["scan", "--folder", str(folder), "--count", "2", "--settle", "0"],
            frames=[frame(1), frame(2)],
        )
        self.assertEqual(code, 0)
        self.assertTrue((folder / "scan_001.png").is_file())
        self.assertTrue((folder / "scan_003.png").is_file())
        self.assertEqual((folder / "scan_002.png").read_bytes(), b"existing")
        self.assertEqual(sc.capture_settled.call_count, 2)
        self.assertEqual(
            sc.capture_settled.call_args_list,
            [call(settle=0.0, timeout=5.0), call(settle=0.0, timeout=5.0)],
        )

    def test_scan_uses_the_requested_format_and_quality(self):
        folder = self.tmp / "jpg"
        encoded = (True, np.array([9], dtype=np.uint8))
        with patch("filmscan.cli.cv2.imencode", return_value=encoded) as imencode:
            code, _, _ = self.run_cli(
                ["scan", "--folder", str(folder), "--count", "2",
                 "--pattern", "roll_NNN", "--format", "jpg", "--quality", "61"],
                frames=[frame(1), frame(2)],
            )
        self.assertEqual(code, 0)
        self.assertEqual(imencode.call_count, 2)
        for call_args in imencode.call_args_list:
            self.assertEqual(call_args.args[0], ".jpg")
            self.assertEqual(call_args.args[2], [cv2.IMWRITE_JPEG_QUALITY, 61])
        self.assertEqual(
            sorted(path.name for path in folder.iterdir()),
            ["roll_001.jpg", "roll_002.jpg"],
        )


class FlatCommandTests(CliTestCase):
    def test_flat_captures_and_saves(self):
        out = self.tmp / "flat.png"

        def setup(sc):
            sc.capture_flat_field.return_value = frame(90)

        code, sc, _ = self.run_cli(
            ["flat", "--out", str(out), "--blur", "5"], setup=setup
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.is_file())
        sc.capture_flat_field.assert_called_once_with(blur=5)


class QueueCommandTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.qdir = self.tmp / "queue"

    def populate(self) -> CaptureQueue:
        queue = CaptureQueue(self.qdir)
        queue.add(frame(10), mode="negative", label="First")
        queue.add(frame(20), mode="slide")
        return queue

    def test_list_shows_index_label_and_created_date(self):
        queue = self.populate()
        code, _, _ = self.run_cli(
            ["queue", "--queue-dir", str(self.qdir), "list"]
        )
        self.assertEqual(code, 0)
        lines = self.last_stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].split()[0], "0")
        self.assertIn("First", lines[0])
        self.assertIn(queue[0].created, lines[0])
        self.assertIn("slide", lines[1])

    def test_queue_dir_also_works_after_the_subcommand(self):
        self.populate()
        code, _, _ = self.run_cli(["queue", "list", "--queue-dir", str(self.qdir)])
        self.assertEqual(code, 0)
        self.assertIn("First", self.last_stdout)

    def test_add_captures_one_frame_into_the_queue(self):
        code, sc, _ = self.run_cli(
            ["queue", "--queue-dir", str(self.qdir), "add", "--mode", "bw",
             "--label", "Test capture"],
            frames=[frame(23)],
        )
        self.assertEqual(code, 0)
        queue = CaptureQueue(self.qdir)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0].mode, "bw")
        self.assertEqual(queue[0].label, "Test capture")
        np.testing.assert_array_equal(queue[0].image, frame(23))
        sc.apply_mode.assert_called_once_with(FilmMode.BW)

    def test_save_writes_all_queued_captures_and_skips_existing(self):
        self.populate()
        folder = self.tmp / "out"
        folder.mkdir()
        (folder / "roll_001.jpg").write_bytes(b"keep")

        code, _, _ = self.run_cli(
            ["queue", "save", "--queue-dir", str(self.qdir),
             "--folder", str(folder), "--pattern", "roll_NNN",
             "--format", "jpg", "--quality", "60"],
        )
        self.assertEqual(code, 0)
        self.assertEqual((folder / "roll_001.jpg").read_bytes(), b"keep")
        self.assertTrue((folder / "roll_002.jpg").is_file())
        self.assertTrue((folder / "roll_003.jpg").is_file())
        self.assertGreater((folder / "roll_002.jpg").stat().st_size, 0)

    def test_remove_and_clear(self):
        self.populate()
        code, _, _ = self.run_cli(
            ["queue", "--queue-dir", str(self.qdir), "remove", "0"]
        )
        self.assertEqual(code, 0)
        queue = CaptureQueue(self.qdir)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0].mode, "slide")

        code, _, _ = self.run_cli(
            ["queue", "--queue-dir", str(self.qdir), "clear"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(CaptureQueue(self.qdir)), 0)

    def test_remove_out_of_range_fails_friendly(self):
        self.populate()
        code, _, _ = self.run_cli(
            ["queue", "--queue-dir", str(self.qdir), "remove", "9"]
        )
        self.assertEqual(code, 1)
        self.assertIn("out of range", self.last_stderr)
        self.assertEqual(len(CaptureQueue(self.qdir)), 2)


class CliHelperTests(unittest.TestCase):
    def test_output_path_expands_home(self):
        path, fmt = cli._resolve_output("~/scans/frame.png", None)
        self.assertEqual(path, Path.home() / "scans" / "frame.png")
        self.assertEqual(fmt, "png")

    def test_save_image_handles_non_ascii_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "üñî_001.png"
            cli._save_image(path, frame(), "png", 85)
            self.assertTrue(path.is_file())

    def test_ks_backend_is_rejected_off_windows(self):
        with patch.object(cli.sys, "platform", "darwin"):
            with self.assertRaises(cli.ScannerError) as caught:
                cli.build_backend("ks")
        self.assertIn("Windows", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
