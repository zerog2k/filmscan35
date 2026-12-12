"""Cross-platform libusb (pyusb) backend for the OV550/OV5620 film scanner.

This backend talks to the scanner's vendor-specific USB interface directly
through libusb instead of the Windows kernel-streaming (KS) driver.  It is the
first step towards Linux/macOS support and towards replacing the old
``FilmScan.sys`` DirectShow stack.

Transport
---------
The OV550 bridge register protocol is a single vendor control request:

* write: ``bmRequestType=0x40, bRequest=1, wValue=0, wIndex=register``,
  one data byte (host -> device)
* read:  ``bmRequestType=0xC0, bRequest=1, wValue=0, wIndex=register``,
  one data byte (device -> host)

Sensor (OV5620 SCCB) access is built on top of it by
:class:`~filmscan.backends.base.ScannerBackend` (bridge registers F1-F6), so
any transport that implements the two bridge register methods gets sensor
control for free.

Streaming uses the isochronous IN endpoint 0x81 (video) and the interrupt IN
endpoint 0x83 (events).  Starting the stream selects the alternate setting
that contains endpoint 0x81; stopping returns to alternate setting 0.

Windows driver implications
---------------------------
libusb cannot use a device that is owned by a kernel driver.  On Windows the
vendor ``FilmScan.sys`` (USBCAMD2/KS) driver must therefore be replaced by
WinUSB or libusbK, normally with `Zadig <https://zadig.akeo.ie/>`_:

* WinUSB is enough for the register/control transport (this backend's main
  deliverable) and supports isochronous transfers on Windows 8.1+ with
  libusb >= 1.0.23, though libusb describes that path as less mature.
* libusbK supports isochronous transfers and is the tested choice for frame
  capture on Windows.

Once the driver is replaced the vendor application can no longer use the
scanner; going back requires reinstalling the vendor driver.  Close the
vendor application (and any other program holding the device) before opening
it through libusb.

On Linux the device node needs to be writable (udev rule or root), and on
macOS libusb must be installed (e.g. ``brew install libusb``); no driver
replacement is needed there.

Frame capture
-------------
pyusb has no public isochronous transfer API, so
:meth:`LibusbBackend.grab_frame` binds the libusb-1.0 shared library with
ctypes and drives ``libusb_submit_transfer`` /
``libusb_handle_events_timeout_completed`` directly (see
``grab_frame.__doc__`` for the ABI details).  The isochronous payload is
reassembled from 12-byte-prefixed firmware segments into 2592x1678 RAW8 Bayer
BGGR frames and debayered to RGB.

Private pyusb attributes
-----------------------
The ctypes layer reuses the libusb context and device handle that pyusb has
already opened.  pyusb does not expose them publicly, so this module depends
on its internals: ``device._ctx`` (a ``_ResourceManager`` in current pyusb),
``device._ctx.backend`` (the ``_LibUSB`` backend), ``backend.ctx`` (the
``libusb_context`` pointer), ``device._ctx.handle`` (a ``_DeviceHandle``) and
``_DeviceHandle.handle`` (the ``libusb_device_handle`` pointer).  A pyusb
release that renames these attributes breaks isochronous capture; the
register transport is unaffected because it uses the public pyusb API.

Testing status
--------------
Verified end to end on macOS (libusb 1.0.30, no kernel driver bound): bridge
register access, OV5620 SCCB access, isochronous frame capture at
2592x1678, frame assembly (the frame period is 4,349,376 payload bytes; the
firmware also emits a 60-byte metadata segment between frames that is not
image data and is dropped) and debayer.
The Linux and Windows paths are untested on hardware.  On Windows the vendor
KS driver owns the device: replace it with libusbK through
`Zadig <https://zadig.akeo.ie/>`_ (WinUSB isochronous support needs Windows
8.1+ and libusb >= 1.0.23 and is less mature; libusbK is the tested choice).
The offline self-test still covers the ctypes ABI mirroring,
segment stripping, frame assembly and debayer.

Usage::

    python -m filmscan.backends.libusb_backend    # offline logic + descriptor self-test
    from filmscan.backends.libusb_backend import LibusbBackend
"""
from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import sys
import time
from typing import List, Optional, Set, Tuple

import numpy as np
import usb.core
import usb.util

from filmscan.backends.base import ScannerBackend, ScannerError

logger = logging.getLogger(__name__)

__all__ = [
    "FrameAssembler",
    "LibusbBackend",
    "pop_frame",
    "raw_to_rgb",
    "strip_segment_prefix",
]

# -- USB identity and protocol constants -------------------------------------
VENDOR_ID = 0x05A9
PRODUCT_ID = 0x35E3
INTERFACE_NUMBER = 0

#: Isochronous IN endpoint carrying the video stream.
ISO_VIDEO_ENDPOINT = 0x81
#: Interrupt IN endpoint carrying button/still-image events.
EVENT_ENDPOINT = 0x83

#: Vendor control request used for bridge register access.
BRIDGE_REQUEST_TYPE_OUT = 0x40
BRIDGE_REQUEST_TYPE_IN = 0xC0
BRIDGE_REQUEST = 0x01

#: Bridge registers the vendor driver writes at stream open: hold the video
#: FIFO in reset (0xE0 bit3) and park the GPIO pads.  The FIFO is released
#: with 0xE0=0x00 once the sensor is configured (see start_stream()).
STREAM_OPEN_BRIDGE_SEQUENCE = [
    (0xE0, 0x08),
    (0x21, 0x90),
    (0x23, 0x00),
    (0x21, 0x10),
]

DEFAULT_TIMEOUT_MS = 1000

#: The OV550 occasionally answers a control transfer with a transient
#: libusb error (macOS reports "overflow" right after the device is opened),
#: so bridge register accesses are retried before the error is reported.
BRIDGE_ATTEMPTS = 3
BRIDGE_RETRY_DELAY = 0.05

#: Frame geometry of the OV550 stream (RAW8, debayered later).
#: The sensor delivers 1678 active lines per frame: the line stride is exactly
#: 2592 bytes and slicing at 1678 lines keeps the image phase-stable, while
#: 1680 lines rotates it by two lines per frame.  Between frames the firmware
#: also emits a 60-byte metadata segment (see ISO_METADATA_TRAILER), which is
#: not part of the image.
FRAME_WIDTH = 2592
FRAME_HEIGHT = 1678
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT
#: Endpoint 0x81 max packet size from the descriptor/profile.
ISO_MAX_PACKET_SIZE = 0x13FC
#: Per-packet header in front of the isochronous payload.
ISO_HEADER_SIZE = 12
#: Lines per isochronous payload block (diagnostic only; see below).
ISO_BLOCK_LINES = 840
#: Bytes in one 2592x840 firmware payload block.  A frame is 1678 lines:
#: two blocks minus two lines that the firmware drops per frame.
ISO_BLOCK_BYTES = FRAME_WIDTH * ISO_BLOCK_LINES
#: First byte of the 12-byte firmware prefix in front of every segment.
ISO_SEGMENT_MAGIC = 0x0C
#: Payload size of the per-frame metadata segment (sensor statistics).
ISO_METADATA_PAYLOAD = 60
#: Last four payload bytes of the per-frame metadata segment.
ISO_METADATA_TRAILER = b"\xff\x5a\xa5\x01"
#: Isochronous packets per transfer and transfers kept in flight.
#: 16 transfers x 32 packets is ~64 ms of stream buffering: enough to ride
#: through the Python-side frame processing between resubmissions, which
#: otherwise lets the schedule expire and the transfers underrun (macOS
#: reports that as a transfer error).
ISO_PACKETS_PER_TRANSFER = 32
ISO_TRANSFERS_IN_FLIGHT = 16
#: Longest single libusb event wait, so grab_frame() stays responsive and
#: the in-flight transfer queue cannot drain while events are being handled.
ISO_EVENT_SLICE = 0.01
#: How long to wait for cancelled transfers to be reaped by libusb.
ISO_CANCEL_TIMEOUT = 2.0
#: How often one grab_frame() call resynchronizes the stream after an error
#: before giving up (a resync costs about one frame).
MAX_STREAM_RESYNCS = 3

# pyusb renamed ENDPOINT_TYPE_ISOCHRONOUS to ENDPOINT_TYPE_ISO in some
# releases; both mean transfer type 1.
_ENDPOINT_TYPE_ISOCHRONOUS = getattr(usb.util, "ENDPOINT_TYPE_ISOCHRONOUS", 1)

_SPEED_NAMES = {0: "unknown", 1: "low", 2: "full", 3: "high", 4: "super"}
_TRANSFER_TYPE_NAMES = {0: "control", 1: "isochronous", 2: "bulk", 3: "interrupt"}

# -- libusb-1.0 isochronous ABI ----------------------------------------------
#: Transfer type value for isochronous endpoints (``libusb_transfer_type``).
LIBUSB_TRANSFER_TYPE_ISOCHRONOUS = 0x01

# ``libusb_transfer_status`` values.
LIBUSB_TRANSFER_COMPLETED = 0
LIBUSB_TRANSFER_ERROR = 1
LIBUSB_TRANSFER_TIMED_OUT = 2
LIBUSB_TRANSFER_CANCELLED = 3
LIBUSB_TRANSFER_STALL = 4
LIBUSB_TRANSFER_NO_DEVICE = 5
LIBUSB_TRANSFER_OVERFLOW = 6

