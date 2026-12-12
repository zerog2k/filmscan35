"""Multi-exposure bracketing: planning, alignment and exposure fusion.

This module is UI-free and hardware-free apart from the register constants it
borrows from :mod:`filmscan.scanner`.  The worker and the CLI plan a bracket
with :func:`plan_bracket`, grab the frames with
:meth:`filmscan.scanner.Scanner.capture_bracket` and fuse them with
:func:`merge_exposures`.

The strategy in one sentence: keep the shutter preference (AEC first), fall
back to analog gain only when the requested +EV does not fit the usable AEC
range, never touch digital gain or the white-balance gains, and merge the
exposures with Mertens exposure fusion before the normal host-side pipeline.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from filmscan.scanner import AEC_FRAME_PERIOD_LIMIT, AEC_MAX, BracketCancelled, agc_gain

logger = logging.getLogger(__name__)

#: Frames discarded after each exposure change before the kept frame.  The
#: transport rate differs (KS enforces 0.30 s per grab), so settling is counted
#: in frames instead of wall-clock time.
DEFAULT_SETTLE_FRAMES = 3
#: Hard cap on the bracket size (memory and capture time).
MAX_BRACKET_FRAMES = 5
#: Exposure fusion methods implemented by :func:`merge_exposures`.
MERGE_METHODS = ("mertens",)
#: Requested EV step of the default profile (3 frames, +-1 EV).
DEFAULT_EV_STEP = 1.0

__all__ = [
    "BracketCancelled",
    "BracketProfile",
    "BracketStep",
    "DEFAULT_EV_STEP",
    "DEFAULT_SETTLE_FRAMES",
    "MAX_BRACKET_FRAMES",
    "MERGE_METHODS",
    "align_frames",
    "merge_exposures",
    "plan_bracket",
]


@dataclass(frozen=True)
class BracketProfile:
    """A requested bracket: number of frames, EV step and output options.

    ``offsets`` follows the usual symmetric layout around the base exposure:
    3 frames at 2 EV are ``-2, 0, +2`` and 5 frames at 1 EV are
    ``-2, -1, 0, +1, +2``.  ``explicit_offsets`` overrides that layout with an
    arbitrary ascending list (e.g. ``-1, 0, +1.5`` to spend more range on
    shadows than highlights).
    """

    frames: int = 3
    ev_step: float = DEFAULT_EV_STEP
    #: Align the source frames with ECC translation alignment before merging.
    align: bool = False
    #: Frames discarded after each exposure change.
    settle_frames: int = DEFAULT_SETTLE_FRAMES
    #: Merge method; only ``"mertens"`` exists today (HDR hook).
    method: str = "mertens"
    #: Median-filter the chroma after merging (removes colored sprites).
    despeckle: bool = False
    #: Extra frames averaged at positive-EV steps (1 = off).
    average_ev_frames: int = 1
    #: Calibrate the 0 EV base to protect highlights instead of the mean.
    #: Off by default: on a dark slide it picks a much lower exposure and the
    #: fused frame gets very dark (measured AEC 240 vs 960 for the mean).
    highlight_base: bool = False
    #: Explicit ascending EV offsets; overrides ``frames``/``ev_step``.
    explicit_offsets: Optional[Tuple[float, ...]] = None

    def __post_init__(self) -> None:
        offsets = self.explicit_offsets
        if offsets is not None:
            offsets = tuple(float(value) for value in offsets)
            if not 1 <= len(offsets) <= MAX_BRACKET_FRAMES:
                raise ValueError(
                    "a bracket needs 1 to %d offsets, got %d"
                    % (MAX_BRACKET_FRAMES, len(offsets))
                )
            if any(not math.isfinite(value) for value in offsets):
                raise ValueError("offsets must be finite, got %r" % (offsets,))
            if any(b <= a for a, b in zip(offsets, offsets[1:])):
                raise ValueError(
                    "offsets must be strictly ascending, got %r" % (offsets,)
                )
            object.__setattr__(self, "explicit_offsets", offsets)
            object.__setattr__(self, "frames", len(offsets))
        frames = int(self.frames)
        if not 1 <= frames <= MAX_BRACKET_FRAMES:
            raise ValueError(
                "bracket frames must be between 1 and %d, got %r"
                % (MAX_BRACKET_FRAMES, self.frames)
            )
        step = float(self.ev_step)
        if not math.isfinite(step) or step <= 0.0:
            raise ValueError("EV step must be a positive number, got %r" % (self.ev_step,))
        if int(self.settle_frames) < 0:
            raise ValueError(
                "settle frames must not be negative, got %r" % (self.settle_frames,)
            )
        if not 1 <= int(self.average_ev_frames) <= 4:
            raise ValueError(
                "average_ev_frames must be between 1 and 4, got %r"
                % (self.average_ev_frames,)
            )
        if self.method not in MERGE_METHODS:
            raise ValueError(
                "unknown merge method %r (available: %s)"
                % (self.method, ", ".join(MERGE_METHODS))
            )
        # Normalise numeric types so equality and metadata are predictable.
        object.__setattr__(self, "frames", frames)
        object.__setattr__(self, "ev_step", step)
        object.__setattr__(self, "settle_frames", int(self.settle_frames))
        object.__setattr__(self, "average_ev_frames", int(self.average_ev_frames))

    @property
    def offsets(self) -> Tuple[float, ...]:
        """Requested EV offsets, ascending."""
        if self.explicit_offsets is not None:
            return self.explicit_offsets
        return tuple(
            (index - self.frames // 2) * self.ev_step
            for index in range(self.frames)
        )

    @classmethod
    def from_mapping(cls, values: dict) -> "BracketProfile":
        """Build a profile from the plain dict the UI/worker protocol uses."""
        offsets = values.get("offsets")
        return cls(
            frames=int(values.get("frames", 3)),
            ev_step=float(values.get("ev_step", DEFAULT_EV_STEP)),
            align=bool(values.get("align", False)),
            settle_frames=int(
                values.get("settle_frames", DEFAULT_SETTLE_FRAMES)
            ),
            method=str(values.get("method", "mertens")),
            despeckle=bool(values.get("despeckle", False)),
            average_ev_frames=int(values.get("average_ev_frames", 1)),
            highlight_base=bool(values.get("highlight_base", False)),
            explicit_offsets=None if offsets is None else tuple(offsets),
        )


@dataclass(frozen=True)
class BracketStep:
    """One planned exposure: the request, the hardware values and the result."""

    ev: float
    aec: int
    gain: int
    achieved_ev: float


def _gain_code_for(required: float) -> int:
    """Smallest GAIN[6:0] code whose multiplier reaches *required*.

    ``agc_gain`` is not monotonic in the raw code (e.g. 95 -> 7.75x but
    96 -> 4x), so every code is scanned.  When no code reaches the request the
    strongest one is returned; 16x is the datasheet ceiling.
    """
    best_code = 0
    best_gain = agc_gain(best_code)
    for code in range(0x80):
        gain = agc_gain(code)
        if gain > best_gain:
            best_code, best_gain = code, gain
        if gain >= required:
            return code
    return best_code


def plan_bracket(
    base_aec: int,
    base_gain: int,
    profile: BracketProfile,
    *,
    aec_limit: int = AEC_FRAME_PERIOD_LIMIT,
) -> List[BracketStep]:
    """Plan the AEC/gain pairs for a bracket.

    Every step starts from the base gain, so the 0 EV step reproduces the base
    settings exactly.  Larger requests that do not fit ``aec_limit`` (the
    frame-period cap) are covered by analog gain, which is noisier but keeps
    the bracket symmetric.  Duplicate exposures (possible at very low base
    exposures) are removed with a warning.
    """
    if not isinstance(profile, BracketProfile):
        raise TypeError("profile must be a BracketProfile, got %r" % (profile,))
    base_aec = max(1, min(AEC_MAX, int(base_aec)))
    base_gain = int(base_gain) & 0x7F
    aec_limit = max(1, min(AEC_MAX, int(aec_limit)))
    base_mult = agc_gain(base_gain)

    planned: List[BracketStep] = []
    for ev in profile.offsets:
        target = int(round(base_aec * 2.0 ** ev))
        target = max(1, min(AEC_MAX, target))
        aec = min(target, aec_limit)
        gain = base_gain
        if target > aec_limit:
            # Cover the remainder with analog gain: shutter first, gain second.
            shortfall = math.log2(target / aec_limit)
            required = base_mult * 2.0 ** shortfall
            gain = _gain_code_for(required)
        achieved = math.log2(aec / base_aec) + math.log2(
            agc_gain(gain) / base_mult
        )
        planned.append(BracketStep(ev=ev, aec=aec, gain=gain, achieved_ev=achieved))

    # Remove duplicate hardware settings, keeping the step closest to 0 EV so
    # the base frame survives when possible.
    unique: dict = {}
    duplicates = 0
    for step in planned:
        key = (step.aec, step.gain)
        previous = unique.get(key)
        if previous is None:
            unique[key] = step
        else:
            duplicates += 1
            if abs(step.ev) < abs(previous.ev):
                unique[key] = step
    if duplicates:
        logger.warning(
            "bracket: removed %d duplicate exposure(s) at AEC=%d gain=%d",
            duplicates,
            base_aec,
            base_gain,
        )

    return sorted(unique.values(), key=lambda step: step.ev)


def _validated_frames(frames: Iterable[np.ndarray]) -> List[np.ndarray]:
    """Validate the merge input: 1..5 equally sized HxWx3 uint8 frames."""
    arrays = [np.asarray(frame) for frame in frames]
    if not arrays:
        raise ValueError("merge_exposures needs at least one frame")
    if len(arrays) > MAX_BRACKET_FRAMES:
        raise ValueError(
            "at most %d frames can be merged, got %d"
            % (MAX_BRACKET_FRAMES, len(arrays))
        )
    first = arrays[0]
    for frame in arrays:
        if frame.dtype != np.uint8:
            raise ValueError("bracket frames must be uint8, got %s" % frame.dtype)
        if frame.ndim != 3 or frame.shape[2] != 3:
            raise ValueError(
                "bracket frames must be HxWx3 RGB, got %r" % (frame.shape,)
            )
        if frame.shape != first.shape:
            raise ValueError(
                "bracket frames must have equal shapes, got %r and %r"
                % (first.shape, frame.shape)
            )
    return arrays


def _ecc_image(frame: np.ndarray) -> np.ndarray | None:
    """Downscaled, mean/std-normalised grayscale copy used by ECC.

    Normalising removes the exposure difference and the 1/4 scale keeps the
    iterative ECC search cheap.  A frame without texture (std ~ 0) cannot be
    aligned, so ``None`` is returned instead of a meaningless warp.
    """
    gray = (
        cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        if frame.ndim == 3
        else frame
    )
    height, width = gray.shape[:2]
    small = cv2.resize(
        gray,
        (max(1, width // 4), max(1, height // 4)),
        interpolation=cv2.INTER_AREA,
    ).astype(np.float32)
    mean = float(small.mean())
    std = float(small.std())
    if not np.isfinite(std) or std < 1e-6:
        return None
    return (small - mean) / std


def align_frames(frames: Sequence[np.ndarray]) -> List[np.ndarray]:
    """Align frames to the middle one with ECC translation estimation.

    ``AlignMTB`` is unusable in OpenCV 5.1 Python (``!fixedSize()`` in
    ``_OutputArray::release`` as soon as it actually shifts a frame), so the
    shift of every frame against the middle reference is estimated with
    ``cv2.findTransformECC(MOTION_TRANSLATION)`` on a downscaled, mean/std
    normalised grayscale copy.  The full-resolution frame is then translated
    with ``cv2.warpAffine`` and ``BORDER_REPLICATE``; the frame count, shape
    and dtype are unchanged.  A genuine ``cv2.error`` leaves that frame
    unaligned and is logged.
    """
    arrays = [np.ascontiguousarray(frame) for frame in frames]
    if len(arrays) < 2:
        return arrays

    pivot = len(arrays) // 2
    reference_full = arrays[pivot]
    try:
        reference = _ecc_image(reference_full)
    except cv2.error:
        logger.warning("ECC alignment failed on the reference frame; using unaligned frames")
        return arrays
    if reference is None:
        return arrays

    height, width = reference_full.shape[:2]
    scale_x = width / float(reference.shape[1])
    scale_y = height / float(reference.shape[0])
    criteria = (
        cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT,
        100,
        1e-6,
    )
    aligned: List[np.ndarray] = list(arrays)
    aligned[pivot] = reference_full
    for index, frame in enumerate(arrays):
        if index == pivot:
            continue
        try:
            target = _ecc_image(frame)
            if target is None:
                continue
            warp = np.eye(2, 3, dtype=np.float32)
            _, warp = cv2.findTransformECC(
                reference,
                target,
                warp,
                cv2.MOTION_TRANSLATION,
                criteria,
            )
            warp = np.asarray(warp, dtype=np.float32).copy()
            # ECC works in downscaled coordinates; translate the shift back.
            warp[0, 2] *= scale_x
            warp[1, 2] *= scale_y
            # findTransformECC returns the warp that maps the template onto
            # the input, so warp the input with its inverse.
            aligned[index] = cv2.warpAffine(
                frame,
                warp,
                (width, height),
                flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                borderMode=cv2.BORDER_REPLICATE,
            )
        except cv2.error:
            logger.warning(
                "ECC alignment failed for bracket frame %d; using it unaligned",
                index,
            )
    return aligned


def merge_exposures(
    frames: Iterable[np.ndarray],
    *,
    method: str = "mertens",
    align: bool = False,
) -> np.ndarray:
    """Fuse a bracket into one RGB uint8 frame.

    Mertens exposure fusion returns a float image whose nominal range is
    ``[0, 1]`` but can overshoot (measured ``[-0.36, 1.09]``), so the result is
    clipped before the uint8 conversion.  A single frame is returned unchanged.
    """
    if method not in MERGE_METHODS:
        raise ValueError(
            "unknown merge method %r (available: %s)"
            % (method, ", ".join(MERGE_METHODS))
        )
    arrays = _validated_frames(frames)
    if align and len(arrays) > 1:
        arrays = align_frames(arrays)
    if len(arrays) == 1:
        return arrays[0]
    merge = cv2.createMergeMertens(
        contrast_weight=1.0, saturation_weight=1.0, exposure_weight=1.0
    )
    fused = merge.process(arrays)
    return np.clip(fused * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
