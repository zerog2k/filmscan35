"""Command-line interface for the film scanner.

The CLI mirrors what the desktop application does: it opens the device through a
:class:`~filmscan.scanner.Scanner`, optionally applies a film mode, exposure
and the vendor color pipeline, and writes the result.  The scanner is always
closed (and the backlight switched off) through the :class:`Scanner` context
manager, including when a command fails.

Examples:
    python -m filmscan.cli info
    python -m filmscan.cli capture --mode slide --out slide.png
    python -m filmscan.cli capture --bracket 3 --out fused.png
    python -m filmscan.cli scan --count 6 --folder scans --pattern roll1_NNN
    python -m filmscan.cli queue list
    python -m filmscan.cli queue save --folder out --format jpg --quality 90
    python -m filmscan.cli flat --out flat.png
    python -m filmscan.cli regread 0xF6
    python -m filmscan.cli regwrite 0x23 0x10
    python -m filmscan.cli sensorread 0x0A
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional, Sequence, Tuple

import cv2
import numpy as np

from filmscan.backends.base import ScannerError
from filmscan.bracketing import (
    DEFAULT_SETTLE_FRAMES,
    BracketProfile,
    merge_exposures,
    plan_bracket,
)
from filmscan.processing import despeckle_chroma
from filmscan.naming import DEFAULT_PATTERN, plan_save
from filmscan.registers import FilmMode
from filmscan.scanner import Scanner
from filmscan import __version__
from filmscan.session import CaptureQueue, default_queue_dir

logger = logging.getLogger(__name__)

#: Output formats understood by the CLI.
FORMATS = ("png", "jpg")

_FORMAT_EXTENSIONS = {"png": ".png", "jpg": ".jpg"}
_EXTENSION_FORMATS = {".png": "png", ".jpg": "jpg", ".jpeg": "jpg"}

#: PNG compression used for CLI output (the queue uses the same value).
PNG_COMPRESSION = 3


def build_backend(name: str):
    """Create the transport for ``name`` (``ks`` or ``libusb``)."""
    if name == "ks":
        if sys.platform != "win32":
            raise ScannerError("the 'ks' backend is only available on Windows")
        try:
            from filmscan.backends.ks_directshow import KsDirectShowBackend
        except ImportError as exc:
            raise ScannerError(
                "the 'ks' backend needs comtypes: pip install 'filmscan[win]'"
            ) from exc
        return KsDirectShowBackend()
    if name == "libusb":
        try:
            from filmscan.backends.libusb_backend import LibusbBackend
        except ImportError as exc:
            raise ScannerError(
                "the 'libusb' backend needs pyusb: pip install 'filmscan[usb]'"
            ) from exc
        return LibusbBackend()
    raise ValueError("unknown backend %r (available: ks, libusb)" % name)


# -- output helpers --------------------------------------------------------
def _resolve_format(value: Optional[str], default: str = "png") -> str:
    """Validate a ``--format`` value, falling back to ``default``."""
    if value is None:
        return default
    fmt = value.strip().lower()
    if fmt not in FORMATS:
        raise ValueError("unsupported output format %r (use png or jpg)" % value)
    return fmt


def _resolve_output(out: str, value: Optional[str]) -> Tuple[Path, str]:
    """Return the output path and format for an explicit ``--out``.

    The format is inferred from the suffix unless ``--format`` is given, in
    which case it wins and a mismatching suffix is replaced.
    """
    path = Path(out).expanduser()
    suffix = path.suffix.lower()
    if suffix and suffix not in _EXTENSION_FORMATS:
        raise ValueError(
            "unsupported output extension %r (use .png or .jpg)" % path.suffix
        )
    fmt = _resolve_format(value, _EXTENSION_FORMATS.get(suffix, "png"))
    if not suffix:
        path = path.with_name(path.name + _FORMAT_EXTENSIONS[fmt])
    elif fmt == "jpg" and suffix == ".jpeg":
        pass
    elif suffix != _FORMAT_EXTENSIONS[fmt]:
        path = path.with_suffix(_FORMAT_EXTENSIONS[fmt])
    return path, fmt


def _save_image(path: Path, image: np.ndarray, fmt: str, quality: int) -> None:
    """Write an RGB uint8 frame as PNG or JPEG (quality only affects JPEG)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
    if fmt == "jpg":
        params = [cv2.IMWRITE_JPEG_QUALITY, int(quality)]
    else:
        params = [cv2.IMWRITE_PNG_COMPRESSION, PNG_COMPRESSION]
    ok, buffer = cv2.imencode("." + fmt, encoded, params)
    if not ok:
        raise ScannerError("could not encode %s" % path)
    # Write through pathlib: OpenCV's own file I/O cannot handle non-ASCII
    # paths on Windows.
    path.write_bytes(buffer.tobytes())
    logger.debug("wrote %s (%s)", path, fmt)


