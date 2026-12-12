"""Image processing recovered from the vendor config (35mm FilmScanner.cfg).

The vendor application applies, per film type:
  * a 3x3 color matrix (``[COLOR MATRIX]``),
  * auto level (``[AUTO LEVEL]``),
  * lens shading correction (from a flat field, optional),
  * JPEG encoding (``[JPEG]``, quality 85).

Polarity is part of the film type, not of the sensor: a film negative is
scanned inverted, and B&W film is also converted to monochrome.  The OV5620
only streams raw Bayer data - the mode tables in ``registers.py`` merely
retune its gains/exposure - so the vendor app did this on the host, exactly
like the matrix and the level stretch.  :data:`MODE_OUTPUT` carries those
per-mode output stages.

Coefficient scaling of the matrix is undocumented; ``matrix_scale`` is exposed
so it can be tuned against reference captures (256 = Q8 fixed point).
"""
from __future__ import annotations

import cv2
import numpy as np

from filmscan.registers import COLOR_MATRICES, FilmMode

DEFAULT_MATRIX_SCALE = 256.0

#: Host-side output stage per film type: ``(invert, monochrome)``.
#: Negatives (color and B&W) are scanned inverted; B&W is also desaturated.
#: Slide film is already positive.  If a B&W *positive* is scanned, flip the
#: ``invert`` flag for :data:`FilmMode.BW`.
MODE_OUTPUT = {
    FilmMode.NEGATIVE: (True, False),
    FilmMode.SLIDE: (False, False),
    FilmMode.BW: (True, True),
}

# Rec.601 luma weights, used for the luminance-based auto level.
_LUMA = np.array([0.299, 0.587, 0.114], dtype=np.float32)


def apply_film_output(frame: np.ndarray, mode: FilmMode) -> np.ndarray:
    """Apply the film type's polarity/monochrome stage to an RGB frame.

    This is what makes a mode switch visible without touching the sensor:
    negatives are inverted and B&W frames become monochrome (Rec.601 luma).
    """
    invert, monochrome = MODE_OUTPUT[FilmMode(mode)]
    out = frame
    if invert:
        out = 255 - out if out.dtype == np.uint8 else 255.0 - out
    if monochrome:
        if out.dtype == np.uint8:
            # OpenCV's RGB->gray uses the same Rec.601 weights, in C.
            out = cv2.cvtColor(
                cv2.cvtColor(out, cv2.COLOR_RGB2GRAY), cv2.COLOR_GRAY2RGB
            )
        else:
            gray = np.clip(out.astype(np.float32) @ _LUMA, 0.0, 255.0)
            out = np.repeat(gray.astype(out.dtype)[:, :, None], 3, axis=2)
    return out