# ``libusb_error`` values treated specially by the event loop.
LIBUSB_ERROR_NOT_FOUND = -5
LIBUSB_ERROR_TIMEOUT = -7
LIBUSB_ERROR_INTERRUPTED = -10

_TRANSFER_STATUS_NAMES = {
    LIBUSB_TRANSFER_COMPLETED: "completed",
    LIBUSB_TRANSFER_ERROR: "error",
    LIBUSB_TRANSFER_TIMED_OUT: "timed out",
    LIBUSB_TRANSFER_CANCELLED: "cancelled",
    LIBUSB_TRANSFER_STALL: "stalled",
    LIBUSB_TRANSFER_NO_DEVICE: "device disconnected",
    LIBUSB_TRANSFER_OVERFLOW: "overflow",
}

_LIBUSB_ERROR_NAMES = {
    -1: "I/O error",
    -2: "invalid parameter",
    -3: "access denied",
    -4: "no device",
    -5: "not found",
    -6: "resource busy",
    -7: "timeout",
    -8: "overflow",
    -9: "pipe error",
    -10: "interrupted",
    -11: "out of memory",
    -12: "operation not supported",
    -99: "other error",
}


def _transfer_status_name(status: int) -> str:
    """Return a readable ``libusb_transfer_status`` name."""
    return _TRANSFER_STATUS_NAMES.get(status, "unknown status %d" % status)


def _libusb_error_name(code: int) -> str:
    """Return a readable ``libusb_error`` name."""
    return _LIBUSB_ERROR_NAMES.get(code, "libusb error %d" % code)


class _StreamError(ScannerError):
    """Corrupt isochronous stream; grab_frame() resynchronizes and continues."""


class LibusbIsoPacketDescriptor(ctypes.Structure):
    """``struct libusb_iso_packet_descriptor`` from libusb.h."""

    _fields_ = [
        ("length", ctypes.c_uint),
        ("actual_length", ctypes.c_uint),
        ("status", ctypes.c_int),  # enum libusb_transfer_status
    ]


class LibusbTransfer(ctypes.Structure):
    """``struct libusb_transfer`` (64-bit layout) from libusb.h.

    ``iso_packet_desc`` is a flexible array member: the descriptors live
    directly behind the fixed part of the struct at offset 60 on 64-bit
    (see :func:`_iso_packet_descriptors`).  The extra four bytes of trailing
    padding are part of ``sizeof(struct libusb_transfer)`` and are harmless.
    """

    pass


#: ``libusb_transfer_cb_fn`` - invoked by libusb when a transfer completes.
LibusbTransferCallback = ctypes.CFUNCTYPE(None, ctypes.POINTER(LibusbTransfer))

LibusbTransfer._fields_ = [
    ("dev_handle", ctypes.c_void_p),
    ("flags", ctypes.c_uint8),
    ("endpoint", ctypes.c_uint8),
    ("type", ctypes.c_uint8),
    ("timeout", ctypes.c_uint),
    ("status", ctypes.c_int),  # enum libusb_transfer_status
    ("length", ctypes.c_int),
    ("actual_length", ctypes.c_int),
    ("callback", LibusbTransferCallback),
    ("user_data", ctypes.c_void_p),
    ("buffer", ctypes.POINTER(ctypes.c_ubyte)),
    ("num_iso_packets", ctypes.c_int),
    ("iso_packet_desc", LibusbIsoPacketDescriptor * 0),
]


if sys.platform == "win32":

    class _Timeval(ctypes.Structure):
        """Win32 ``struct timeval`` (two 32-bit longs)."""

        _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


elif sys.platform == "darwin":

    class _Timeval(ctypes.Structure):
        """Darwin ``struct timeval`` (64-bit time_t, 32-bit suseconds_t)."""

        _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int)]


else:

    class _Timeval(ctypes.Structure):
        """POSIX 64-bit ``struct timeval``."""

        _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


def _timeval(seconds: float) -> _Timeval:
    """Build a ``struct timeval`` for *seconds* (clamped at zero)."""
    seconds = max(0.0, seconds)
    whole = int(seconds)
    value = _Timeval()
    value.tv_sec = whole
    value.tv_usec = int((seconds - whole) * 1_000_000)
    return value


def _check_transfer_abi() -> None:
    """Validate the mirrored libusb struct layout before touching a transfer."""
    pointer_size = ctypes.sizeof(ctypes.c_void_p)
    if pointer_size != 8:
        raise ScannerError(
            "Isochronous capture mirrors the 64-bit libusb ABI only; this "
            "Python interpreter is %d-bit" % (8 * pointer_size)
        )
    expected_offsets = {
        "dev_handle": 0,
        "timeout": 12,
        "status": 16,
        "length": 20,
        "actual_length": 24,
        "callback": 32,
        "user_data": 40,
        "buffer": 48,
        "num_iso_packets": 56,
        "iso_packet_desc": 60,
    }
    for field, expected in expected_offsets.items():
        actual = getattr(LibusbTransfer, field).offset
        if actual != expected:
            raise ScannerError(
                "libusb_transfer layout mismatch: %s is at offset %d, expected %d"
                % (field, actual, expected)
            )
    if ctypes.sizeof(LibusbTransfer) != 64:
        raise ScannerError(
            "libusb_transfer size is %d bytes, expected 64"
            % ctypes.sizeof(LibusbTransfer)
        )
    if ctypes.sizeof(LibusbIsoPacketDescriptor) != 12:
        raise ScannerError(
            "libusb_iso_packet_descriptor size is %d bytes, expected 12"
            % ctypes.sizeof(LibusbIsoPacketDescriptor)
        )


def _iso_packet_descriptors(
    transfer: ctypes.POINTER(LibusbTransfer), count: int
) -> ctypes.Array:
    """Return the ``iso_packet_desc[count]`` array belonging to *transfer*."""
    base = ctypes.addressof(transfer.contents) + LibusbTransfer.iso_packet_desc.offset
    array_type = LibusbIsoPacketDescriptor * count
    return array_type.from_address(base)


def _driver_hint() -> str:
    """Return platform-specific advice about USB driver / permission setup."""
    if sys.platform == "win32":
        return (
            "On Windows the scanner must be bound to WinUSB or libusbK instead "
            "of the vendor kernel-streaming driver (FilmScan.sys): use Zadig "
            "to replace the driver. WinUSB isochronous video needs Windows "
            "8.1+ and libusb >= 1.0.23 and is less mature; libusbK is the "
            "tested choice for streaming, and libusb-1.0.dll must be on PATH. "
            "Close the vendor application first."
        )
    if sys.platform == "darwin":
        return (
            "On macOS no driver replacement is needed; make sure libusb is "
            "installed (e.g. 'brew install libusb') and the scanner is not in "
            "use by another application."
        )
    return (
        "On Linux make sure the scanner's USB device node is writable "
        "(install a udev rule or run as root) and that no kernel driver is "
        "bound to the vendor-specific interface."
    )


def _usb_error(action: str, exc: usb.core.USBError) -> str:
    """Format a pyusb error together with the platform driver hints."""
    detail = str(exc).strip() or exc.__class__.__name__
    return "%s failed: %s. %s" % (action, detail, _driver_hint())


# -- OV550 stream reassembly -------------------------------------------------
def strip_segment_prefix(data: bytes) -> bytes:
    """Strip the 12-byte OV550 segment prefix from one isochronous payload.

    Every firmware segment starts with a 12-byte header whose first byte is
    :data:`ISO_SEGMENT_MAGIC` (0x0C).  Segments that do not start with the
    magic (for example image data continuing from a previous packet) are
    returned unchanged.

    Raises
    ------
    ValueError
        If the segment starts with the magic but is shorter than the header,
        which means the stream is out of sync.
    """
    if not data or data[0] != ISO_SEGMENT_MAGIC:
        return bytes(data)
    if len(data) < ISO_HEADER_SIZE:
        raise ValueError(
            "truncated OV550 segment: %d bytes, expected at least %d"
            % (len(data), ISO_HEADER_SIZE)
        )
    return bytes(data[ISO_HEADER_SIZE:])


def is_metadata_segment(data: bytes) -> bool:
    """True for the per-frame metadata segment that is not image data.

    The firmware emits, between frames, a segment carrying sensor statistics
    (gain-like repeating bytes and a fixed trailer) instead of pixels.  It is
    exactly :data:`ISO_METADATA_PAYLOAD` payload bytes after a normal header
    and always ends with :data:`ISO_METADATA_TRAILER` (verified over dozens of
    frames on hardware).  If it is left in the payload stream, every later
    frame slice starts 60 bytes further off, which rotates the image by about
    one line every 43 frames.
    """
    return (
        len(data) == ISO_HEADER_SIZE + ISO_METADATA_PAYLOAD
        and data[0] == ISO_SEGMENT_MAGIC
        and data.endswith(ISO_METADATA_TRAILER)
    )


def pop_frame(buffer: bytearray, frame_bytes: int = FRAME_BYTES) -> Optional[bytes]:
    """Remove and return one complete RAW8 frame from *buffer*, or ``None``."""
    if len(buffer) < frame_bytes:
        return None
    frame = bytes(buffer[:frame_bytes])
    del buffer[:frame_bytes]
    return frame


