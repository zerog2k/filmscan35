"""Persistent capture queue ("filmstrip") shared by the UI and the CLI.

Captures are kept on disk so a session survives an application restart: one
lossless PNG per capture, a small JPEG thumbnail, and ``index.json`` with the
ordering and metadata.  Full images are loaded lazily with a small LRU cache,
so a long session keeps only a few frames in memory and starts instantly.

The queue lives in the platform user-data directory by default:

* macOS:   ``~/Library/Application Support/filmscan``
* Windows: ``%APPDATA%\\filmscan``
* Linux:   ``$XDG_DATA_HOME/filmscan`` (or ``~/.local/share/filmscan``)

All methods are meant to be called from one thread (the UI thread or the
CLI); images are HxWx3 RGB uint8 arrays.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union

import cv2
import numpy as np

from filmscan.metadata import encode_jpeg, encode_png

logger = logging.getLogger(__name__)

APP_NAME = "filmscan"
INDEX_NAME = "index.json"
INDEX_VERSION = 1
IMAGE_DIR = "images"
#: Detached captures wait here so a removal can be undone (outside images/,
#: so numbering never sees them).
TRASH_DIR = "trash"
#: Stale trash is swept on load; a crashed session must not leak forever.
TRASH_MAX_AGE = 24 * 60 * 60
#: Fast enough for interactive use, still much smaller than raw frames.
PNG_COMPRESSION = 3
#: Width of the stored thumbnail (the filmstrip displays it smaller).
THUMB_WIDTH = 160
THUMB_QUALITY = 80
#: Full-resolution frames kept in memory; older ones reload from disk.
MAX_CACHED_IMAGES = 8
#: Capture file names written by this module (used to reconcile numbering).
_CAPTURE_FILE = re.compile(r"capture_(\d+)\.png$")


def user_data_dir() -> Path:
    """Per-platform application data directory."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_NAME


def default_queue_dir() -> Path:
    return user_data_dir() / "captures"


def _encode_png(image: np.ndarray, metadata: Optional[dict] = None) -> bytes:
    return encode_png(image, metadata, compression=PNG_COMPRESSION)


def _decode_png(data: bytes) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("could not decode capture PNG")
    return cv2.cvtColor(image, cv2.COLOR_BGR2RGB)


def _downscale(image: np.ndarray, width: int = THUMB_WIDTH) -> np.ndarray:
    height, source_width = image.shape[:2]
    scale = min(1.0, width / float(source_width))
    size = (max(1, int(round(source_width * scale))), max(1, int(round(height * scale))))
    return cv2.resize(image, size, interpolation=cv2.INTER_AREA)


def _encode_thumbnail(image: np.ndarray) -> bytes:
    ok, buffer = cv2.imencode(
        ".jpg", cv2.cvtColor(_downscale(image), cv2.COLOR_RGB2BGR),
        [cv2.IMWRITE_JPEG_QUALITY, THUMB_QUALITY],
    )
    if not ok:
        raise ValueError("could not encode the capture thumbnail")
    return buffer.tobytes()


@dataclass
class Capture:
    """One queued frame: the processed image the user saw, plus metadata.

    ``image`` is loaded from :attr:`path` on first use, and ``thumbnail`` from
    the small JPEG next to it (falling back to downscaling the full image for
    queues written before thumbnails existed).
    """

    path: Optional[Path] = None
    thumb_path: Optional[Path] = None
    created: str = ""
    mode: str = ""
    label: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    _image: Optional[np.ndarray] = field(default=None, repr=False, compare=False)
    _thumb: Optional[np.ndarray] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.created:
            self.created = time.strftime("%Y-%m-%dT%H:%M:%S")
        if not self.label and self.mode:
            self.label = self.mode

    @property
    def image(self) -> np.ndarray:
        """The full-resolution RGB frame (read from disk when evicted)."""
        if self._image is None:
            if self.path is None:
                raise ValueError("capture has no image data")
            self._image = _decode_png(self.path.read_bytes())
        return self._image

    @property
    def thumbnail(self) -> np.ndarray:
        """The small display image (JPEG on disk; never keeps a full frame)."""
        if self._thumb is None:
            if self.thumb_path is not None and self.thumb_path.is_file():
                try:
                    data = self.thumb_path.read_bytes()
                    thumb = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                    if thumb is not None:
                        self._thumb = cv2.cvtColor(thumb, cv2.COLOR_BGR2RGB)
                except OSError as exc:
                    logger.warning("Cannot read thumbnail %s: %s", self.thumb_path, exc)
            if self._thumb is None and self.path is not None:
                # Old queue entry: derive the thumbnail without caching the
                # full frame in this object.
                self._thumb = _downscale(_decode_png(self.path.read_bytes()))
        return self._thumb