def _describe(frame: np.ndarray) -> str:
    return "frame %dx%d dtype=%s min=%d max=%d mean=%.2f" % (
        frame.shape[1], frame.shape[0], frame.dtype, frame.min(), frame.max(), frame.mean())


# -- shared capture pipeline ----------------------------------------------
def _prepare_scanner(sc: Scanner, args) -> FilmMode:
    """Start the stream and apply the requested mode/exposure configuration."""
    # Register writes only stick once the driver has the stream open, so start
    # it before applying the sensor setup.
    sc.start_stream()
    if args.init:
        sc.initialize_sensor()
    mode = FilmMode(args.mode)
    sc.apply_mode(mode)
    if args.apply_bridge:
        sc.apply_bridge_mode(mode)
    if args.init or args.auto_exposure:
        sc.wait_stable()
    if args.auto_exposure:
        sc.auto_exposure()
    elif args.aec is not None:
        sc.set_exposure(args.aec, args.gain)
    return mode


def _grab_frame(sc: Scanner, args) -> np.ndarray:
    if getattr(args, "still", False):
        return sc.capture_still(settle=args.settle, timeout=args.timeout)
    return sc.capture_settled(settle=args.settle, timeout=args.timeout)


def _grab_bracket(sc: Scanner, args) -> np.ndarray:
    """Capture and fuse a multi-exposure bracket."""
    profile = BracketProfile(
        frames=int(args.bracket),
        ev_step=float(args.bracket_step),
        align=bool(args.bracket_align),
        settle_frames=int(args.bracket_settle),
        average_ev_frames=int(args.bracket_average),
        despeckle=bool(getattr(args, "bracket_despeckle", False)),
    )
    with sc.preserving_picture_state():
        base_aec, base_gain = sc.bracket_base_exposure()
        steps = plan_bracket(base_aec, base_gain, profile)
        logger.info(
            "bracket: base AEC=%d gain=%d -> %s",
            base_aec,
            base_gain,
            ", ".join(
                "%+gEV(AEC=%d)" % (step.ev, step.aec) for step in steps
            ),
        )
        frames = sc.capture_bracket(
            [(step.aec, step.gain) for step in steps],
            settle_frames=profile.settle_frames,
            averages=[
                profile.average_ev_frames if step.ev > 0 else 1
                for step in steps
            ],
            timeout=args.timeout,
        )
    fused = merge_exposures(frames, method=profile.method, align=profile.align)
    # Release the source frames before the rest of the pipeline allocates.
    del frames
    if profile.despeckle:
        fused = despeckle_chroma(fused)
    return fused


def _apply_processing(frame: np.ndarray, mode: FilmMode, args) -> np.ndarray:
    """Optionally run the vendor color matrix / level / flat-field pipeline."""
    if not getattr(args, "process", False):
        return frame
    from filmscan.processing import process_frame

    flat = None
    if getattr(args, "flat", None):
        # np.fromfile + imdecode handles non-ASCII paths on Windows.
        raw = cv2.imdecode(np.fromfile(args.flat, dtype=np.uint8), cv2.IMREAD_COLOR)
        if raw is None:
            raise ValueError("cannot read flat field %s" % args.flat)
        flat = cv2.cvtColor(raw, cv2.COLOR_BGR2RGB)
    return process_frame(
        frame,
        mode,
        matrix_scale=args.matrix_scale,
        do_auto_level=not args.no_auto_level,
        flat=flat,
        shading_strength=args.shading_strength,
    )