class FrameAssembler:
    """Turn OV550 segments into complete RAW8 frames.

    Every segment starts with a 12-byte header.  The 32-bit little-endian
    field at offset 2 is a free-running firmware timestamp **[verified on
    hardware]**: it is identical for every segment of one frame and advances
    by a constant step between frames (each timestamp group adds up to
    exactly :data:`FRAME_BYTES`).  Frames are therefore delimited by the
    timestamp instead of by fixed-size slicing, so a lost or short packet can
    no longer shift every later frame.  A frame whose payload does not add up
    to exactly one frame is dropped.

    This is pure Python/bytearray logic with no USB dependency, so it is
    covered by the offline self-test.
    """

    def __init__(self, frame_bytes: int = FRAME_BYTES) -> None:
        if frame_bytes <= 0:
            raise ValueError("frame_bytes must be positive")
        self._frame_bytes = frame_bytes
        self._buffer = bytearray()
        self._timestamp: Optional[int] = None
        self.total_payload_bytes = 0
        self.frames_assembled = 0
        self.frames_dropped = 0

    @property
    def pending_bytes(self) -> int:
        """Payload bytes buffered towards the next frame."""
        return len(self._buffer)

    @property
    def blocks_assembled(self) -> int:
        """Complete 2592x840 firmware payload blocks received since the last reset."""
        return self.total_payload_bytes // ISO_BLOCK_BYTES

    @staticmethod
    def segment_timestamp(header: bytes) -> int:
        """Frame timestamp from a segment header (32-bit LE at offset 2)."""
        return int.from_bytes(header[2:6], "little")

    def reset(self) -> None:
        """Drop buffered data and counters (the stream restarted)."""
        self._buffer.clear()
        self._timestamp = None
        self.total_payload_bytes = 0
        self.frames_assembled = 0
        self.frames_dropped = 0

    def feed(self, segment: bytes) -> List[bytes]:
        """Add one segment and return the frames it completed.

        Every isochronous packet of this firmware starts with a segment
        header, so a packet that does not is treated as a stream error (the
        caller resynchronizes) rather than guessed at: image data can start
        with the magic byte by accident.
        """
        if not segment:
            return []
        if segment[0] != ISO_SEGMENT_MAGIC:
            raise ValueError(
                "OV550 segment does not start with the header magic 0x%02X"
                % ISO_SEGMENT_MAGIC
            )
        if len(segment) < ISO_HEADER_SIZE:
            raise ValueError(
                "truncated OV550 segment: %d bytes, expected at least %d"
                % (len(segment), ISO_HEADER_SIZE)
            )
        timestamp = self.segment_timestamp(segment[:ISO_HEADER_SIZE])
        frames: List[bytes] = []
        if self._timestamp is None:
            self._timestamp = timestamp
        elif timestamp != self._timestamp:
            # A new frame began: whatever is buffered belongs to the previous
            # one and is only usable if it is exactly complete.
            frames.extend(self._take_complete_frames())
            if self._buffer:
                self.frames_dropped += 1
            self._buffer.clear()
            self._timestamp = timestamp
        payload = segment[ISO_HEADER_SIZE:]
        self._buffer.extend(payload)
        self.total_payload_bytes += len(payload)
        frames.extend(self._take_complete_frames())
        return frames

    def _take_complete_frames(self) -> List[bytes]:
        frames: List[bytes] = []
        while len(self._buffer) >= self._frame_bytes:
            frames.append(bytes(self._buffer[: self._frame_bytes]))
            del self._buffer[: self._frame_bytes]
            self.frames_assembled += 1
        return frames


def _debayer_bilinear_bggr(mosaic: np.ndarray) -> np.ndarray:
    """Bilinear-demosaic a BGGR mosaic (row 0: B G B G) into RGB uint8.

    Vectorized fallback used when OpenCV is not importable.
    """
    if mosaic.ndim != 2 or mosaic.dtype != np.uint8:
        raise ValueError("mosaic must be a 2-D uint8 array")
    image = mosaic.astype(np.float32)
    height, width = image.shape
    padded = np.pad(image, 1, mode="edge")
    up = padded[0:height, 1:width + 1]
    down = padded[2:height + 2, 1:width + 1]
    left = padded[1:height + 1, 0:width]
    right = padded[1:height + 1, 2:width + 2]
    up_left = padded[0:height, 0:width]
    up_right = padded[0:height, 2:width + 2]
    down_left = padded[2:height + 2, 0:width]
    down_right = padded[2:height + 2, 2:width + 2]

    rows = np.arange(height)[:, None]
    cols = np.arange(width)[None, :]
    is_blue = (rows % 2 == 0) & (cols % 2 == 0)
    is_red = (rows % 2 == 1) & (cols % 2 == 1)
    is_green = ~(is_blue | is_red)

    red = np.zeros_like(image)
    blue = np.zeros_like(image)
    green = image.copy()
    red[is_red] = image[is_red]
    blue[is_blue] = image[is_blue]

    # Green sites: red/blue lie along one axis, green along the other.
    green_even_row = is_green & (rows % 2 == 0)
    green_odd_row = is_green & (rows % 2 == 1)
    red[green_even_row] = 0.5 * (up[green_even_row] + down[green_even_row])
    red[green_odd_row] = 0.5 * (left[green_odd_row] + right[green_odd_row])
    blue[green_even_row] = 0.5 * (left[green_even_row] + right[green_even_row])
    blue[green_odd_row] = 0.5 * (up[green_odd_row] + down[green_odd_row])

    # Red/blue sites: green from the four axial neighbours, the other chroma
    # from the four diagonal neighbours.
    red_or_blue = is_red | is_blue
    green[red_or_blue] = 0.25 * (
        up[red_or_blue]
        + down[red_or_blue]
        + left[red_or_blue]
        + right[red_or_blue]
    )
    diagonal = 0.25 * (up_left + up_right + down_left + down_right)
    red[is_blue] = diagonal[is_blue]
    blue[is_red] = diagonal[is_red]

    rgb = np.stack((red, green, blue), axis=-1)
    return np.clip(rgb + 0.5, 0, 255).astype(np.uint8)


def raw_to_rgb(raw: bytes) -> np.ndarray:
    """Convert one RAW8 Bayer BGGR frame to ``(1678, 2592, 3)`` RGB uint8."""
    if len(raw) != FRAME_BYTES:
        raise ValueError(
            "RAW frame is %d bytes, expected %d (%dx%d RAW8)"
            % (len(raw), FRAME_BYTES, FRAME_WIDTH, FRAME_HEIGHT)
        )
    mosaic = np.frombuffer(raw, dtype=np.uint8).reshape(FRAME_HEIGHT, FRAME_WIDTH)
    try:
        import cv2
    except ImportError:
        logger.debug("OpenCV is not available; using the bilinear BGGR debayer")
        return _debayer_bilinear_bggr(mosaic)
    # OpenCV names Bayer patterns by their second row/column, so the BGGR
    # sensor pattern (row 0: B G B G) is COLOR_BayerRG2RGB to OpenCV.
    # COLOR_BayerBG2RGB would treat the mosaic as RGGB and swap red/blue.
    return cv2.cvtColor(mosaic, cv2.COLOR_BayerRG2RGB)


# -- pyusb internals and ctypes libusb binding ------------------------------
def _unwrap_pointer(value: object) -> Optional[int]:
    """Return the address held by a ctypes pointer or pyusb wrapper."""
    if value is None:
        return None
    if isinstance(value, ctypes.c_void_p):
        return value.value or None
    if isinstance(value, int):
        return value or None
    handle = getattr(value, "handle", None)
    if handle is not None and handle is not value:
        return _unwrap_pointer(handle)
    return None


def _pyusb_libusb_context(device: usb.core.Device) -> int:
    """Return the raw ``libusb_context *`` used by pyusb for *device*.

    pyusb has no public accessor, so this reaches into its internals (see the
    module docstring): current pyusb stores the pointer as
    ``device._ctx.backend.ctx``; older layouts used ``device._ctx._ctx`` or
    ``device._ctx.ctx``.
    """
    resource = getattr(device, "_ctx", None)
    if resource is None:
        raise ScannerError(
            "Cannot access the libusb context: the pyusb device has no "
            "'_ctx' attribute"
        )
    candidates = [
        getattr(resource, "_ctx", None),
        getattr(resource, "ctx", None),
    ]
    backend = getattr(resource, "backend", None)
    if backend is not None:
        candidates.extend(
            [getattr(backend, "_ctx", None), getattr(backend, "ctx", None)]
        )
    for candidate in candidates:
        context = _unwrap_pointer(candidate)
        if context:
            return context
    raise ScannerError(
        "Cannot locate the libusb context in pyusb's private attributes "
        "(_ctx/backend.ctx); is this a supported pyusb version?"
    )


def _pyusb_device_handle(device: usb.core.Device) -> int:
    """Return the raw ``libusb_device_handle *`` opened by pyusb."""
    resource = getattr(device, "_ctx", None)
    if resource is None:
        raise ScannerError(
            "Cannot access the libusb device handle: the pyusb device has no "
            "'_ctx' attribute"
        )
    managed_open = getattr(resource, "managed_open", None)
    if callable(managed_open):
        managed_open()  # opens the handle if pyusb has not done so yet
    handle = _unwrap_pointer(getattr(resource, "handle", None))
    if handle:
        return handle
    raise ScannerError(
        "Cannot locate the libusb device handle in pyusb's private attributes "
        "(_ctx.handle.handle); is the device open?"
    )


def _candidate_libusb_names() -> List[str]:
    """Platform shared-library names to try after ``find_library``."""
    if sys.platform == "win32":
        return ["libusb-1.0.dll", "usb-1.0.dll"]
    if sys.platform == "darwin":
        return ["libusb-1.0.dylib", "libusb-1.0.0.dylib"]
    return ["libusb-1.0.so.0", "libusb-1.0.so"]


