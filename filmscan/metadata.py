"""Embed and read capture metadata in PNG and JPEG files.

PNG carries the metadata as a ``tEXt`` chunk (keyword :data:`METADATA_KEY`),
JPEG as the EXIF ``ImageDescription`` tag - one ASCII JSON blob either way, so
a reader only needs to know one key.  Encoding goes through Pillow so the
metadata is written in the same pass as the pixels (no re-encode).
"""
from __future__ import annotations

import io
import json
from typing import Any, Optional

import numpy as np
from PIL import Image, PngImagePlugin

#: PNG text keyword, and the key a reader looks for.
METADATA_KEY = "filmscan"
#: EXIF tag carrying the JSON in JPEG files (ImageDescription, ASCII).
EXIF_DESCRIPTION = 0x010E
#: Bumped when the JSON layout changes.
METADATA_SCHEMA = 1


def metadata_json(metadata: dict) -> str:
    """Serialise metadata as ASCII JSON (safe for a PNG ``tEXt`` chunk)."""
    payload = dict(metadata)
    payload.setdefault("schema", METADATA_SCHEMA)
    return json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )


def _rgb(image: np.ndarray) -> np.ndarray:
    array = np.asarray(image)
    if array.dtype != np.uint8 or array.ndim != 3 or array.shape[2] != 3:
        raise ValueError(
            "image must be HxWx3 uint8 RGB, got %r" % (array.shape,)
        )
    return np.ascontiguousarray(array)


def encode_png(
    image: np.ndarray,
    metadata: Optional[dict] = None,
    compression: int = 3,
) -> bytes:
    """Encode *image* as PNG, embedding *metadata* when given."""
    info = PngImagePlugin.PngInfo()
    if metadata:
        info.add_text(METADATA_KEY, metadata_json(metadata))
    buffer = io.BytesIO()
    Image.fromarray(_rgb(image)).save(
        buffer, "PNG", compress_level=int(compression), pnginfo=info
    )
    return buffer.getvalue()


def encode_jpeg(
    image: np.ndarray,
    quality: int = 85,
    metadata: Optional[dict] = None,
) -> bytes:
    """Encode *image* as JPEG, embedding *metadata* as EXIF when given."""
    exif = None
    if metadata:
        exif = Image.Exif()
        exif[EXIF_DESCRIPTION] = metadata_json(metadata)
    buffer = io.BytesIO()
    parameters: dict = {"quality": int(quality)}
    if exif is not None:
        parameters["exif"] = exif
    Image.fromarray(_rgb(image)).save(buffer, "JPEG", **parameters)
    return buffer.getvalue()


def read_metadata(data: bytes) -> dict:
    """Read the embedded filmscan metadata back (empty when there is none)."""
    with Image.open(io.BytesIO(data)) as image:
        if image.format == "PNG":
            text = image.info.get(METADATA_KEY)
        else:
            text = image.getexif().get(EXIF_DESCRIPTION)
    if not text:
        return {}
    return json.loads(text)
