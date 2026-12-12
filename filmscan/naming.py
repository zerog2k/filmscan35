"""Output file naming: pattern expansion and collision-free numbering.

A pattern names one file per capture index.  Two token styles are supported:

* ``str.format`` style: ``scan_{n:03d}`` (any format spec works)
* a literal run of ``N``: ``scan_NNN`` (the run length is the zero-padding)

If the pattern has no token, ``_NNN`` is appended so a plain prefix like
``holiday`` still produces ``holiday_001``.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, List, Optional, Union

DEFAULT_PATTERN = "scan_NNN"
DEFAULT_WIDTH = 3

_RUN_OF_N = re.compile(r"N+")
_FORMAT_TOKEN = re.compile(r"\{n(?:[:!][^}]*)?\}")


def _counter_run(pattern: str) -> Optional[re.Match]:
    """The N-run that acts as the counter: the longest, then the rightmost.

    A pattern like ``NIKON_NNN`` must use the ``NNN`` run, not the N in
    ``NIKON``.
    """
    runs = list(_RUN_OF_N.finditer(pattern))
    if not runs:
        return None
    return max(runs, key=lambda match: (len(match.group(0)), match.start()))


def expand_pattern(pattern: str, index: int, width: int = DEFAULT_WIDTH) -> str:
    """Return the file stem for ``index`` (1-based) according to ``pattern``."""
    if pattern is None or not pattern.strip():
        pattern = DEFAULT_PATTERN
    if _FORMAT_TOKEN.search(pattern):
        try:
            return pattern.format(n=index)
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError("invalid filename pattern %r: %s" % (pattern, exc)) from exc
    match = _counter_run(pattern)
    if match:
        digits = str(index).zfill(max(len(match.group(0)), width))
        return pattern[: match.start()] + digits + pattern[match.end():]
    return "%s_%s" % (pattern, str(index).zfill(width))


def normalize_extension(extension: str) -> str:
    """Return a lowercase extension with a leading dot (``jpg`` -> ``.jpg``)."""
    ext = extension.strip().lower()
    if not ext:
        raise ValueError("empty file extension")
    if not ext.startswith("."):
        ext = "." + ext
    return ".jpeg" if ext == ".jpeg" else ext


def next_free_index(folder: Union[str, Path], pattern: str, extension: str,
                    start: int = 1) -> int:
    """Smallest index >= ``start`` whose file does not exist yet."""
    folder = Path(folder)
    ext = normalize_extension(extension)
    index = max(1, int(start))
    while (folder / (expand_pattern(pattern, index) + ext)).exists():
        index += 1
    return index


def plan_save(folder: Union[str, Path], pattern: str, extension: str, count: int,
              start: int = 1) -> List[Path]:
    """Paths for ``count`` files, skipping names that already exist."""
    folder = Path(folder)
    ext = normalize_extension(extension)
    index = next_free_index(folder, pattern, ext, start)
    paths: List[Path] = []
    while len(paths) < count:
        candidate = folder / (expand_pattern(pattern, index) + ext)
        if not candidate.exists():
            paths.append(candidate)
        index += 1
    return paths


def existing_files(folder: Union[str, Path], pattern: str,
                   extension: str) -> Iterable[Path]:
    """Files in ``folder`` that look like they were produced by the pattern."""
    folder = Path(folder)
    ext = normalize_extension(extension)
    prefix, suffix = _stem_parts(pattern)
    if not folder.is_dir():
        return []
    return sorted(
        path for path in folder.iterdir()
        if path.suffix.lower() == ext and path.stem.startswith(prefix) and path.stem.endswith(suffix)
    )


def _stem_parts(pattern: str) -> tuple:
    """Literal prefix and suffix around the pattern's counter token."""
    match = _counter_run(pattern) or _FORMAT_TOKEN.search(pattern)
    if match is None:
        return pattern + "_", ""
    return pattern[: match.start()], pattern[match.end():]