def _bundled_libusb_path() -> Optional[str]:
    """Path of a libusb shipped inside a frozen application, if any.

    PyInstaller puts bundled binaries under ``sys._MEIPASS`` (``_internal``
    in a onedir build, ``Contents/Frameworks`` in a macOS ``.app``).  Neither
    pyusb nor ctypes searches that directory on its own.
    """
    if not getattr(sys, "frozen", False):
        return None
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return None
    for name in _candidate_libusb_names():
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def _usb_backend():
    """pyusb backend, pointed at a bundled libusb when there is one."""
    path = _bundled_libusb_path()
    if path is None:
        return None  # let pyusb auto-detect
    from usb.backend import libusb1

    return libusb1.get_backend(find_library=lambda _name: path)


def _pyusb_libusb_library_name(device: usb.core.Device) -> Optional[str]:
    """Return the file name of the libusb library pyusb already loaded."""
    candidates = []
    resource = getattr(device, "_ctx", None)
    backend = getattr(resource, "backend", None) if resource is not None else None
    for owner in (backend, resource):
        if owner is None:
            continue
        candidates.append(getattr(owner, "lib", None))
        candidates.append(getattr(owner, "_lib", None))
    try:
        from usb.backend import libusb1 as pyusb_libusb1
    except ImportError:  # pragma: no cover - pyusb is present if we got here
        pyusb_libusb1 = None
    if pyusb_libusb1 is not None:
        candidates.append(getattr(pyusb_libusb1, "_lib", None))
    for candidate in candidates:
        name = getattr(candidate, "_name", None)
        if isinstance(name, str) and name:
            return name
    return None


def _load_libusb_library(device: usb.core.Device) -> ctypes.CDLL:
    """Load a private handle to the libusb-1.0 shared library.

    Reuses the file pyusb has already loaded when possible, otherwise falls
    back to a libusb bundled with the application, ``ctypes.util.find_library
    ('usb-1.0')`` and the platform names.
    """
    names: List[str] = []
    bundled = _bundled_libusb_path()
    if bundled:
        names.append(bundled)
    loaded_name = _pyusb_libusb_library_name(device)
    if loaded_name:
        names.append(loaded_name)
    found = ctypes.util.find_library("usb-1.0")
    if found:
        names.append(found)
    names.extend(_candidate_libusb_names())

    attempts: List[str] = []
    seen = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        try:
            library = ctypes.CDLL(name)
        except OSError as exc:
            attempts.append("%s (%s)" % (name, exc))
            continue
        logger.debug("Loaded libusb-1.0 from %s for isochronous capture", name)
        return library
    raise ScannerError(
        "Could not load the libusb-1.0 shared library for isochronous capture: "
        "%s. %s"
        % ("; ".join(attempts) or "no candidate library found", _driver_hint())
    )


class _LibusbApi:
    """Minimal ctypes prototype set for the libusb transfer API."""

    def __init__(self, library: ctypes.CDLL) -> None:
        self.lib = library
        try:
            library.libusb_alloc_transfer.argtypes = [ctypes.c_int]
            library.libusb_alloc_transfer.restype = ctypes.POINTER(LibusbTransfer)
            library.libusb_free_transfer.argtypes = [
                ctypes.POINTER(LibusbTransfer)
            ]
            library.libusb_free_transfer.restype = None
            library.libusb_submit_transfer.argtypes = [
                ctypes.POINTER(LibusbTransfer)
            ]
            library.libusb_submit_transfer.restype = ctypes.c_int
            library.libusb_cancel_transfer.argtypes = [
                ctypes.POINTER(LibusbTransfer)
            ]
            library.libusb_cancel_transfer.restype = ctypes.c_int
            library.libusb_handle_events_timeout_completed.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(_Timeval),
                ctypes.POINTER(ctypes.c_int),
            ]
            library.libusb_handle_events_timeout_completed.restype = ctypes.c_int
        except AttributeError as exc:
            raise ScannerError(
                "The libusb-1.0 library is missing the transfer API (%s); "
                "libusb >= 1.0.9 is required" % exc
            ) from exc


class _IsoTransfer:
    """One isochronous transfer: libusb struct, data buffer and callback."""

    def __init__(
        self,
        transfer: ctypes.POINTER(LibusbTransfer),
        buffer: ctypes.Array,
        packet_size: int,
        packet_count: int,
        completed_counter: ctypes.c_int,
    ) -> None:
        self.transfer = transfer
        self.buffer = buffer
        self.packet_size = packet_size
        self.packet_count = packet_count
        self.descriptors = _iso_packet_descriptors(transfer, packet_count)
        self.completed = False
        self.submitted = False
        self._completed_counter = completed_counter
        # The callback closes over self; keeping it on self keeps the ctypes
        # trampoline alive for as long as the transfer.
        self.callback = LibusbTransferCallback(self._on_complete)
        transfer.contents.callback = self.callback

    def _on_complete(self, transfer: ctypes.POINTER(LibusbTransfer)) -> None:
        """libusb completion callback (runs inside the event handler)."""
        self.completed = True
        # libusb_handle_events_timeout_completed() returns as soon as this
        # shared counter is non-zero, instead of sleeping until the timeout.
        self._completed_counter.value += 1