def _capture_frame(sc: Scanner, args, mode: FilmMode) -> np.ndarray:
    if getattr(args, "bracket", None):
        frame = _grab_bracket(sc, args)
    else:
        frame = _grab_frame(sc, args)
    frame = _apply_processing(frame, mode, args)
    return frame


# -- commands --------------------------------------------------------------
def cmd_info(args) -> int:
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        print("backend:", sc.backend.name)
        print("status F6: 0x%02X" % sc.backend.read_bridge_register(0xF6))
        for reg in (0xF1, 0xF2, 0xF3, 0xF5):
            print("register %02X: 0x%02X" % (reg, sc.backend.read_bridge_register(reg)))
    return 0


def cmd_capture(args) -> int:
    out, fmt = _resolve_output(args.out, args.format)
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        mode = _prepare_scanner(sc, args)
        frame = _capture_frame(sc, args, mode)
        print(_describe(frame))
        _save_image(out, frame, fmt, args.quality)
        print("saved", out)
    return 0


def cmd_scan(args) -> int:
    fmt = _resolve_format(args.format)
    extension = _FORMAT_EXTENSIONS[fmt]
    paths = plan_save(Path(args.folder).expanduser(), args.pattern, extension, args.count)
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        mode = _prepare_scanner(sc, args)
        for path in paths:
            frame = _capture_frame(sc, args, mode)
            _save_image(path, frame, fmt, args.quality)
            print("saved", path)
    return 0


def cmd_flat(args) -> int:
    out, fmt = _resolve_output(args.out, args.format)
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        _prepare_scanner(sc, args)
        frame = sc.capture_flat_field(blur=args.blur)
        print(_describe(frame))
        _save_image(out, frame, fmt, args.quality)
        print("saved", out)
    return 0


# -- persistent capture queue ---------------------------------------------
def _open_queue(args) -> CaptureQueue:
    directory = getattr(args, "queue_dir", None) or default_queue_dir()
    return CaptureQueue(Path(directory).expanduser())


def cmd_queue_list(args) -> int:
    queue = _open_queue(args)
    if not queue:
        print("queue is empty")
        return 0
    for index, capture in enumerate(queue):
        print("%3d  %-16s %s" % (index, capture.label or capture.mode or "-", capture.created))
    return 0


def cmd_queue_add(args) -> int:
    queue = _open_queue(args)
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        mode = _prepare_scanner(sc, args)
        frame = _capture_frame(sc, args, mode)
        print(_describe(frame))
        queue.add(frame, mode=mode.value, label=args.label)
        print("queued %d (%s)" % (len(queue) - 1, mode.value))
    return 0


def cmd_queue_save(args) -> int:
    queue = _open_queue(args)
    if not queue:
        print("queue is empty")
        return 0
    fmt = _resolve_format(args.format)
    extension = _FORMAT_EXTENSIONS[fmt]
    folder = Path(args.folder).expanduser()
    paths = plan_save(folder, args.pattern, extension, len(queue))
    written = queue.save_images(
        folder, paths, extension=extension, quality=args.quality
    )
    for path in written:
        print("saved", path)
    return 0


def cmd_queue_remove(args) -> int:
    queue = _open_queue(args)
    if not 0 <= args.index < len(queue):
        raise ValueError(
            "queue index %d out of range (0..%d)" % (args.index, len(queue) - 1)
        )
    queue.remove(args.index)
    print("removed queue entry %d" % args.index)
    return 0


def cmd_queue_clear(args) -> int:
    queue = _open_queue(args)
    queue.clear()
    print("queue cleared")
    return 0


# -- register commands -----------------------------------------------------
def cmd_regread(args) -> int:
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        print("0x%02X" % sc.backend.read_bridge_register(args.reg))
    return 0


def cmd_regwrite(args) -> int:
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        sc.backend.write_bridge_register(args.reg, args.value)
        print("wrote 0x%02X=0x%02X" % (args.reg, args.value))
    return 0


def cmd_sensorread(args) -> int:
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        print("0x%02X" % sc.backend.read_sensor_register(args.reg))
    return 0


def cmd_sensorwrite(args) -> int:
    backend = build_backend(args.backend)
    with Scanner(backend) as sc:
        sc.backend.write_sensor_register(args.reg, args.value)
        print("wrote sensor 0x%02X=0x%02X" % (args.reg, args.value))
    return 0


