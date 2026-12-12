"""Small widget-free helpers shared by the UI toolkits.

Keeping them out of the toolkit modules means the tests that cover them
survive UI refactors.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List

import numpy as np

from filmscan.naming import plan_save

#: Level at which a channel counts as clipped, for the zebra overlay and the
#: status-bar percentage.
CLIP_LEVEL = 250
#: Diagonal stripe period of the zebra overlay, in pixels.
ZEBRA_PERIOD = 6
#: Zebra stripe color (red stands out on both slides and negatives).
ZEBRA_COLOR = (255, 0, 0)


def clipped_mask(image: np.ndarray, level: int = CLIP_LEVEL) -> np.ndarray:
    """Boolean mask of pixels whose brightest channel is at or above *level*."""
    return np.asarray(image).max(axis=2) >= int(level)


def clipped_percent(image: np.ndarray, level: int = CLIP_LEVEL) -> float:
    """Percentage of pixels that are clipped at *level*."""
    array = np.asarray(image)
    if array.size == 0:
        return 0.0
    return 100.0 * float(clipped_mask(array, level).mean())


def apply_zebra(image: np.ndarray, level: int = CLIP_LEVEL) -> np.ndarray:
    """Paint diagonal stripes over clipped pixels and return the result.

    Returns the original array untouched when nothing is clipped, else a copy
    with red stripes on the clipped areas.
    """
    array = np.asarray(image)
    mask = clipped_mask(array, level)
    if not mask.any():
        return array
    height, width = mask.shape
    rows = np.arange(height)[:, None]
    columns = np.arange(width)[None, :]
    stripes = ((rows + columns) // (ZEBRA_PERIOD // 2)) % 2 == 0
    out = array.copy()
    out[mask & stripes] = ZEBRA_COLOR
    return out


def parse_hex_byte(text: str) -> int:
    """Parse an 8-bit hex value (``F6``, ``0xf6``) and validate the range."""
    value_text = (text or "").strip().lower()
    if value_text.startswith("0x"):
        value_text = value_text[2:]
    if not value_text:
        raise ValueError("enter a hexadecimal value")
    try:
        value = int(value_text, 16)
    except ValueError as exc:
        raise ValueError("%r is not a hexadecimal value" % text) from exc
    if not 0 <= value <= 0xFF:
        raise ValueError("value 0x%X does not fit in one byte" % value)
    return value


def plan_example_names(
    folder: os.PathLike | str,
    pattern: str,
    extension: str,
    count: int,
    limit: int = 3,
) -> List[Path]:
    """Return the first ``limit`` output paths for previewing a save.

    ``plan_save`` already skips files that exist, so the examples show the
    actual names a save would produce.
    """
    if count <= 0 or limit <= 0:
        return []
    return plan_save(folder, pattern, extension, min(count, limit))