class LibusbBackend(ScannerBackend):
    """Cross-platform libusb transport for the OV550/OV5620 scanner.

    Parameters
    ----------
    vendor_id, product_id:
        USB identity to look for.  Defaults to the 35mm film scanner
        (05A9:35E3).
    interface:
        Interface number claimed for control traffic.  Defaults to 0.
    control_timeout_ms:
        Timeout for bridge register control transfers, in milliseconds.
    """

    name = "libusb"

    def __init__(
        self,
        vendor_id: int = VENDOR_ID,
        product_id: int = PRODUCT_ID,
        interface: int = INTERFACE_NUMBER,
        control_timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> None:
        if not 0 <= vendor_id <= 0xFFFF or not 0 <= product_id <= 0xFFFF:
            raise ValueError("vendor_id and product_id must be 16-bit values")
        if not 0 <= interface <= 0xFF:
            raise ValueError("interface must be a USB interface number (0-255)")
        if control_timeout_ms <= 0:
            raise ValueError("control_timeout_ms must be positive")
        self._vendor_id = vendor_id
        self._product_id = product_id
        self._interface = interface
        self._control_timeout_ms = control_timeout_ms

        self._device: Optional[usb.core.Device] = None
        self._configuration: Optional[usb.core.Configuration] = None
        self._claimed_interfaces: Set[int] = set()
        self._iso_interface: Optional[int] = None
        self._iso_altsetting: Optional[int] = None
        self._iso_endpoint: Optional[usb.core.Endpoint] = None
        self._event_endpoint: Optional[usb.core.Endpoint] = None
        self._streaming = False
        self._fifo_held = False
        self._kernel_driver_detached = False

        # Isochronous capture state (ctypes libusb binding).
        self._stream_buffer = bytearray()
        # Delimits frames by the per-frame timestamp in the segment header.
        self._assembler = FrameAssembler()
        # Per-frame metadata segments (sensor statistics, not image data)
        # dropped from the payload stream; a diagnostics counter only.
        self._metadata_segments_skipped = 0
        self._iso_api: Optional[_LibusbApi] = None
        self._iso_context: Optional[int] = None
        self._iso_device_handle: Optional[int] = None
        self._iso_transfers: List[_IsoTransfer] = []
        # Set when the stream lost data; grab_frame() resynchronizes first.
        self._iso_resync_needed = False
        # Shared completion counter for libusb_handle_events_timeout_completed.
        self._iso_completed = ctypes.c_int(0)
        # Transfers libusb never handed back after cancellation.  Kept alive
        # (rather than freed) to avoid a use-after-free.
        self._orphaned_iso_transfers: List[_IsoTransfer] = []

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> None:
        """Find the scanner through libusb and claim its interface.

        Raises :class:`ScannerError` with platform-specific hints when the
        device is missing or bound to a driver libusb cannot use.
        """
        if self._device is not None:
            raise ScannerError("libusb backend is already open")

        device = self._find_device()
        try:
            configuration = self._ensure_configuration(device)
            claimed = [self._interface]
            self._detach_kernel_driver(device, self._interface)
            self._claim_interface(device, self._interface)

            iso_interface, iso_altsetting, iso_endpoint = self._find_iso_endpoint(
                configuration
            )
            if iso_interface not in claimed:
                self._claim_interface(device, iso_interface)
                claimed.append(iso_interface)

            event_endpoint = self._find_endpoint(configuration, EVENT_ENDPOINT)
            if event_endpoint is None:
                logger.debug("Interrupt IN endpoint 0x83 (events) not found")
        except usb.core.USBError as exc:
            self._reattach_kernel_driver(device)
            usb.util.dispose_resources(device)
            raise ScannerError(_usb_error("opening the scanner through libusb", exc)) from exc
        except ScannerError:
            self._reattach_kernel_driver(device)
            usb.util.dispose_resources(device)
            raise

        self._device = device
        self._configuration = configuration
        self._claimed_interfaces = set(claimed)
        self._iso_interface = iso_interface
        self._iso_altsetting = iso_altsetting
        self._iso_endpoint = iso_endpoint
        self._event_endpoint = event_endpoint
        self.event_source = "button" if event_endpoint is not None else None
        logger.info(
            "Opened %04X:%04X via libusb: interface(s) %s, isochronous IN 0x81 "
            "on interface %d alt %d (wMaxPacketSize=0x%X), event IN 0x83 %s",
            self._vendor_id,
            self._product_id,
            sorted(self._claimed_interfaces),
            iso_interface,
            iso_altsetting,
            iso_endpoint.wMaxPacketSize,
            "present" if event_endpoint is not None else "missing",
        )

    def close(self) -> None:
        """Stop streaming, release the interfaces and dispose the device.

        Safe to call more than once and safe to call when :meth:`open` failed.
        """
        device = self._device
        if device is None:
            return
        if self._streaming:
            try:
                self.stop_stream()
            except ScannerError as exc:
                logger.warning("Stopping the stream during close failed: %s", exc)
        elif self._iso_transfers:
            self._teardown_iso_pipeline(cancel=True)

        # pyusb <= 1.2 exposes release_interface(); >= 1.3 releases everything
        # through dispose_resources().
        release = getattr(device, "release_interface", None)
        if release is not None:
            for interface in sorted(self._claimed_interfaces):
                try:
                    release(interface)
                except usb.core.USBError as exc:
                    logger.debug("Releasing interface %d failed: %s", interface, exc)
        # Reattach a detached kernel driver before the device handle closes.
        self._reattach_kernel_driver(device)
        usb.util.dispose_resources(device)

        self._device = None
        self._configuration = None
        self._claimed_interfaces.clear()
        self._iso_interface = None
        self._iso_altsetting = None
        self._iso_endpoint = None
        self._event_endpoint = None
        self.event_source = None
        self._streaming = False
        self._fifo_held = False
        self._iso_resync_needed = False

    # -- bridge register access -------------------------------------------
    def write_bridge_register(self, reg: int, value: int) -> None:
        """Write one byte to an OV550 bridge register (vendor request wIndex=reg)."""
        self._require_open()
        if not 0 <= reg <= 0xFFFF:
            raise ValueError("bridge register must be a 16-bit value: %r" % (reg,))
        if not 0 <= value <= 0xFF:
            raise ValueError("bridge register value must be one byte: %r" % (value,))
        assert self._device is not None
        written = None
        for attempt in range(1, BRIDGE_ATTEMPTS + 1):
            try:
                written = self._device.ctrl_transfer(
                    BRIDGE_REQUEST_TYPE_OUT,
                    BRIDGE_REQUEST,
                    0,
                    reg,
                    bytes((value,)),
                    timeout=self._control_timeout_ms,
                )
                break
            except usb.core.USBError as exc:
                if attempt == BRIDGE_ATTEMPTS:
                    raise ScannerError(
                        _usb_error(
                            "bridge register write 0x%02X=0x%02X" % (reg, value), exc
                        )
                    ) from exc
                logger.debug(
                    "bridge register write 0x%02X=0x%02X failed (%s); retrying",
                    reg,
                    value,
                    exc,
                )
                time.sleep(BRIDGE_RETRY_DELAY)
        if written != 1:
            raise ScannerError(
                "bridge register write 0x%02X=0x%02X transferred %r bytes, expected 1"
                % (reg, value, written)
            )
        self._service_iso_during_control()

    def read_bridge_register(self, reg: int) -> int:
        """Read one byte from an OV550 bridge register."""
        self._require_open()
        if not 0 <= reg <= 0xFFFF:
            raise ValueError("bridge register must be a 16-bit value: %r" % (reg,))
        assert self._device is not None
        data = None
        for attempt in range(1, BRIDGE_ATTEMPTS + 1):
            try:
                data = self._device.ctrl_transfer(
                    BRIDGE_REQUEST_TYPE_IN,
                    BRIDGE_REQUEST,
                    0,
                    reg,
                    1,
                    timeout=self._control_timeout_ms,
                )
                break
            except usb.core.USBError as exc:
                if attempt == BRIDGE_ATTEMPTS:
                    raise ScannerError(
                        _usb_error("bridge register read 0x%02X" % reg, exc)
                    ) from exc
                logger.debug(
                    "bridge register read 0x%02X failed (%s); retrying", reg, exc
                )
                time.sleep(BRIDGE_RETRY_DELAY)
        if len(data) != 1:
            raise ScannerError(
                "bridge register read 0x%02X returned %d bytes, expected 1"
                % (reg, len(data))
            )
        self._service_iso_during_control()
        return int(data[0])

    # -- streaming ---------------------------------------------------------
    def start_stream(self) -> None:
        """Select the isochronous alternate setting that carries endpoint 0x81."""
        self._require_open()
        if self._streaming:
            logger.debug("start_stream() called while the stream is already running")
            return
        # A new stream starts on a segment boundary: drop stale partial data
        # and any transfers left over from a previous session.
        self._teardown_iso_pipeline(cancel=True)
        self._reset_stream_state()
        if self._iso_interface is None or self._iso_altsetting is None:
            raise ScannerError("No isochronous video interface was configured")
        assert self._device is not None
        try:
            self._device.set_interface_altsetting(
                interface=self._iso_interface,
                alternate_setting=self._iso_altsetting,
            )
        except usb.core.USBError as exc:
            raise ScannerError(
                _usb_error(
                    "selecting alternate setting %d on interface %d"
                    % (self._iso_altsetting, self._iso_interface),
                    exc,
                )
            ) from exc
        # Mirror the vendor driver's stream-open sequence: hold the video FIFO
        # in reset and park the GPIO pads while the sensor is configured.  The
        # FIFO is released on the first grab_frame() so no stale data leaks in.
        try:
            for reg, value in STREAM_OPEN_BRIDGE_SEQUENCE:
                self.write_bridge_register(reg, value)
        except ScannerError:
            self._streaming = False
            raise
        self._fifo_held = True
        self._streaming = True
        logger.info(
            "Started the USB stream: interface %d alternate setting %d",
            self._iso_interface,
            self._iso_altsetting,
        )

    def _release_video_fifo(self) -> None:
        """Release the video FIFO after the sensor configuration is applied."""
        if not self._fifo_held:
            return
        self.write_bridge_register(0xE0, 0x00)
        self._fifo_held = False
        logger.debug("Released the video FIFO (0xE0=0x00)")

    def stop_stream(self) -> None:
        """Cancel pending transfers and return the video interface to alt 0."""
        self._teardown_iso_pipeline(cancel=True)
        if self._device is None or not self._streaming:
            self._streaming = False
            self._fifo_held = False
            return
        assert self._iso_interface is not None
        try:
            self._device.set_interface_altsetting(
                interface=self._iso_interface, alternate_setting=0
            )
        except usb.core.USBError as exc:
            logger.warning(
                "Returning interface %d to alternate setting 0 failed: %s",
                self._iso_interface,
                exc,
            )
        self._streaming = False

    # -- event pipe --------------------------------------------------------
    def read_event(self, timeout: float = 0.0) -> Optional[bytes]:
        """Read one 4-byte button/still event packet from endpoint 0x83.

        Returns None when the endpoint is absent, the device is closed, or
        nothing arrived within *timeout* seconds.  The observed packets are
        ``82 22 05 44`` / ``8a 22 05 44`` pairs per button press; the exact
        bit semantics are not decoded yet, so callers treat any packet from
        this pipe as one button activity and debounce it.
        """
        device = self._device
        if device is None or self._event_endpoint is None:
            return None
        # libusb treats a timeout of 0 as "wait forever", so never pass 0:
        # a zero-second poll still gets the shortest finite timeout.
        timeout_ms = max(1, int(timeout * 1000))
        try:
            data = device.read(EVENT_ENDPOINT, 64, timeout=timeout_ms)
        except usb.core.USBTimeoutError:
            return None
        except usb.core.USBError as exc:
            raise ScannerError("reading the scanner event endpoint failed: %s" % exc) from exc
        return bytes(data)

    def grab_frame(self, timeout: float = 5.0) -> np.ndarray:
        """Return the next complete frame as ``(1678, 2592, 3)`` RGB uint8.

        Endpoint 0x81 is isochronous, which pyusb does not expose publicly,
        so this method drives libusb-1.0 through ctypes:

        * ``libusb_transfer`` and ``libusb_iso_packet_descriptor`` mirror the
          64-bit ABI from ``libusb.h`` (the layout is validated at run time).
        * 16 transfers of 32 packets x ``wMaxPacketSize`` bytes are kept in
          flight.  ``libusb_handle_events_timeout_completed`` reaps them and
          every completed transfer is immediately resubmitted, so capture
          continues between calls.
        * Each isochronous segment starts with a 12-byte prefix whose first
          byte is 0x0C; the prefix is stripped and the payload is appended to
          ``self._stream_buffer``.  The payload is a continuous stream of
          2592x1678 RAW8 Bayer BGGR frames, debayered to RGB.

        The ctypes layer reuses pyusb's libusb context and device handle
        through private attributes (see the module docstring): this is a
        documented dependency on pyusb internals, not a public API.

        Verified on macOS; untested on Linux and Windows (on Windows the
        vendor KS driver owns the device and must be replaced with libusbK
        through Zadig; WinUSB isochronous support needs Windows 8.1+ and
        libusb >= 1.0.23, libusbK is the tested choice).

        Parameters
        ----------
        timeout:
            Maximum time in seconds to wait for a complete frame.

        Raises
        ------
        ScannerError
            If the stream is not running, a transfer fails, or no frame
            arrives before *timeout*.
        """
        self._require_open()
        if not self._streaming:
            raise ScannerError(
                "grab_frame() requires start_stream() to have been called"
            )
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        deadline = time.monotonic() + timeout
        try:
            self._release_video_fifo()
            if self._iso_resync_needed:
                self._resync_stream("the stream lost data during register access")
            self._ensure_iso_pipeline()
            resyncs = 0
            while True:
                frame = pop_frame(self._stream_buffer)
                if frame is not None:
                    # Return the newest complete frame: while commands and
                    # processing run, more frames pile up in the buffer, and
                    # stale ones only add latency (the preview should be live).
                    while True:
                        newer = pop_frame(self._stream_buffer)
                        if newer is None:
                            break
                        frame = newer
                    return raw_to_rgb(frame)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ScannerError(
                        "Timed out after %.1f s waiting for a %dx%d RAW8 frame "
                        "(%d of %d bytes buffered). %s"
                        % (
                            timeout,
                            FRAME_WIDTH,
                            FRAME_HEIGHT,
                            len(self._stream_buffer),
                            FRAME_BYTES,
                            _driver_hint(),
                        )
                    )
                self._pump_iso_events(min(remaining, ISO_EVENT_SLICE))
                try:
                    self._process_completed_iso_transfers()
                except _StreamError as exc:
                    resyncs += 1
                    if resyncs > MAX_STREAM_RESYNCS:
                        raise ScannerError(
                            "The video stream failed %d times in a row: %s. %s"
                            % (resyncs, exc, _driver_hint())
                        ) from exc
                    self._resync_stream(str(exc))
        except BaseException:
            # Never leave a transfer submitted or a buffer allocated after
            # an exception (including KeyboardInterrupt).
            self._teardown_iso_pipeline(cancel=True)
            raise

    # -- isochronous capture ----------------------------------------------
    def _ensure_iso_pipeline(self) -> None:
        """Create, submit and track the in-flight isochronous transfers."""
        if self._iso_transfers:
            return
        device = self._device
        assert device is not None
        if self._iso_endpoint is None:
            raise ScannerError("No isochronous video endpoint was configured")
        _check_transfer_abi()
        api = _LibusbApi(_load_libusb_library(device))
        context = _pyusb_libusb_context(device)
        device_handle = _pyusb_device_handle(device)
        packet_size = int(self._iso_endpoint.wMaxPacketSize)
        if packet_size <= 0:
            raise ScannerError(
                "Isochronous endpoint 0x%02X reports wMaxPacketSize=0"
                % ISO_VIDEO_ENDPOINT
            )
        self._iso_api = api
        self._iso_context = context
        self._iso_device_handle = device_handle
        try:
            for _ in range(ISO_TRANSFERS_IN_FLIGHT):
                transfer = self._create_iso_transfer(packet_size)
                self._iso_transfers.append(transfer)
                self._submit_iso_transfer(transfer)
        except BaseException:
            self._teardown_iso_pipeline(cancel=True)
            raise
        logger.debug(
            "Isochronous capture running: %d transfers x %d packets x %d bytes",
            ISO_TRANSFERS_IN_FLIGHT,
            ISO_PACKETS_PER_TRANSFER,
            packet_size,
        )

    def _create_iso_transfer(self, packet_size: int) -> _IsoTransfer:
        """Allocate one transfer, its data buffer and packet descriptors."""
        api = self._iso_api
        device_handle = self._iso_device_handle
        if api is None or device_handle is None:
            raise ScannerError("Isochronous capture is not running")
        transfer = api.lib.libusb_alloc_transfer(ISO_PACKETS_PER_TRANSFER)
        if not transfer:
            raise ScannerError(
                "libusb_alloc_transfer(%d) failed" % ISO_PACKETS_PER_TRANSFER
            )
        try:
            buffer = (
                ctypes.c_ubyte * (packet_size * ISO_PACKETS_PER_TRANSFER)
            )()
            holder = _IsoTransfer(
                transfer,
                buffer,
                packet_size,
                ISO_PACKETS_PER_TRANSFER,
                self._iso_completed,
            )
            contents = transfer.contents
            contents.dev_handle = device_handle
            contents.flags = 0
            contents.endpoint = ISO_VIDEO_ENDPOINT
            contents.type = LIBUSB_TRANSFER_TYPE_ISOCHRONOUS
            contents.timeout = 0  # grab_frame() enforces its own deadline
            contents.status = LIBUSB_TRANSFER_COMPLETED
            contents.length = packet_size * ISO_PACKETS_PER_TRANSFER
            contents.actual_length = 0
            contents.user_data = None
            contents.buffer = ctypes.cast(
                buffer, ctypes.POINTER(ctypes.c_ubyte)
            )
            contents.num_iso_packets = ISO_PACKETS_PER_TRANSFER
            for descriptor in holder.descriptors:
                descriptor.length = packet_size
                descriptor.actual_length = 0
                descriptor.status = LIBUSB_TRANSFER_COMPLETED
        except BaseException:
            api.lib.libusb_free_transfer(transfer)
            raise
        return holder

    def _submit_iso_transfer(self, transfer: _IsoTransfer) -> None:
        """(Re)submit *transfer* and reset its per-packet results."""
        api = self._iso_api
        if api is None:
            raise ScannerError("Isochronous capture is not running")
        transfer.completed = False
        transfer.transfer.contents.status = LIBUSB_TRANSFER_COMPLETED
        transfer.transfer.contents.actual_length = 0
        for descriptor in transfer.descriptors:
            descriptor.actual_length = 0
            descriptor.status = LIBUSB_TRANSFER_COMPLETED
        result = api.lib.libusb_submit_transfer(transfer.transfer)
        if result < 0:
            raise ScannerError(
                "Submitting an isochronous transfer on endpoint 0x%02X failed: "
                "%s (%d). %s"
                % (
                    ISO_VIDEO_ENDPOINT,
                    _libusb_error_name(result),
                    result,
                    _driver_hint(),
                )
            )
        transfer.submitted = True

    def _pump_iso_events(self, timeout: float) -> None:
        """Wait up to *timeout* seconds for isochronous transfer callbacks."""
        api = self._iso_api
        context = self._iso_context
        if api is None or context is None:
            raise ScannerError("Isochronous capture is not running")
        timeval = _timeval(max(0.0, min(timeout, ISO_EVENT_SLICE)))
        self._iso_completed.value = 0
        result = api.lib.libusb_handle_events_timeout_completed(
            context, ctypes.byref(timeval), ctypes.byref(self._iso_completed)
        )
        if result < 0 and result not in (
            LIBUSB_ERROR_TIMEOUT,
            LIBUSB_ERROR_INTERRUPTED,
        ):
            raise ScannerError(
                "libusb_handle_events_timeout_completed failed: %s (%d). %s"
                % (_libusb_error_name(result), result, _driver_hint())
            )

    def _process_completed_iso_transfers(self) -> None:
        """Collect payload from completed transfers and resubmit them."""
        for transfer in list(self._iso_transfers):
            if not transfer.completed:
                continue
            self._collect_iso_payload(transfer)
            self._submit_iso_transfer(transfer)

    def _collect_iso_payload(self, transfer: _IsoTransfer) -> None:
        """Append the stripped payload of one completed transfer.

        Raises :class:`_StreamError` when the transfer or one of its packets
        failed, which means the frame data is corrupt: grab_frame() then
        resynchronizes the stream instead of trusting the bytes.
        """
        status = int(transfer.transfer.contents.status)
        if status != LIBUSB_TRANSFER_COMPLETED:
            raise _StreamError(
                "Isochronous transfer on endpoint 0x%02X failed: %s"
                % (ISO_VIDEO_ENDPOINT, _transfer_status_name(status))
            )
        for index, descriptor in enumerate(transfer.descriptors):
            packet_status = int(descriptor.status)
            if packet_status != LIBUSB_TRANSFER_COMPLETED:
                raise _StreamError(
                    "Isochronous packet %d/%d on endpoint 0x%02X failed: %s"
                    % (
                        index + 1,
                        transfer.packet_count,
                        ISO_VIDEO_ENDPOINT,
                        _transfer_status_name(packet_status),
                    )
                )
            length = int(descriptor.actual_length)
            if length <= 0:
                continue
            if length > transfer.packet_size:
                raise _StreamError(
                    "Isochronous packet %d reported %d bytes, more than "
                    "wMaxPacketSize %d"
                    % (index, length, transfer.packet_size)
                )
            offset = index * transfer.packet_size
            payload = bytes(transfer.buffer[offset:offset + length])
            if is_metadata_segment(payload):
                self._metadata_segments_skipped += 1
                continue
            try:
                assembled = self._assembler.feed(payload)
            except ValueError as exc:
                raise _StreamError("Malformed OV550 segment: %s" % exc) from exc
            for frame in assembled:
                self._stream_buffer.extend(frame)

    def _reset_stream_state(self) -> None:
        """Drop buffered stream data and restart frame delimitation."""
        self._stream_buffer.clear()
        self._assembler.reset()

    def _resync_stream(self, reason: str) -> None:
        """Restart the FIFO after data loss so frames start on a boundary.

        A frame is only a fixed-size slice of the continuous stream, so once
        bytes are lost every later slice is misaligned.  Toggling the video
        FIFO reset (``0xE0`` bit3) restarts the firmware at a frame boundary.
        """
        logger.warning("Resynchronizing the video stream: %s", reason)
        self._teardown_iso_pipeline(cancel=True)
        self._reset_stream_state()
        self._iso_resync_needed = False
        if self._device is None:
            return
        self.write_bridge_register(0xE0, 0x08)
        self.write_bridge_register(0xE0, 0x00)
        self._fifo_held = False
        self._ensure_iso_pipeline()

    def _service_iso_during_control(self) -> None:
        """Reap and resubmit completed transfers around a control transfer.

        libusb runs completed transfer callbacks inside synchronous control
        transfers.  Without resubmitting them immediately, all in-flight
        transfers would complete and leave the device without buffers, and
        the video stream would overflow.
        """
        if not self._iso_transfers or self._iso_api is None:
            return
        try:
            self._process_completed_iso_transfers()
        except _StreamError as exc:
            logger.warning("Video stream error during register access: %s", exc)
            self._reset_stream_state()
            self._iso_resync_needed = True

    def _teardown_iso_pipeline(self, cancel: bool = True) -> None:
        """Cancel, reap and free every isochronous transfer and buffer.

        A transfer still owned by libusb is never freed: if cancellation is
        not reaped within :data:`ISO_CANCEL_TIMEOUT` it is kept alive in
        ``_orphaned_iso_transfers`` (a leak is safer than a use-after-free).
        """
        transfers = self._iso_transfers
        self._iso_transfers = []
        self._reset_stream_state()
        api = self._iso_api
        try:
            if api is not None and cancel:
                try:
                    for transfer in transfers:
                        if not transfer.submitted or transfer.completed:
                            continue
                        result = api.lib.libusb_cancel_transfer(transfer.transfer)
                        if result == LIBUSB_ERROR_NOT_FOUND:
                            transfer.completed = True
                        elif result < 0:
                            logger.warning(
                                "libusb_cancel_transfer failed: %s (%d)",
                                _libusb_error_name(result),
                                result,
                            )
                    deadline = time.monotonic() + ISO_CANCEL_TIMEOUT
                    while any(
                        transfer.submitted and not transfer.completed
                        for transfer in transfers
                    ):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._pump_iso_events(min(remaining, ISO_EVENT_SLICE))
                except Exception as exc:  # never mask the original error
                    logger.warning(
                        "Cancelling isochronous transfers failed: %s", exc
                    )
            elif api is None and transfers:
                logger.error(
                    "Cannot free %d isochronous transfers without a libusb handle",
                    len(transfers),
                )
        finally:
            if api is not None:
                for transfer in transfers:
                    if transfer.submitted and not transfer.completed:
                        logger.error(
                            "Isochronous transfer could not be reaped after "
                            "cancellation; keeping it alive to avoid a "
                            "use-after-free"
                        )
                        self._orphaned_iso_transfers.append(transfer)
                    else:
                        api.lib.libusb_free_transfer(transfer.transfer)
            else:
                self._orphaned_iso_transfers.extend(transfers)
            self._iso_api = None
            self._iso_context = None
            self._iso_device_handle = None

    # -- device / interface helpers ---------------------------------------
    def _find_device(self) -> usb.core.Device:
        """Locate the scanner, translating backend errors to ScannerError."""
        try:
            device = usb.core.find(
                idVendor=self._vendor_id,
                idProduct=self._product_id,
                backend=_usb_backend(),
            )
        except usb.core.NoBackendError as exc:
            raise ScannerError(
                "pyusb could not load a libusb backend (%s). Install libusb-1.0: "
                "the libusb-1.0-0 package on Linux, 'brew install libusb' on "
                "macOS, or libusb-1.0.dll on Windows (e.g. "
                "'pip install libusb-package')." % exc
            ) from exc
        except usb.core.USBError as exc:
            raise ScannerError(_usb_error("enumerating USB devices", exc)) from exc
        if device is None:
            raise ScannerError(
                "No USB device %04X:%04X (35mm film scanner) was found. Is the "
                "scanner connected and powered? %s"
                % (self._vendor_id, self._product_id, _driver_hint())
            )
        return device

    @staticmethod
    def _ensure_configuration(device: usb.core.Device) -> usb.core.Configuration:
        """Set configuration 1, tolerating an already-configured device."""
        try:
            device.set_configuration()
        except usb.core.USBError as exc:
            # "Resource busy" means the configuration is already active
            # (another handle or the platform driver configured it); that is
            # fine as long as the active configuration can be read.
            try:
                configuration = device.get_active_configuration()
            except usb.core.USBError:
                raise exc
            logger.debug(
                "set_configuration() failed (%s); using the active configuration %d",
                exc,
                configuration.bConfigurationValue,
            )
            return configuration
        return device.get_active_configuration()

    def _detach_kernel_driver(self, device: usb.core.Device, interface: int) -> None:
        """Detach a bound kernel driver (Linux) so libusb can claim the interface.

        On macOS and Windows there is nothing to detach (the call reports
        ``NotImplementedError``).  The driver is reattached in :meth:`close`.
        """
        try:
            active = device.is_kernel_driver_active(interface)
        except (NotImplementedError, usb.core.USBError):
            return
        if not active:
            return
        try:
            device.detach_kernel_driver(interface)
        except usb.core.USBError as exc:
            raise ScannerError(
                "could not detach the kernel driver from interface %d: %s. %s"
                % (interface, exc, _driver_hint())
            ) from exc
        self._kernel_driver_detached = True
        logger.info("Detached the kernel driver from interface %d", interface)

    def _reattach_kernel_driver(self, device: usb.core.Device) -> None:
        """Give the interface back to its kernel driver after a detach."""
        if not self._kernel_driver_detached:
            return
        try:
            device.attach_kernel_driver(self._interface)
            logger.debug("Reattached the kernel driver to interface %d", self._interface)
        except (NotImplementedError, usb.core.USBError) as exc:
            logger.warning("Could not reattach the kernel driver: %s", exc)
        finally:
            self._kernel_driver_detached = False

    @staticmethod
    def _claim_interface(device: usb.core.Device, interface: int) -> None:
        """Claim *interface*, supporting both pyusb 1.2 and 1.3 APIs.

        pyusb <= 1.2 has ``Device.claim_interface``.  pyusb >= 1.3 removed it:
        interfaces are claimed implicitly when an alternate setting is
        selected (``USBContext.managed_set_interface``).
        """
        claim = getattr(device, "claim_interface", None)
        if claim is not None:
            claim(interface)
            return
        device.set_interface_altsetting(interface=interface, alternate_setting=0)

    @staticmethod
    def _find_endpoint(
        configuration: usb.core.Configuration, address: int
    ) -> Optional[usb.core.Endpoint]:
        """Return the first endpoint with *address*, or None."""
        for interface in configuration:
            for endpoint in interface:
                if endpoint.bEndpointAddress == address:
                    return endpoint
        return None

    @staticmethod
    def _find_iso_endpoint(
        configuration: usb.core.Configuration,
    ) -> Tuple[int, int, usb.core.Endpoint]:
        """Return ``(interface, alternate_setting, endpoint)`` for EP 0x81.

        The endpoint appears in every alternate setting that has bandwidth;
        the one with the largest ``wMaxPacketSize`` is the streaming setting.
        """
        best: Optional[Tuple[int, int, usb.core.Endpoint]] = None
        for interface in configuration:
            for endpoint in interface:
                if endpoint.bEndpointAddress != ISO_VIDEO_ENDPOINT:
                    continue
                if (
                    usb.util.endpoint_type(endpoint.bmAttributes)
                    != _ENDPOINT_TYPE_ISOCHRONOUS
                ):
                    continue
                if (
                    usb.util.endpoint_direction(endpoint.bEndpointAddress)
                    != usb.util.ENDPOINT_IN
                ):
                    continue
                if best is None or endpoint.wMaxPacketSize > best[2].wMaxPacketSize:
                    best = (
                        interface.bInterfaceNumber,
                        interface.bAlternateSetting,
                        endpoint,
                    )
        if best is None:
            raise ScannerError(
                "The scanner has no isochronous IN endpoint 0x81; is this "
                "really the OV550 film scanner?"
            )
        logger.debug(
            "Found isochronous IN endpoint 0x81 on interface %d alt %d "
            "(wMaxPacketSize=0x%X, bInterval=%d)",
            best[0],
            best[1],
            best[2].wMaxPacketSize,
            best[2].bInterval,
        )
        return best

    def _require_open(self) -> None:
        if self._device is None:
            raise ScannerError("libusb backend is not open; call open() first")


# ---------------------------------------------------------------------------
# Descriptor self-test: python -m filmscan.backends.libusb_backend
# ---------------------------------------------------------------------------
def _string_attribute(device: usb.core.Device, name: str) -> Optional[str]:
    """Read a string descriptor attribute, tolerating pyusb API differences."""
    value = getattr(device, name, None)
    if callable(value):  # pyusb 1.0 style methods
        value = value()
    return value if isinstance(value, str) else None


def _describe_device(device: usb.core.Device) -> List[str]:
    """Return human-readable descriptor lines for *device* (no interface claim)."""
    speed = _SPEED_NAMES.get(getattr(device, "speed", 0), "unknown")
    lines = [
        "  %04X:%04X bus %s address %s (%s speed), bcdUSB %s"
        % (
            device.idVendor,
            device.idProduct,
            getattr(device, "bus", "?"),
            getattr(device, "address", "?"),
            speed,
            getattr(device, "bcdUSB", "?"),
        )
    ]
    for attribute in ("manufacturer", "product", "serial_number"):
        try:
            value = _string_attribute(device, attribute)
        except (usb.core.USBError, ValueError, UnicodeError) as exc:
            lines.append("  %s: <unavailable: %s>" % (attribute, exc))
            continue
        if value:
            lines.append("  %s: %s" % (attribute, value))

    for configuration in device:
        lines.append(
            "  Configuration %d (bmAttributes=0x%02X, bMaxPower=%dmA):"
            % (
                configuration.bConfigurationValue,
                configuration.bmAttributes,
                configuration.bMaxPower * 2,
            )
        )
        for interface in configuration:
            lines.append(
                "    Interface %d alt %d: class 0x%02X subclass 0x%02X "
                "protocol 0x%02X"
                % (
                    interface.bInterfaceNumber,
                    interface.bAlternateSetting,
                    interface.bInterfaceClass,
                    interface.bInterfaceSubClass,
                    interface.bInterfaceProtocol,
                )
            )
            for endpoint in interface:
                transfer = _TRANSFER_TYPE_NAMES.get(
                    usb.util.endpoint_type(endpoint.bmAttributes), "?"
                )
                direction = (
                    "IN"
                    if usb.util.endpoint_direction(endpoint.bEndpointAddress)
                    == usb.util.ENDPOINT_IN
                    else "OUT"
                )
                lines.append(
                    "      Endpoint 0x%02X %s %s, wMaxPacketSize=%d, bInterval=%d"
                    % (
                        endpoint.bEndpointAddress,
                        transfer,
                        direction,
                        endpoint.wMaxPacketSize,
                        endpoint.bInterval,
                    )
                )
    return lines


def _logic_self_test() -> int:
    """Exercise segment stripping, frame assembly and debayer without hardware."""
    failures: List[str] = []

    def check(name: str, condition: bool) -> None:
        if not condition:
            failures.append(name)

    # -- libusb struct layout --------------------------------------------
    try:
        _check_transfer_abi()
    except ScannerError as exc:
        failures.append("libusb ABI: %s" % exc)

    # The flexible iso_packet_desc[] array must follow the fixed struct.
    raw = (
        ctypes.c_ubyte
        * (
            ctypes.sizeof(LibusbTransfer)
            + 4 * ctypes.sizeof(LibusbIsoPacketDescriptor)
        )
    )()
    transfer_pointer = ctypes.cast(raw, ctypes.POINTER(LibusbTransfer))
    descriptors = _iso_packet_descriptors(transfer_pointer, 4)
    descriptors[3].length = 0x1234
    start = LibusbTransfer.iso_packet_desc.offset + 3 * ctypes.sizeof(
        LibusbIsoPacketDescriptor
    )
    check(
        "iso descriptor array offset",
        int.from_bytes(bytes(raw[start:start + 4]), "little") == 0x1234,
    )

    # The completion callback must flip the per-transfer flag and bump the
    # shared counter used by libusb_handle_events_timeout_completed().
    counter = ctypes.c_int(0)
    holder = _IsoTransfer(transfer_pointer, raw, 0x400, 4, counter)
    transfer_pointer.contents.callback(transfer_pointer)
    check("completion callback", holder.completed)
    check("completion counter", counter.value == 1)

    # -- pyusb private-attribute extraction --------------------------------
    class _FakeHandle:
        def __init__(self, address: int) -> None:
            self.handle = ctypes.c_void_p(address)

    class _FakeBackend:
        def __init__(self, context: int) -> None:
            self.ctx = ctypes.c_void_p(context)

    class _FakeResource:
        def __init__(self, context: int, handle: int) -> None:
            self.backend = _FakeBackend(context)
            self.handle = _FakeHandle(handle)

    class _FakeDevice:
        def __init__(self, resource: object) -> None:
            self._ctx = resource

    fake = _FakeDevice(_FakeResource(0x5678, 0x1234))
    check("pyusb context attribute", _pyusb_libusb_context(fake) == 0x5678)
    check("pyusb handle attribute", _pyusb_device_handle(fake) == 0x1234)

    class _LegacyResource:
        _ctx = ctypes.c_void_p(0x9ABC)
        handle = ctypes.c_void_p(0xDEF0)

    legacy = _FakeDevice(_LegacyResource())
    check("legacy context attribute", _pyusb_libusb_context(legacy) == 0x9ABC)
    check("legacy handle attribute", _pyusb_device_handle(legacy) == 0xDEF0)

    class _FakeLibrary:
        _name = "libusb-1.0.so.0"

    fake._ctx.backend.lib = _FakeLibrary()
    check(
        "pyusb library name",
        _pyusb_libusb_library_name(fake) == "libusb-1.0.so.0",
    )

    # -- segment prefix handling -----------------------------------------
    prefixed = b"\x0c" + b"\x00" * 11 + b"payload"
    check("strip 12-byte prefix", strip_segment_prefix(prefixed) == b"payload")
    check(
        "keep unprefixed segment",
        strip_segment_prefix(b"continuation") == b"continuation",
    )
    check("keep empty segment", strip_segment_prefix(b"") == b"")
    try:
        strip_segment_prefix(b"\x0c\x00\x01")
    except ValueError:
        pass
    else:
        failures.append("truncated prefix must raise ValueError")

    # -- frame assembly ---------------------------------------------------
    # The 32-bit field at header offset 2 delimits frames: constant within a
    # frame, changing between frames.
    assembler = FrameAssembler()
    frames: List[bytes] = []

    def segment(payload: bytes, timestamp: int) -> bytes:
        return b"\x0c\x8c" + timestamp.to_bytes(4, "little") + b"\x00" * 6 + payload

    def feed(data: bytes, timestamp: int, chunk: int = 4096) -> None:
        for offset in range(0, len(data), chunk):
            frames.extend(assembler.feed(segment(data[offset:offset + chunk], timestamp)))

    first_frame = b"\x11\x22\x33\x44" * (FRAME_BYTES // 4)
    second_frame = b"\x55" * FRAME_BYTES
    feed(first_frame[: FRAME_BYTES - 1], 1000)
    check("no frame before the whole payload", not frames)
    feed(first_frame[FRAME_BYTES - 1 :], 1000)
    check("one frame after FRAME_BYTES", len(frames) == 1)
    check("first frame content", bool(frames) and frames[0] == first_frame)
    feed(second_frame[: FRAME_BYTES - 10], 2000)
    feed(second_frame[FRAME_BYTES - 10 :], 2000)
    check("second frame content", len(frames) == 2 and frames[1] == second_frame)
    check("frames counted", assembler.frames_assembled == 2)
    # A frame with missing bytes is dropped when the next timestamp starts.
    feed(b"\x77" * (FRAME_BYTES // 2), 3000)
    feed(b"\x00" * 16, 4000)
    check("torn frame dropped", len(frames) == 2 and assembler.frames_dropped == 1)
    assembler.reset()
    check("reset clears the buffer", assembler.pending_bytes == 0)

    # -- per-frame metadata segment --------------------------------------
    metadata = b"\x0c\x8c" + b"\x00" * 10 + b"\x07\x06\x07\x05" * 8 + b"\xa9\x8b" * 12 + b"\xff\x5a\xa5\x01"
    check("metadata segment recognized", len(metadata) == 72 and is_metadata_segment(metadata))
    check(
        "image segment is not metadata",
        not is_metadata_segment(b"\x0c\x8f" + b"\x00" * 10 + b"\xff" * 1008),
    )
    check("metadata trailer is required", not is_metadata_segment(metadata[:-1] + b"\x00"))
    check("metadata length is required", not is_metadata_segment(metadata[:64]))
    check("metadata magic is required", not is_metadata_segment(b"\x0d" + metadata[1:]))

    # -- debayer ----------------------------------------------------------
    mosaic = np.empty((8, 8), dtype=np.uint8)
    mosaic[0::2, 0::2] = 50   # B
    mosaic[0::2, 1::2] = 100  # G
    mosaic[1::2, 0::2] = 100  # G
    mosaic[1::2, 1::2] = 200  # R
    rgb = _debayer_bilinear_bggr(mosaic)
    check("debayer shape", rgb.shape == (8, 8, 3))
    check("debayer dtype", rgb.dtype == np.uint8)
    check(
        "debayer BGGR phase",
        tuple(int(value) for value in rgb[4, 4]) == (200, 100, 50),
    )

    if failures:
        print("Offline logic self-test: FAILED")
        for failure in failures:
            print("  - %s" % failure)
        return 1
    return 0


def _self_test() -> int:
    """Run offline checks, then print scanner descriptors when accessible."""
    logging.basicConfig(level=logging.WARNING)
    if _logic_self_test() != 0:
        return 1
    print("Offline logic self-test: OK")
    print(
        "libusb self-test: looking for %04X:%04X (35mm film scanner) ..."
        % (VENDOR_ID, PRODUCT_ID)
    )
    try:
        device = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
    except usb.core.NoBackendError as exc:
        print("SKIP: pyusb has no libusb backend loaded (%s)." % exc)
        print("      Install libusb-1.0 (see the module docstring); the import check still passes.")
        return 0
    except usb.core.USBError as exc:
        print("SKIP: cannot enumerate USB devices: %s" % exc)
        print("      " + _driver_hint())
        return 0

    if device is None:
        print(
            "SKIP: device not found, or not visible to libusb because another "
            "driver owns it. Is the scanner connected?"
        )
        print("      " + _driver_hint())
        return 0

    print("Device found:")
    try:
        for line in _describe_device(device):
            print(line)
    except usb.core.USBError as exc:
        print("SKIP: the device is present but its descriptors are not accessible: %s" % exc)
        print("      " + _driver_hint())
    finally:
        usb.util.dispose_resources(device)
    return 0


if __name__ == "__main__":
    sys.exit(_self_test())