# -- argument parsing ------------------------------------------------------
def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if not number > 0.0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def _quality(value: str) -> int:
    number = int(value)
    if not 0 <= number <= 100:
        raise argparse.ArgumentTypeError("quality must be between 0 and 100")
    return number


def _add_queue_dir(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--queue-dir",
        type=Path,
        default=argparse.SUPPRESS,
        metavar="DIR",
        help="capture queue directory (default: %s)" % default_queue_dir(),
    )


def _add_exposure_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", default=FilmMode.NEGATIVE.value,
                        choices=[m.value for m in FilmMode],
                        help="film type (default: %(default)s)")
    parser.add_argument("--init", action="store_true",
                        help="send the full sensor init sequence first (driver normally does this)")
    parser.add_argument("--apply-bridge", action="store_true",
                        help="also send the config's 0x01XX bridge values (unverified)")
    parser.add_argument("--auto-exposure", action="store_true",
                        help="binary-search the exposure before capturing")
    parser.add_argument("--aec", type=lambda s: int(s, 0), default=None,
                        help="manual exposure value (e.g. 0x08); default is the mode table's auto exposure")
    parser.add_argument("--gain", type=lambda s: int(s, 0), default=None,
                        help="manual sensor gain (implies manual AGC)")


def _add_capture_options(parser: argparse.ArgumentParser, *,
                         process: bool = True, still: bool = True) -> None:
    _add_exposure_options(parser)
    parser.add_argument("--settle", type=float, default=0.5,
                        help="seconds of frames to discard before the saved frame")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--bracket", type=int, choices=(3, 5), default=None,
                        help="capture a multi-exposure bracket of N frames and fuse it")
    parser.add_argument("--bracket-step", type=_positive_float, default=1.0,
                        metavar="EV",
                        help="EV step between bracket frames (default: %(default)s)")
    parser.add_argument("--bracket-align", action="store_true",
                        help="align the bracket frames (ECC translation) before merging")
    parser.add_argument("--bracket-settle", type=_non_negative_int,
                        default=DEFAULT_SETTLE_FRAMES, metavar="N",
                        help="frames discarded after each exposure change "
                             "(default: %(default)s)")
    parser.add_argument("--bracket-average", type=int, choices=(1, 2, 3, 4),
                        default=1, metavar="N",
                        help="frames averaged at each +EV step to cut noise "
                             "(default: %(default)s)")
    parser.add_argument("--bracket-despeckle", action="store_true",
                        help="median-filter the fused image's chroma to remove "
                             "colored sprites at sharp edges")
    if process:
        parser.add_argument("--process", action="store_true",
                            help="apply the vendor color matrix + auto level before saving")
        parser.add_argument("--no-auto-level", action="store_true",
                            help="with --process: skip the auto level step")
        parser.add_argument("--flat", default=None,
                            help="flat-field PNG for lens-shading correction (with --process)")
        parser.add_argument("--shading-strength", type=float, default=1.0,
                            help="lens-shading correction strength (0..1)")
        parser.add_argument("--matrix-scale", type=float, default=256.0,
                            help="color matrix coefficient scale (default 256 = Q8)")
    if still:
        parser.add_argument("--still", action="store_true",
                            help="trigger the still-capture GPIO latch before grabbing")


def _add_output_options(parser: argparse.ArgumentParser, default_out: str) -> None:
    parser.add_argument("--out", default=default_out,
                        help="output file (default: %(default)s)")
    parser.add_argument("--format", choices=FORMATS, default=None,
                        help="output format; inferred from --out suffix by default")
    parser.add_argument("--quality", type=_quality, default=85,
                        help="JPEG quality 0-100 (default: %(default)s)")