@dataclass
class RemovedCapture:
    """A capture detached from the queue, kept in trash so it can come back."""

    capture: Capture
    index: int
    trash_dir: Path


class CaptureQueue:
    """Ordered, persisted list of :class:`Capture` objects."""

    def __init__(self, directory: Union[str, Path, None] = None, load: bool = True,
                 max_cached_images: int = MAX_CACHED_IMAGES):
        self.directory = Path(directory) if directory is not None else default_queue_dir()
        self._captures: List[Capture] = []
        self._next_id = 1
        self._max_cached = max(1, int(max_cached_images))
        # Most recently used captures; their full images stay in memory.
        self._recent: List[Capture] = []
        if load:
            self.load()

    # -- persistence -------------------------------------------------------
    @property
    def index_path(self) -> Path:
        return self.directory / INDEX_NAME

    @property
    def image_dir(self) -> Path:
        return self.directory / IMAGE_DIR

    @property
    def trash_dir(self) -> Path:
        return self.directory / TRASH_DIR

    def _unique_trash_dir(self, capture: Capture) -> Path:
        """Trash subdirectory for *capture*, suffixed when its id is taken."""
        if capture.path is not None:
            match = _CAPTURE_FILE.match(capture.path.name)
            name = match.group(1) if match else capture.path.stem
        else:
            name = "capture"
        candidate = self.trash_dir / name
        suffix = 1
        while candidate.exists():
            candidate = self.trash_dir / ("%s-%d" % (name, suffix))
            suffix += 1
        return candidate

    def _sweep_trash(self) -> None:
        """Delete trash entries older than :data:`TRASH_MAX_AGE` seconds."""
        if not self.trash_dir.is_dir():
            return
        cutoff = time.time() - TRASH_MAX_AGE
        for entry in self.trash_dir.iterdir():
            try:
                if entry.stat().st_mtime >= cutoff:
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError as exc:
                logger.warning("Cannot remove stale trash %s: %s", entry, exc)

    def _image_name(self, capture_id: int) -> str:
        return "%s/capture_%04d.png" % (IMAGE_DIR, capture_id)

    def _thumb_name(self, capture_id: int) -> str:
        return "%s/capture_%04d_thumb.jpg" % (IMAGE_DIR, capture_id)

    def _touch(self, capture: Capture) -> None:
        """Mark *capture* as recently used, evicting old full images."""
        try:
            self._recent.remove(capture)
        except ValueError:
            pass
        self._recent.append(capture)
        while len(self._recent) > self._max_cached:
            self._recent.pop(0)._image = None

    def load(self) -> None:
        """Restore the queue from disk; a missing or broken index starts empty."""
        self._captures.clear()
        self._recent.clear()
        self._next_id = 1
        if self.index_path.is_file():
            try:
                index = json.loads(self.index_path.read_text(encoding="utf-8"))
                self._load_index(index)
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                logger.warning("Ignoring unusable capture index %s: %s", self.index_path, exc)
                self._captures.clear()
                self._recent.clear()
        # Never reuse an id whose image already exists (orphaned files from a
        # crash, a corrupt index, or another process using the same queue).
        self._reconcile_next_id()
        self._sweep_trash()

    def _load_index(self, index: Any) -> None:
        if not isinstance(index, dict):
            raise ValueError("index is not an object")
        version = index.get("version")
        if version not in (None, INDEX_VERSION):
            raise ValueError("unknown index version %r" % (version,))
        next_id = index.get("next_id", 1)
        if isinstance(next_id, int) and next_id >= 1:
            self._next_id = next_id
        entries = index.get("captures", [])
        if not isinstance(entries, list):
            raise ValueError("'captures' is not a list")
        image_root = self.image_dir.resolve()
        for entry in entries:
            if not isinstance(entry, dict):
                logger.warning("Dropping capture entry that is not an object: %r", entry)
                continue
            path = self._entry_path(entry.get("file"), image_root)
            if path is None:
                continue
            self._captures.append(Capture(
                path=path,
                thumb_path=self._entry_path(entry.get("thumb"), image_root),
                created=str(entry.get("created", "")),
                mode=str(entry.get("mode", "")),
                label=str(entry.get("label", "")),
                metadata=dict(entry.get("metadata") or {}),
            ))

    def _entry_path(self, name: Any, image_root: Path) -> Optional[Path]:
        """Resolve an index entry to an existing file inside the image dir."""
        if not isinstance(name, str) or not name:
            return None
        path = self.directory / name
        try:
            resolved = path.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(image_root):
            logger.warning("Dropping capture outside the queue directory: %r", name)
            return None
        if not resolved.is_file():
            logger.warning("Dropping capture with missing image %r", name)
            return None
        # Keep the unresolved path: it stays relative to ``self.directory``
        # even when the platform resolves symlinks (e.g. /var -> /private/var).
        return path

    def _reconcile_next_id(self) -> None:
        """Advance the counter past any capture file already on disk."""
        highest = 0
        if self.image_dir.is_dir():
            for path in self.image_dir.iterdir():
                match = _CAPTURE_FILE.match(path.name)
                if match:
                    highest = max(highest, int(match.group(1)))
        self._next_id = max(self._next_id, highest + 1)

    def _relative(self, path: Optional[Path]) -> Optional[str]:
        """Index representation of a queue file (relative when possible)."""
        if path is None:
            return None
        try:
            # POSIX separators keep index.json portable between Windows and
            # POSIX queues; Path accepts them on both platforms when loading.
            return path.relative_to(self.directory).as_posix()
        except ValueError:
            return path.as_posix()

    def save(self) -> None:
        """Atomically write ``index.json``."""
        self.directory.mkdir(parents=True, exist_ok=True)
        index = {
            "version": INDEX_VERSION,
            "next_id": self._next_id,
            "captures": [
                {
                    "file": self._relative(capture.path),
                    "thumb": self._relative(capture.thumb_path),
                    "created": capture.created,
                    "mode": capture.mode,
                    "label": capture.label,
                    "metadata": capture.metadata,
                }
                for capture in self._captures
            ],
        }
        tmp = self.index_path.with_name("%s.%d.tmp" % (INDEX_NAME, os.getpid()))
        tmp.write_text(json.dumps(index, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, self.index_path)

    # -- queue operations --------------------------------------------------
    def add(self, image: np.ndarray, mode: str = "", label: str = "",
            metadata: Optional[Dict[str, Any]] = None) -> Capture:
        """Append a capture, write its PNG and thumbnail, and persist the index."""
        image = np.asarray(image)
        if image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
            raise ValueError("capture must be HxWx3 uint8 RGB, got %r" % (image.shape,))
        if image.shape[0] == 0 or image.shape[1] == 0:
            raise ValueError("capture must not be empty")
        self.image_dir.mkdir(parents=True, exist_ok=True)
        while (self.directory / self._image_name(self._next_id)).exists() or \
                (self.directory / self._thumb_name(self._next_id)).exists():
            # Another process (or an orphan from a crash) owns this id.
            self._next_id += 1
        path = self.directory / self._image_name(self._next_id)
        thumb_path = self.directory / self._thumb_name(self._next_id)
        metadata = dict(metadata or {})
        path.write_bytes(_encode_png(image, metadata))
        thumb = _encode_thumbnail(image)
        thumb_path.write_bytes(thumb)
        capture = Capture(
            path=path,
            thumb_path=thumb_path,
            mode=mode,
            label=label,
            metadata=metadata,
            _image=image,
        )
        self._captures.append(capture)
        self._next_id += 1
        self._touch(capture)
        self.save()
        return capture

    def remove(self, index: int) -> Capture:
        capture = self._captures.pop(index)
        try:
            self._recent.remove(capture)
        except ValueError:
            pass
        for path in (capture.path, capture.thumb_path):
            if path is not None:
                try:
                    path.unlink()
                except OSError:
                    pass
        self.save()
        return capture

    def detach(self, index: int) -> RemovedCapture:
        """Remove a capture from the queue but keep its files in ``trash/``.

        This is the undoable counterpart of :meth:`remove`.  The move is
        transactional: if a file cannot be moved, everything already moved is
        moved back and the capture is re-inserted at its original index before
        the error is re-raised.
        """
        capture = self._captures.pop(index)
        try:
            self._recent.remove(capture)
        except ValueError:
            pass
        # The files stay on disk; restoring reloads the frame lazily.
        capture._image = None
        target = self._unique_trash_dir(capture)
        moved = []
        try:
            target.mkdir(parents=True, exist_ok=True)
            for path in (capture.path, capture.thumb_path):
                if path is None or not path.exists():
                    continue
                destination = target / path.name
                shutil.move(str(path), str(destination))
                moved.append((destination, path))
        except OSError:
            for destination, path in reversed(moved):
                try:
                    shutil.move(str(destination), str(path))
                except OSError as exc:
                    logger.error(
                        "Cannot move %s back to %s: %s", destination, path, exc
                    )
            self._captures.insert(min(index, len(self._captures)), capture)
            raise
        self.save()
        return RemovedCapture(capture=capture, index=index, trash_dir=target)

    def restore(self, removed: RemovedCapture) -> Capture:
        """Move a detached capture's files back and re-insert it in the queue."""
        capture = removed.capture
        for path in (capture.path, capture.thumb_path):
            if path is None:
                continue
            source = removed.trash_dir / path.name
            path.parent.mkdir(parents=True, exist_ok=True)
            # Raises OSError/FileNotFoundError when the trash entry is gone.
            shutil.move(str(source), str(path))
        capture._image = None
        try:
            removed.trash_dir.rmdir()
        except OSError:
            # Keep a non-empty (partially moved) directory for the sweep.
            pass
        index = max(0, min(removed.index, len(self._captures)))
        self._captures.insert(index, capture)
        self.save()
        return capture

    def discard(self, removed: RemovedCapture) -> None:
        """Delete a detached capture's trash directory (undo history eviction)."""
        try:
            shutil.rmtree(removed.trash_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "Cannot delete trash %s: %s", removed.trash_dir, exc
            )

    def move(self, index: int, new_index: int) -> None:
        capture = self._captures.pop(index)
        new_index = max(0, min(new_index, len(self._captures)))
        self._captures.insert(new_index, capture)
        self.save()

    def transform(self, index: int, func) -> Capture:
        """Apply *func* to a queued image and rewrite its files in place.

        Both encodings are produced before anything is written, so a failed
        encode leaves the entry untouched.  The thumbnail and the cached
        full image are refreshed with the new pixels.
        """
        capture = self._captures[index]
        if capture.path is None:
            raise ValueError("capture has no image data")
        image = np.ascontiguousarray(func(capture.image))
        if image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
            raise ValueError("transformed capture must be HxWx3 uint8 RGB")
        png = _encode_png(image)
        thumb = _encode_thumbnail(image)
        capture.path.write_bytes(png)
        if capture.thumb_path is not None:
            capture.thumb_path.write_bytes(thumb)
        capture._image = image
        capture._thumb = _downscale(image)
        self._touch(capture)
        self.save()
        return capture

    def clear(self) -> None:
        """Remove every capture (files included) and reset the numbering.

        The in-memory state is only reset once the files are gone, so a
        failed removal leaves a consistent queue behind.
        """
        try:
            shutil.rmtree(self.image_dir)
        except FileNotFoundError:
            pass
        try:
            shutil.rmtree(self.trash_dir)
        except FileNotFoundError:
            pass
        try:
            self.index_path.unlink()
        except FileNotFoundError:
            pass
        self._captures.clear()
        self._recent.clear()
        self._next_id = 1

    def save_images(self, folder: Union[str, Path], names: List[Union[str, Path]],
                    extension: str = ".png", quality: int = 85,
                    captures: Optional[List[Capture]] = None) -> List[Path]:
        """Write queued images to ``folder`` with the given names.

        ``names`` are full paths (from :func:`filmscan.naming.plan_save`); the
        extension decides the encoder and ``quality`` only applies to JPEG.
        A name without a suffix gets ``extension`` appended.  ``captures``
        limits the save to a subset (e.g. the selected capture); the default
        is the whole queue, in order.
        """
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        targets = list(self._captures if captures is None else captures)
        if len(names) != len(targets):
            raise ValueError(
                "expected %d output names, got %d" % (len(targets), len(names))
            )
        written: List[Path] = []
        for position, (capture, name) in enumerate(zip(targets, names)):
            path = Path(name)
            if not path.suffix:
                path = path.with_suffix("." + extension.lstrip(".").lower())
            ext = path.suffix.lower()
            image = capture.image
            if ext in (".jpg", ".jpeg"):
                data = encode_jpeg(image, int(quality), capture.metadata)
            elif ext == ".png":
                data = encode_png(
                    image, capture.metadata, compression=PNG_COMPRESSION
                )
            else:
                raise ValueError("unsupported output format %r" % ext)
            path.write_bytes(data)
            written.append(path)
            self._touch(capture)
            del image
        return written

    # -- container protocol ------------------------------------------------
    def __len__(self) -> int:
        return len(self._captures)

    def __getitem__(self, index: int) -> Capture:
        capture = self._captures[index]
        self._touch(capture)
        return capture

    def __iter__(self) -> Iterator[Capture]:
        return iter(self._captures)

    def __bool__(self) -> bool:
        return bool(self._captures)

    @property
    def directory_in_use(self) -> Path:
        return self.directory