def apply_orientation(
    frame: np.ndarray,
    mirror: bool = False,
    flip: bool = False,
    rotation: int = 0,
) -> np.ndarray:
    """Rotate clockwise (0/90/180/270), then mirror/flip the frame.

    The order is fixed so the orientation buttons compose predictably:
    rotation first, then horizontal mirror, then vertical flip, all in
    display space.  A contiguous copy is returned when anything changed.
    """
    rotation = int(rotation) % 360
    if rotation % 90:
        raise ValueError(
            "rotation must be a multiple of 90 degrees, got %r" % rotation
        )
    out = frame
    if rotation:
        out = np.rot90(out, k=(-(rotation // 90)) % 4)
    if mirror:
        out = np.flip(out, axis=1)
    if flip:
        out = np.flip(out, axis=0)
    if out is frame:
        return frame
    return np.ascontiguousarray(out)


def apply_color_matrix(frame: np.ndarray, matrix, scale: float = DEFAULT_MATRIX_SCALE) -> np.ndarray:
    """Apply a 3x3 color matrix to an RGB uint8 frame."""
    m = np.asarray(matrix, dtype=np.float32) / float(scale)
    if frame.dtype == np.uint8:
        # cv2.transform runs in C++ (SIMD, no GIL) and saturates to uint8.
        return cv2.transform(frame, m)
    out = frame.astype(np.float32) @ m.T
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


def auto_level(frame: np.ndarray, low: float = 1.0, high: float = 99.0,
               threshold: float = 4.0) -> np.ndarray:
    """Stretch luminance to 0-255 using percentiles (one gain for all channels).

    A single gain keeps the color balance; ``threshold`` suppresses the stretch
    on nearly uniform frames (e.g. an empty film gate).  The percentiles are
    estimated on a 1/16 subsample and the stretch runs in OpenCV: both are
    several times faster than the full-resolution numpy version, which matters
    because this runs for every preview frame.
    """
    sample = np.asarray(frame)[::4, ::4]
    gray = sample.astype(np.float32) @ _LUMA
    lo = float(np.percentile(gray, low))
    hi = float(np.percentile(gray, high))
    if hi - lo < threshold:
        return frame.copy()
    gain = 255.0 / (hi - lo)
    if frame.dtype == np.uint8:
        return cv2.convertScaleAbs(frame, alpha=gain, beta=-lo * gain)
    out = frame.astype(np.float32)
    return np.clip((out - lo) * gain, 0.0, 255.0).astype(np.uint8)


def lens_shading_correction(frame: np.ndarray, flat: np.ndarray,
                            strength: float = 1.0) -> np.ndarray:
    """Correct lens vignetting using a flat-field reference.

    ``flat`` is an image of a uniformly illuminated target (same shape as the
    frame, e.g. the empty, backlit film gate). Each pixel is divided by the
    normalized flat field; ``strength`` scales the correction (0 = none,
    1 = full).
    """
    if flat.shape[:2] != frame.shape[:2]:
        raise ValueError("flat field %r does not match frame %r" % (flat.shape, frame.shape))
    flat_f = flat.astype(np.float32)
    if flat_f.ndim == 3:
        flat_f = flat_f @ _LUMA
    peak = float(flat_f.max())
    if peak <= 0:
        return frame.copy()
    norm = np.maximum(flat_f / peak, 0.05)
    gain = 1.0 + (1.0 / norm - 1.0) * float(strength)
    out = frame.astype(np.float32) * gain[:, :, None]
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


def flat_field_problem(flat: np.ndarray, min_mean: float = 30.0,
                       max_variation: float = 0.35) -> str | None:
    """Return why *flat* does not look like an empty-gate flat field, or None.

    A real flat (empty, backlit gate) is bright and smooth: its large-scale
    variation is the vignetting, typically a few percent.  A slide left in the
    gate has strong large-scale contrast, and a dark frame means the lamp is
    off.  The check is deliberately coarse - it exists to stop a slide being
    stored as a flat field, not to grade the illumination.
    """
    image = np.asarray(flat)
    if image.ndim == 3:
        gray = image.astype(np.float32) @ _LUMA
    else:
        gray = image.astype(np.float32)
    mean = float(gray.mean())
    if mean < min_mean:
        return "the flat field is too dark (mean %.1f) - is the backlight on?" % mean
    variation = float(gray.std()) / max(mean, 1.0)
    if variation > max_variation:
        return (
            "the flat field looks like image content (variation %.2f) - "
            "point the scanner at the empty film gate" % variation
        )
    return None


def despeckle_chroma(frame: np.ndarray, size: int = 3) -> np.ndarray:
    """Remove isolated colored outliers by median-filtering chroma only.

    Exposure fusion can pick a noisy +EV pixel among clean neighbors at sharp
    edges, which shows up as bright colored single-pixel sprites (made worse by
    Bayer false color).  A median on the Cb/Cr planes removes them while the
    luminance plane - where detail and edges live - is left untouched.
    """
    image = np.asarray(frame)
    if image.ndim != 3 or image.shape[2] != 3:
        raise ValueError("despeckle needs HxWx3 RGB, got %r" % (image.shape,))
    size = max(3, int(size) | 1)
    ycrcb = cv2.cvtColor(image, cv2.COLOR_RGB2YCrCb)
    ycrcb[..., 1] = cv2.medianBlur(ycrcb[..., 1], size)
    ycrcb[..., 2] = cv2.medianBlur(ycrcb[..., 2], size)
    return cv2.cvtColor(ycrcb, cv2.COLOR_YCrCb2RGB)


def meter_exposure(frame: np.ndarray, subsample: int = 4) -> dict:
    """Histogram-based exposure metering of an RGB frame.

    Returns the mean, median, p95 and p99.5 grey levels and the clipped
    percentage, computed on a subsample (cheap enough for every preview
    frame).  The median is robust to small specular spots, and p99.5 is the
    brightest *real* highlight - the two values an auto-exposure loop needs.
    """
    sample = np.asarray(frame)[::subsample, ::subsample]
    if sample.ndim == 3:
        gray = sample.astype(np.float32).mean(axis=2)
    else:
        gray = sample.astype(np.float32)
    median, p95, p99_5 = np.percentile(gray, [50.0, 95.0, 99.5])
    return {
        "mean": float(gray.mean()),
        "median": float(median),
        "p95": float(p95),
        "p99_5": float(p99_5),
        # Pixels at or above 250 (the zebra/status threshold), not just 255.
        "clipped": float(100.0 * (gray >= 250).mean()),
    }


def process_frame(frame: np.ndarray, mode: FilmMode, matrix_scale: float = DEFAULT_MATRIX_SCALE,
                  do_auto_level: bool = True, flat: np.ndarray | None = None,
                  shading_strength: float = 1.0) -> np.ndarray:
    """Run the vendor-style color pipeline for a film mode."""
    mode = FilmMode(mode)
    out = frame
    if flat is not None:
        out = lens_shading_correction(out, flat, strength=shading_strength)
    out = apply_color_matrix(out, COLOR_MATRICES[mode], matrix_scale)
    out = apply_film_output(out, mode)
    if do_auto_level:
        out = auto_level(out)
    return out