def _add_queue_subcommand(sub, name: str, func, help_text: str):
    parser = sub.add_parser(name, help=help_text)
    _add_queue_dir(parser)
    parser.set_defaults(func=func)
    return parser


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argparse parser (public for tests and tooling)."""
    default_backend = "ks" if sys.platform == "win32" else "libusb"
    parser = argparse.ArgumentParser(
        prog="filmscan", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="enable debug logging")
    parser.add_argument("--version", action="version",
                        version="%(prog)s " + __version__)
    parser.add_argument("--backend", default=default_backend,
                        choices=["ks", "libusb"],
                        help="transport to use (default: %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("info", help="open the device and dump a few registers")
    sp.set_defaults(func=cmd_info)

    sp = sub.add_parser("capture", help="capture one frame and save it")
    _add_capture_options(sp)
    _add_output_options(sp, "capture.png")
    sp.set_defaults(func=cmd_capture)

    sp = sub.add_parser("scan", help="capture a sequence of frames into a folder")
    _add_capture_options(sp, still=False)
    sp.add_argument("--folder", default=".", help="output folder (default: %(default)s)")
    sp.add_argument("--pattern", default=DEFAULT_PATTERN,
                    help="filename pattern, e.g. scan_NNN (default: %(default)s)")
    sp.add_argument("--count", type=_positive_int, default=1,
                    help="number of frames (default: %(default)s)")
    sp.add_argument("--format", choices=FORMATS, default=None,
                    help="output format (default: png)")
    sp.add_argument("--quality", type=_quality, default=85,
                    help="JPEG quality 0-100 (default: %(default)s)")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("flat", help="capture a flat field for lens-shading correction")
    _add_exposure_options(sp)
    sp.add_argument("--blur", type=int, default=31,
                    help="Gaussian blur kernel for the flat field (default: %(default)s)")
    _add_output_options(sp, "flat.png")
    sp.set_defaults(func=cmd_flat)

    sp = sub.add_parser("queue", help="inspect or export the persistent capture queue")
    _add_queue_dir(sp)
    qsub = sp.add_subparsers(dest="queue_command", required=True)

    _add_queue_subcommand(qsub, "list", cmd_queue_list, "list queued captures")

    qsp = _add_queue_subcommand(qsub, "add", cmd_queue_add,
                                "capture one frame and append it to the queue")
    _add_capture_options(qsp, still=False)
    qsp.add_argument("--label", default="",
                     help="label stored with the capture (default: the film mode)")

    qsp = _add_queue_subcommand(qsub, "save", cmd_queue_save,
                                "write all queued captures to a folder")
    qsp.add_argument("--folder", default=".", help="output folder (default: %(default)s)")
    qsp.add_argument("--pattern", default=DEFAULT_PATTERN,
                     help="filename pattern (default: %(default)s)")
    qsp.add_argument("--format", choices=FORMATS, default=None,
                     help="output format (default: png)")
    qsp.add_argument("--quality", type=_quality, default=85,
                     help="JPEG quality 0-100 (default: %(default)s)")

    qsp = _add_queue_subcommand(qsub, "remove", cmd_queue_remove,
                                "remove one queued capture by index")
    qsp.add_argument("index", type=int, metavar="INDEX")

    _add_queue_subcommand(qsub, "clear", cmd_queue_clear, "remove every queued capture")

    sp = sub.add_parser("regread", help="read an OV550 bridge register")
    sp.add_argument("reg", type=lambda s: int(s, 0))
    sp.set_defaults(func=cmd_regread)

    sp = sub.add_parser("regwrite", help="write an OV550 bridge register")
    sp.add_argument("reg", type=lambda s: int(s, 0))
    sp.add_argument("value", type=lambda s: int(s, 0))
    sp.set_defaults(func=cmd_regwrite)

    sp = sub.add_parser("sensorread", help="read an OV5620 sensor register")
    sp.add_argument("reg", type=lambda s: int(s, 0))
    sp.set_defaults(func=cmd_sensorread)

    sp = sub.add_parser("sensorwrite", help="write an OV5620 sensor register")
    sp.add_argument("reg", type=lambda s: int(s, 0))
    sp.add_argument("value", type=lambda s: int(s, 0))
    sp.set_defaults(func=cmd_sensorwrite)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run one CLI command and return its exit status."""
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logger.debug("running command %s", args.command)
    try:
        result = args.func(args)
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # the device must never take the CLI down with it
        if args.verbose:
            logger.exception("command %s failed", args.command)
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0 if result is None else int(result)


if __name__ == "__main__":
    sys.exit(main())
