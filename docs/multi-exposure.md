# Multi-exposure bracketing

Design and scope for bracketed capture with exposure fusion, aimed at 35 mm
slides and negatives that are under/over-exposed or aged.

Designed against `feature/pyside6-ui` @ `3d51620` (the Qt UI). It is a
host-side feature: the sensor keeps streaming the same RAW8 Bayer video, the
host takes several frames at different exposures and merges them.

**Decisions taken in review**

- Merge method: **Mertens exposure fusion** (`cv2.createMergeMertens`). No HDR
  radiometric merge in this scope.
- Profiles: **3 or 5 frames with a configurable EV step** (±2 EV presets).
- Artifacts: **one fused 8-bit image** in the capture queue, with bracket
  metadata. Source frames and HDR intermediates are not kept.
- UI: **Multi-exposure group in the Image tab**; the toolbar *Capture* button
  **and** the physical snap button use the profile when it is enabled.
- Base exposure: **current AEC**, or a host-side one-shot auto exposure first
  when the sensor is in continuous AE.
- When +EV exceeds the usable AEC range: **raise analog gain for the remainder**
  and record it in the metadata (shutter first, gain second).
- Alignment (ECC translation) is offered but **off by default**: the scanner
  is static, and alignment costs time and can shift pixels.

## 1. Audit: where things are today

### 1.1 Control surface

| Concern | Code | Status |
|---|---|---|
| 17-bit manual exposure | `Scanner.set_exposure` writes `0x10`, `0x04[2:0]`, `0x45[5:0]` and clears `COM8[0]` | works |
| Analog gain | `set_exposure(..., gain)` writes `GAIN 0x00[6:0]` + `0x45[7:6]`, clears `COM8[2]` | works (the `0x45` high bits are always 0: the gain argument is 7-bit) |
| Digital gain | `Scanner.set_digital_gain` (`DGCTRL 0x83[1:0]`, 1x/2x/4x) | works; not used by the bracket |
| AWB gains | `Scanner.set_white_balance` writes `0x02/0x16/0x01` and clears `COM8[1]` | works |
| AE/AGC/AWB switches | `Scanner.set_picture_modes` (COM8 bits 0-2) | works |
| AE targets | `set_ae_targets` (`AEW 0x24`, `AEB 0x25`, `COM9[7:5]`) | works, independent of the bracket |
| Read back | `Scanner.read_picture_quality()` returns AEC, gain, modes, WB, digital gain | works |
| One-shot AE | `Scanner.auto_exposure()` - host binary search of AEC with gain 0, `lo=1, hi=0x40` | works |
| Settling | `Scanner.capture_settled(settle=0.5)` discards frames for `settle` seconds | works, time-based only |
| Still trigger | `capture_still`, `trigger_still` (GPIO pulse latch) | not needed for a bracket |

### 1.2 Exposure model and limits

From `docs/protocol.md` §7 (OV5620 datasheet Table 11):

```
AEC = (0x45[5:0] << 11) | (0x10 << 3) | (0x04[2:0])     17 bits
TEX = tLINE x AEC                                       capped at one frame period
```

- The stream runs at **~3.75 fps** (one frame period ≈ 267 ms; the KS backend
  documents this and enforces a 0.30 s floor per grab).
- Therefore +EV headroom is limited by how much of the frame period the base
  exposure already uses. This is **not known** and must be measured (Phase 0).
- AEC writes preserve `0x04[7:3]` (mirror/flip) and `0x45[7:6]` (AGC high bits),
  which is already implemented and tested.

### 1.3 Frame delivery

| Path | Frame | Notes |
|---|---|---|
| libusb (`LibusbBackend.grab_frame`) | 2592x1678 RAW8, debayered to RGB uint8 | drains the buffer and returns the **newest** complete frame |
| Windows KS (`KsDirectShowBackend.grab_frame`) | 2592x1680 RGB24 | Sample Grabber; waits ≥ one frame period (0.30 s) between grabs |

The libusb "newest frame" behavior is an advantage for a bracket: after an
exposure change, one grab already skips stale buffered frames; a second grab
discards what arrived while the first was processed.

### 1.4 Capture path, threading and storage

- `ScannerThread` (`filmscan/ui/worker.py`) owns the `Scanner` and all COM
  objects on one `QThread`. GUI → worker commands go through a
  `queue.Queue`; results come back as `event`, `frame_ready` and
  `capture_done` signals.
- `ScannerThread._capture()` grabs one frame (`_grab_with_lamp`), stores it in
  `_last_raw`, processes it (`_make_payload`), discards a pending preview frame
  and emits `capture_done`.
- Preview is capped at `PREVIEW_INTERVAL = 1.0` s and uses a size-1 pending
  frame slot, so the GUI can never be starved by the burst.
- `MainWindow._on_capture_payload` turns the payload into `CaptureQueue`
  metadata and calls `Filmstrip.add_capture`.
- `CaptureQueue` (`filmscan/session.py`) accepts **HxWx3 uint8 RGB only**,
  writes `images/capture_NNNN.png` + a JPEG thumbnail + `index.json`
  (`metadata` is a free-form dict, `INDEX_VERSION` stays 1).
- `SaveDialog` supports PNG/JPEG 8-bit output only.

### 1.5 Processing order today

`ScannerThread._process`:

```
flat-field correction -> color matrix -> film polarity/mono -> auto level -> orientation
```

(`process_frame` when *Color* processing is enabled; otherwise flat-field and
polarity/mono, then orientation.)

This order matters for the bracket: **auto level is a global non-linear
stretch and must run once, after merging** - never per source frame, or the
exposure ratios are destroyed.

### 1.6 Dependencies and prior art

- `opencv-python>=4.7` is already a dependency; the venv has OpenCV 5.1 with
  `createMergeMertens` and the HDR entry points (`createAlignMTB` exists but
  is unusable from Python - see §3.3). **No new dependency.**
- Earlier exposure sweeps exist in the project's `analysis/` notes
  (`exposure_sweep.py`, `exposure_bracket.py`, `aec-*.png`, `man-*.png`). They
  were informal (0.5 s sleeps, AEC written to `0x10` only) and are useful as a
  starting point, not as calibration: a fresh locked characterization is
  Phase 0.

### 1.7 Gaps

1. No bracket planning, sequencing, merging or metadata.
2. No frame-count-based settling (`capture_settled` is time-based only).
3. No exposure/AWB lock/restore helper around a burst.
4. No way to cancel a long worker command.
5. No multi-exposure UI or CLI options.
6. No 16-bit output path (deliberately out of scope, see §5).
7. Unknown: usable AEC range, settle frames, gain/WB lock stability, timing.

## 2. Bracket strategy

### 2.1 Planning

A plan is derived from the base exposure and a profile:

```python
@dataclass(frozen=True)
class BracketStep:
    ev: float            # requested offset, e.g. -2.0
    aec: int             # 17-bit exposure actually used
    gain: int            # analog GAIN[6:0] actually used
    achieved_ev: float   # log2(aec/base_aec) + log2(gain_mult/base_gain_mult)

@dataclass(frozen=True)
class BracketProfile:
    frames: int = 3      # 3 or 5
    ev_step: float = 2.0

    @property
    def offsets(self) -> tuple[float, ...]:
        return tuple((i - self.frames // 2) * self.ev_step for i in range(self.frames))
```

Planning rules:

1. `target = round(base_aec * 2**ev)`, clamped to `[1, AEC_MAX]`, and
   `aec = min(target, aec_limit)` where `aec_limit` is the frame-period cap
   measured in Phase 0.
2. Every step starts from the base gain (`gain = base_gain`), so the 0 EV
   frame reproduces the base settings exactly.
3. If `target > aec_limit`, cover the remainder with analog gain:
   `shortfall = log2(target / aec_limit)` and pick the smallest raw code with
   `agc_gain(code) >= agc_gain(base_gain) * 2**shortfall`, capped at 16x.
   Search all 128 codes - `agc_gain` is **not monotonic** in the raw value
   (e.g. 95 -> 7.75x but 96 -> 4x). Flag `gain_fallback`.
4. `achieved_ev = log2(aec/base_aec) + log2(agc_gain(gain)/agc_gain(base_gain))`.
5. De-duplicate steps with the same `(aec, gain)` (can happen at very low base
   exposures) and warn.
6. Order by ascending EV. Order does not affect the merge, but it makes the
   metadata and progress deterministic.

`aec_limit` defaults to `AEC_FRAME_PERIOD_LIMIT` (1920), the measured
frame-period cap: brightness is identical from AEC ~1984 upward, so 1920 is
conservative. The runtime sanity check is defined as: compare consecutive
frame means after the burst; if a brighter step is not brighter by at least
~2%, warn and set `"aec_clipped": true` in the metadata. Retaking the clipped
step with gain is a Phase 4 refinement.

Base exposure selection:

- Read `COM8`, AEC, gain and the WB gains first.
- If `auto_exposure` is true, call `auto_exposure()` once. It is **not**
  side-effect free: it writes `COM8 = 0x02` (AWB auto on) at the start and its
  final `set_exposure(chosen)` always re-enables AGC. Immediately afterwards
  restore the saved WB mode/gains, lock AEC/AGC/AWB to manual, and re-read
  AEC/gain as the base. (Fixing `auto_exposure()` itself to preserve
  `COM8[1]` is optional; the bracket must not rely on it.)
- Otherwise use the current AEC and gain.
- If AEC is 0, use 1.
- Digital gain is never changed.
- When the sensor is in continuous AE, the base search can target the
  brightest highlights (`auto_exposure_highlight`: 99.5th percentile into
  205-230) instead of the mean (85-105).  The UI exposes this as *Protect
  highlights* (off by default: on a dark slide it picks a much lower base and
  the fused frame gets very dark - measured AEC 240 vs 960).

### 2.2 Capture sequence (Scanner level)

New method on `Scanner`:

```python
def capture_bracket(
    self,
    steps: Sequence[tuple[int, int]],       # (aec, gain)
    *,
    settle_frames: int = 3,
    timeout: float = 5.0,
    on_frame: Callable[[int, int, np.ndarray], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    restore: bool = True,
) -> list[np.ndarray]:
    """Grab one frame per (aec, gain), discarding settle frames after each
    exposure change. Locks AEC/AGC/AWB to manual for the burst and restores
    the previous state afterwards."""
```

Behavior:

1. Read `COM8`, AEC and gain for restore. WB gains and digital gain are not
   modified by the burst, so they need no restore.
2. Lock: `set_picture_modes(auto_exposure=False, auto_gain=False,
   auto_white_balance=False)`. The WB gains are not changed at all - clearing
   `COM8[1]` freezes whatever the sensor was using, which is exactly what the
   bracket wants.
3. For each step:
   - `if should_cancel(): raise BracketCancelled` - the worker passes
     `cancel_event.is_set() or isInterruptionRequested()`, so app shutdown
     also aborts the burst.
   - `set_exposure(aec, gain)` (this also clears AEC/AGC auto bits)
   - discard `settle_frames` frames with `backend.grab_frame(timeout)`
   - grab one frame, append, call `on_frame(index, total, frame)`
4. `finally`: restore AEC/gain (`set_exposure`) and then write the exact
   pre-bracket COM8 value, so AEC/AGC/AWB modes and the preview return to
   their pre-bracket state. Restoring is best-effort and logged on failure.

Grab calls go through a small helper that passes `allow_blank=True` when the
backend supports it (the Windows KS backend raises on all-black frames, and a
legitimate -EV frame of a dark slide can be black); libusb ignores the
argument.

`BracketCancelled` derives from `ScannerError`; the worker catches it
*before* its generic command-error handler and turns it into a status message
with no capture.

Callers that need the state from before the command (the worker and the CLI)
wrap the whole bracket - base AE pass included - in
`Scanner.preserving_picture_state()`, which snapshots AEC, gain, WB gains and
the auto mode bits and restores them afterwards (best effort, logged).

Why frame-count settling: the KS path is rate-limited to 0.30 s per grab while
libusb can return a backlog immediately, so a wall-clock settle means different
things on each transport. Settling counts **changed** frames, not grabs: the
Windows Sample Grabber repeats buffers (~1 in 3 grabs), so a raw count
under-settles there. Duplicates do not count and the loop is capped. Three new
frames is the default; on KS that is the equivalent of the 6 raw grabs that
were validated on hardware.

On Windows the exposure change also takes 3-5 grabs to appear (duplicates
included), and `auto_exposure()` skips repeated buffers for the same reason.

### 2.3 Profiles

| Preset | Offsets | Use |
|---|---|---|
| Off | - | single capture as today |
| 3 frames, ±1 EV | -1, 0, +1 | default after visual review: the mildest useful spread |
| 3 frames, ±2 EV | -2, 0, +2 | slides with blown highlights |
| 5 frames, ±1 EV | -1, -0.5, 0, +0.5, +1 | smoother fusion at a narrow width |
| 5 frames, ±2 EV | -2, -1, 0, +1, +2 | widest supported spread (dark slides) |
| 3 frames, -1 / 0 / +1.5 EV | -1, 0, +1.5 | asymmetric preset: more range for dense shadows |
| Custom | 3 or 5 frames, range 0.5-2.0 EV | experiments |

The UI exposes the preset and a *range* spin box (the outermost offset); the
per-frame `ev_step` stored in the profile is `range / (frames // 2)`. After
visual review, ±2 EV is the widest supported half-width - ±4 EV was judged
excessive - and the default step is 1.0 EV. The profile is a plain dataclass
so the CLI, the worker and the tests share it.

### 2.4 Shutter first, gain second - noise trade-offs

- Exposure time (AEC) increases signal linearly and leaves read noise fixed:
  +1 EV halves the relative read noise. Always prefer it.
- Analog gain multiplies signal and noise together: +1 EV doubles both, so the
  SNR does not improve - it only prevents clipping at the bottom of the range
  when the shutter is capped.
- Digital gain (1x/2x/4x) amplifies quantized values; it adds no information.
  **The bracket never changes digital gain.**
- The +EV frame is therefore the noisiest one; Mertens weights it mostly in
  shadows, where it still helps. The -EV frame is the cleanest and carries the
  highlights.
- Keep AWB gains fixed across the burst - changing channel gains between
  frames would shift the color of the merged result.

## 3. Merge pipeline

### 3.1 Placement

```
bracket grab (raw RGB uint8, N frames)
        |
        +-- optional ECC translation alignment
        |
        +-- Mertens exposure fusion  -> fused RGB uint8
        |
        +-- existing _process(): flat-field -> matrix -> polarity/mono
        |                        -> auto level -> orientation
        |
        +-- CaptureQueue (PNG + thumbnail + metadata)
```

Rationale:

- Fusion weights (contrast, saturation, well-exposedness) are computed on the
  source frames; the merged image is then treated exactly like one raw frame,
  so the whole existing pipeline (including the user's *Color* toggle,
  flat-field, film mode and orientation) applies unchanged.
- Auto level runs **once**, on the fused image. Running it per source frame
  would normalize each exposure to the same histogram and defeat the bracket.
- Mertens weights are symmetric around mid-grey (well-exposedness is a
  Gaussian around 0.5 and inversion maps `x` to `1-x`), so merging before the
  film polarity stage is equivalent to merging after it. This keeps the
  pipeline simple.
- Flat-field is a smooth multiplicative map shared by all frames; applying it
  after fusion is a good approximation. If real captures show vignette-
  dependent artifacts, the fallback is to apply it per frame in float before
  merging (a small extension of `lens_shading_correction`).

### 3.2 Mertens exposure fusion

```python
merge = cv2.createMergeMertens(contrast_weight=1.0,
                               saturation_weight=1.0,
                               exposure_weight=1.0)
fused = merge.process(frames)          # float32 HxWx3, nominally [0, 1]...
out = np.clip(fused * 255.0 + 0.5, 0, 255).astype(np.uint8)   # ...but clamp:
                                                             # measured [-0.36, 1.09]
```

- Inputs may be RGB; channel order does not matter for the weights.
- The output is **not** guaranteed to stay in `[0, 1]`: on full-resolution
  synthetic frames the measured range was `[-0.36, 1.09]`. Always clip before
  converting to uint8 (the code above does).
- OpenCV accepts a single input frame, but our wrapper returns it unchanged
  to skip the pyramid work.
- Default weights are a good starting point for slides. Saturation weight can
  be raised for faded slides if the hardware pass shows desaturation.
- Measured on the development Mac (OpenCV 5.1, full 2592x1678): **0.17 s for
  3 frames, 0.22 s for 5**, so the merge is not the bottleneck - the capture
  burst is.
- The fused output is already tone-mapped LDR. The existing auto level (when
  *Color* processing is on) further stretches it; this is the same behavior a
  single capture gets and stays under user control.
- Optional **despeckle** (`despeckle_chroma`, the *Despeckle* checkbox): a
  median filter on the Cb/Cr planes only.  Fusion can pick a noisy +EV pixel
  among clean neighbors at sharp edges, which shows up as bright colored
  single-pixel sprites (Bayer false color makes them worse); the median
  removes them while the luminance plane - where detail lives - is untouched.
- Feed Mertens **linear** frames. Gamma-encoding the inputs first (a proposal
  from an external pipeline spec) lifts shadows but produced a washed-out
  white haze on both the average and the dark slide in visual review.

### 3.3 Alignment

- Off by default; a checkbox in the UI and `--bracket-align` in the CLI.
- Implemented in `align_frames` with ECC translation estimation
  (`cv2.findTransformECC`, `MOTION_TRANSLATION`) on a downscaled,
  mean/std-normalised grayscale copy, then one full-resolution
  `cv2.warpAffine` per frame with `BORDER_REPLICATE`. ECC is exposure-
  invariant enough for a bracket and gives sub-pixel shifts.
- Do **not** use `cv2.AlignMTB`: in OpenCV 5.1 Python it raises
  `!fixedSize()` in `_OutputArray::release` whenever it actually has to shift
  a frame (verified), so it silently succeeds only when there is nothing to
  align.
- Warping translates the frame against the sensor-space flat field;
  acceptable because alignment is off by default.
- The static rig should rarely need it; the option exists for vibration or
  film movement.

### 3.4 Flat field and dark frames

- Flat field: existing `_flat` from `capture_flat_field`, applied after the
  merge by `_process`. Unchanged workflow.
- Dark frame: not implemented today. A proper dark frame is exposure- and
  temperature-dependent, so a bracket would need one per step. Documented as
  a Phase 4 option, not in this scope.

## 4. Output and data handling

### 4.1 What is stored

One `CaptureQueue` entry per bracket, exactly as a single capture:

- `images/capture_NNNN.png` - fused, processed, 8-bit RGB (the image the user saw).
- `images/capture_NNNN_thumb.jpg` - existing thumbnail.
- `index.json` metadata (free-form, index version unchanged):

```json
"bracket": {
  "method": "mertens",
  "frames": 3,
  "ev_offsets": [-2.0, 0.0, 2.0],
  "steps": [
    {"ev": -2.0, "aec": 32, "gain": 0, "achieved_ev": -2.0},
    {"ev": 0.0, "aec": 128, "gain": 0, "achieved_ev": 0.0},
    {"ev": 2.0, "aec": 512, "gain": 0, "achieved_ev": 2.0}
  ],
  "base_aec": 128,
  "base_gain": 0,
  "aligned": false,
  "despeckle": false,
  "aec_clipped": false,
  "settle_frames": 3,
  "duration_s": 3.4,
  "gain_fallback": false
}
```

### 4.2 Compatibility

- Single-frame capture, the filmstrip, save dialog, naming and CLI batch scan
  are untouched: bracketing is opt-in and produces the same kind of queue
  entry.
- The metadata blob is embedded in the capture PNG and in exported JPEGs, not
  just kept in `index.json` (see `docs/picture-tuning.md` §8).
- 16-bit output is **not** in scope: the queue and the save dialog are 8-bit
  by contract, and Mertens returns LDR anyway. If an HDR intermediate is ever
  wanted, it should be a sidecar (32-bit TIFF) rather than a queue format
  change.

## 5. Module layout and APIs

### 5.1 New module `filmscan/bracketing.py` (UI-free, testable)

```python
DEFAULT_SETTLE_FRAMES = 3
MAX_BRACKET_FRAMES = 5

@dataclass(frozen=True)
class BracketProfile: ...
@dataclass(frozen=True)
class BracketStep: ...

class BracketCancelled(ScannerError): ...

def plan_bracket(base_aec, base_gain, profile, *,
                 aec_limit=AEC_MAX) -> list[BracketStep]: ...

def merge_exposures(frames, *, method="mertens",
                    align=False) -> np.ndarray: ...

def align_frames(frames) -> list[np.ndarray]: ...
```

`merge_exposures` validates `1 <= len(frames) <= MAX_BRACKET_FRAMES`, equal
shapes and uint8 dtype. A one-frame input is returned unchanged (so the same
code path can serve a 1-frame profile in tests).

### 5.2 `filmscan/scanner.py`

- `capture_bracket(...)` as in §2.2.
- `BracketCancelled` lives in `bracketing.py`; `scanner.py` imports it (or the
  exception lives in `scanner.py` and `bracketing.py` imports it - decide at
  implementation time; no UI dependency either way).

### 5.3 `filmscan/ui/worker.py`

- The worker owns the profile state: a `set_bracket_profile` command (`None`
  or a dict with `frames`, `ev_step`, `align`, `settle_frames`, `method`) is
  sent whenever the UI changes it. `capture` stays the only capture command
  and `_capture()` dispatches to the bracket path when a profile is active -
  one source of truth for the toolbar button, the physical button and the
  CLI-equivalent path.
- Cancellation: `ScannerThread.request_bracket_cancel()` sets a
  `threading.Event` directly from the GUI thread (a queued command cannot be
  read while the worker is inside the burst). The bracket's `should_cancel`
  also checks `isInterruptionRequested()`, so closing the app aborts it.
- The bracket runs under `_grab_with_lamp` when preview is off, exactly like a
  single capture.
- New event: `("bracket", {"index", "total", "ev", "aec", "gain"})` for the
  status bar; existing `capture_done` carries the fused payload.
- On cancel: restore exposure/modes, emit `("status", "bracket cancelled")`,
  no `capture_done`. `BracketCancelled` is handled before the generic
  command-error branch.
- After a burst (success, cancel or error) the worker calls
  `_read_image_controls()` so the Image tab reflects the restored sensor
  state, and resets the button debounce (`_last_button`) so a button still
  held down does not immediately start a second bracket.
- `FramePayload` gains `metadata: dict = field(default_factory=dict)` so
  bracket data reaches `MainWindow._on_capture_payload` without changing the
  existing fields. The fused frame becomes `_last_raw` so orientation changes
  reprocess it correctly.

### 5.4 `filmscan/ui/controls.py`

New group in the Image tab, after *One-shot (host-side)*:

- `bracket_combo` - Off / 3 frames ±1 / 3 frames ±2 / 5 frames ±1 /
  5 frames ±2 / asymmetric -1/0/+1.5 / Custom.
- `bracket_frames` - 3 or 5 frames (custom only).
- `bracket_range` - `QDoubleSpinBox` 0.5-2.0 EV, the outermost offset
  (custom only); the profile's EV step is derived from it.
- `bracket_average` - frames averaged at each +EV step (1-4, 1 = off).
- `bracket_highlight` - *Protect highlights*: calibrate the base with the
  highlight search instead of the mean.
- `bracket_align` - `QCheckBox("Align frames")`.
- `bracket_despeckle` - `QCheckBox("Despeckle")`: median-filter the chroma of
  the fused image to remove colored sprites at sharp edges.
- A short label showing the planned offsets, e.g. `-1 / 0 / +1 EV`.
- Every control gets a tooltip; the group is disabled while disconnected
  (like the other device widgets).
- Signal `bracket_changed` so the main window can relabel the Capture button.

### 5.5 `filmscan/ui/mainwindow.py`

- Two toolbar buttons: `Capture` always takes a single frame; `Capture
  bracket` runs the Multi-exposure profile (its label becomes `Cancel
  bracket` while a burst runs, and the single button is disabled then).
- The worker keeps the profile (`set_bracket_profile`, sent at startup and on
  every change); the physical snap button performs a single capture.
- `_on_bracket_capture` sends `capture_bracket` or calls
  `worker.request_bracket_cancel()` while running.
- `bracket_changed` from the panel sends `set_bracket_profile` to the worker.
- `_on_event` handles the `bracket` progress event (status bar) and re-enables
  the buttons on completion/cancel/error.
- `_on_capture_payload` merges `payload.metadata` into the queue metadata.

### 5.6 `filmscan/cli.py`

Add to the shared capture options:

```
--bracket {3,5}          multi-exposure bracket (default: off)
--bracket-step EV        EV step (default 1.0; a 5-frame bracket spans
                         +/- 2 x step)
--bracket-align          align frames with ECC translation before merging
--bracket-settle N       frames discarded after each exposure change (default 3)
--bracket-average N      frames averaged at each +EV step (default 1 = off)
```

The CLI has no worker thread: `_capture_frame` calls `capture_bracket`,
`merge_exposures`, then the existing `_apply_processing`, so batch scan and
single capture share the code.

## 6. Threading, timing and memory

### 6.1 Threading

- One worker command owns the whole burst. The GUI thread only receives
  queued signals, so the window stays responsive.
- Preview is suspended implicitly while the burst runs (same thread). After
  it, preview resumes; the fused frame is stored as `_last_raw` so an
  orientation change reprocesses it correctly.
- The physical button is polled both in the preview loop and while idle, and
  a bracket triggered from it runs in the same worker thread. Button polling
  is paused for the duration; afterwards `_last_button` is reset so a held
  button does not register as a new press and start a second bracket.
- Closing the app during a burst sets the interruption flag, which the
  bracket checks between frames, so shutdown stays inside `CLOSE_TIMEOUT`.

### 6.2 Timing budget (capture estimated, merge measured)

| Step | libusb (measured) | Windows KS |
|---|---|---|
| Exposure write (5 SCCB ops) | 20-50 ms | 20-50 ms |
| 3 settle frames | ~1.5 s | ≥ 0.9 s (0.30 s/grab) |
| One frame | ~0.49 s (~2.1 fps) | ~0.31 s grab floor, ~2.2 unique fps |
| Per bracket frame | ~2.0 s | ~1.2 s |
| Base one-shot AE (only when the sensor is in continuous AE) | up to ~6 s | up to ~3.6 s |
| 3-frame burst | 5.8 s measured | ~4 s |
| 5-frame burst | 9.9 s measured | ~6.5 s |
| Mertens merge (13 MP) | 0.23-0.27 s measured | same (host CPU) |

Total ≈ 6-10 s per bracket, up to ~16 s when a base one-shot AE pass runs on
libusb. The UI must show progress and allow cancel; the burst aborts at the
next frame on shutdown.

### 6.3 Memory

- One raw frame: 2592x1678x3 ≈ 13 MB uint8.
- 5 source frames: ≈ 65 MB.
- Mertens works in float32 pyramids: one 2592x1678x3 float32 image is
  ≈ 52 MB. Measured peak RSS at full resolution on macOS: **≈ 0.8 GB for
  3 frames, ≈ 1.3-1.4 GB for 5** (including the source frames and Python/
  OpenCV overhead). Recommendation: cap at 5 frames, document a 2 GB free-RAM
  requirement, and release the source frames right after the merge.

## 7. Phased implementation plan

Ordered by risk: the hardware unknowns can invalidate the planning rules, so
they come first.

### Phase 0 - Hardware characterization (no product code)

Run on macOS (libusb) and Windows (KS) with a real slide and a dark slide:

| # | Experiment | Output |
|---|---|---|
| H1 | Lock gain and WB, sweep AEC (1, 2, 4, ... 0x2000), measure frame mean/std/clipping | linearity, saturation point, usable `aec_limit` |
| H2 | Set a new AEC, then record the means of the next 6 frames | settle frames needed |
| H3 | Push AEC beyond the frame-period cap | does fps drop, does brightness clip, or does the sensor wrap? |
| H4 | Lock AEC/AGC/AWB, run a 5-frame burst, read COM8/gain/WB before and after | lock holds; no drift |
| H5 | Repeat a burst with the lamp on, measure frame-mean variance | lamp stability / flicker |
| H6 | Time a real 3- and 5-frame bracket through the worker | real duration |

Record the results in `docs/hardware.md` and set `aec_limit` /
`DEFAULT_SETTLE_FRAMES` from them.

**Results (measured 2026-12-10, macOS/libusb):** cap ≈ 1984 AEC
(`AEC_FRAME_PERIOD_LIMIT = 1920`); an exposure change takes 2 frames to
settle (3 discarded is safe); COM8/gain/WB held across a burst; the lamp is
stable (0.05 level std); frame period ~0.485 s; real 3/5-frame bursts took
5.8/9.9 s. `auto_exposure` was widened from `hi=0x40` to the measured cap.
Details in `docs/hardware.md`. Still open: Windows KS and the exact cap
mechanism; a first real-slide comparison (average and dark slide) is recorded
in `docs/hardware.md`.

**Windows KS (2026-12-10):** the cap (~1984), lock stability, lamp stability
and the 1920 planning limit all reproduced. The transport repeats buffers
(~1 in 3 grabs, ~2.2 unique fps), which made raw-grab settling unsafe and
mis-converged `auto_exposure()`; both are fixed by counting changed frames.
`index.json` now uses POSIX separators. The dark slide fused monotonically and
the blank-frame guard did not fire. See `docs/hardware.md` for the numbers.

### Phase 1 - Core planning and merge (no UI)

1. `filmscan/bracketing.py`: `BracketProfile`, `BracketStep`, `plan_bracket`,
   `merge_exposures`, `align_frames`.
2. `Scanner.capture_bracket` with lock/restore, settle frames and cancel hook.
3. `FramePayload.metadata` + queue metadata round-trip.
4. Unit tests (§8).

### Phase 2 - Worker and UI

5. Worker commands, progress event, cancel event, physical-button dispatch.
6. Image tab group, Capture button relabeling, status progress.
7. pytest-qt tests for the widgets and the worker.

### Phase 3 - CLI, docs and hardware pass

8. CLI options and batch-scan support.
9. `docs/architecture.md`, `docs/protocol.md` (exposure section), README and
   `docs/ui-parity.md` updates.
10. Manual hardware pass on macOS and Windows with under/over-exposed and aged
    slides; tune Mertens weights and settle frames.

### Phase 4 - Optional later work

11. HDR intermediate sidecar (32-bit TIFF) and/or 16-bit output.
12. Per-exposure dark frames.
13. Sub-pixel ECC alignment.
14. Bracket presets per film mode.
15. Retake a clipped +EV step with gain when the AEC range is exhausted.

## 8. Test plan

All automated tests stay offscreen and hardware-free.

### 8.1 Synthetic brackets

Build a known scene (gradient + colored patches), render it at several
exposure multipliers, clip at 255 and quantize to uint8. Assert:

- `plan_bracket`: exact AEC values for a base and EV offsets; rounding;
  clamping at 1 and at `aec_limit`; gain fallback chosen only when needed;
  `achieved_ev` math; deduplication.
- `plan_bracket` with `base_gain > 0`: every step carries the base gain, the
  0 EV step has `achieved_ev == 0`, and the fallback picks the right code
  across the non-monotonic gain curve (e.g. raw 95 vs 96).
- `merge_exposures`: output is uint8 HxWx3; one frame is a passthrough;
  clipping after fusion is lower than in the brightest frame and shadow
  detail is higher than in the darkest (e.g. compare recovered gradient error
  in regions that clip in one source); `align=False` keeps the shape, and
  `align=True` also keeps it (`cut=False`).
- Input validation: empty list, mixed shapes, >5 frames, non-uint8.

### 8.2 Scanner

`FakeBackend`-based tests (extend `tests/fakes.py` to record grabs and sensor
writes):

- N steps → N frames, each preceded by `settle_frames` discarded grabs.
- `set_exposure` receives the planned AEC/gain.
- COM8/WB/AEC are restored on success, on cancel and on a grab error.
- After an AE-first bracket, the AWB mode and gains are the pre-bracket ones
  (guards against `auto_exposure()`'s `COM8 = 0x02` side effect).
- A backend that rejects all-black frames (KS-like) does not abort a
  legitimate -EV grab.
- Cancel between frames raises `BracketCancelled` and restores state;
  `should_cancel` also aborts when the thread's interruption is requested.
- Base auto exposure: `auto_exposure()` is called only when COM8[0] is set.

### 8.3 Worker

With the existing harness in `tests/test_ui_worker.py`:

- `capture_bracket` emits progress events in order, exactly one
  `capture_done`, and the payload metadata matches the plan.
- `request_bracket_cancel()` stops after the current frame; no
  `capture_done`; a status event is emitted.
- Not connected → error event, no crash.
- Physical-button path uses the bracket when a profile is active.
- A backend error mid-burst restores state and reports an error.
- `request_stop()` during a burst aborts it at the next frame and the thread
  finishes within `CLOSE_TIMEOUT`.
- A button held through a burst does not start a second one.
- The fused frame becomes `_last_raw`: an orientation change afterwards
  reprocesses the fused image, not a source frame.

### 8.4 Widgets

`tests/test_ui_controls.py`:

- Preset combo → `bracket_profile()` values; custom EV step; tooltips exist.
- `bracket_changed` fires; controls are disabled when disconnected.
- Main window: Capture label changes; a bracket progress event updates the
  status bar; cancel calls the worker method.

### 8.5 Session

- Metadata with a `bracket` dict survives `add`/`load` unchanged.
- A pre-bracket `index.json` still loads (no index version bump).

### 8.6 Manual hardware pass

Under-exposed slide, over-exposed slide, aged/faded slide, negative strip:

- fused vs best single exposure: recover highlights and shadows without
  ghosting or color shift;
- time per bracket and memory;
- physical button and toolbar button produce identical results;
- cancel mid-burst returns the preview to its pre-bracket exposure.

## 9. Open questions and edge cases

**Hardware (must be answered in Phase 0)**

1. What is the real AEC range before `TEX` hits the frame-period cap? Does
   exceeding it lower fps, clip, or wrap?
   **Measured:** cap ≈ 1984 AEC; brightness plateaus with no fps change.
   Usable limit set to 1920.
2. How many frames after an AEC write are stable? Is the existing 0.5 s
   enough, or is 3 frames too few/many?
   **Measured:** 2 frames of latency on macOS; 3-5 grabs on Windows (with
   repeated buffers). Settling now counts changed frames, default 3.
3. Does locking COM8 bits 0-2 actually stop AEC/AGC/AWB, or does the vendor
   driver re-enable anything while streaming?
   **Measured (macOS libusb):** COM8, gain and WB gains stayed locked across
   a burst. The Windows KS driver still needs the same check.
4. Are the AWB gains and the `0x89[5]` AWB enable preserved across the burst?
   **Partially measured:** RED/GREEN/BLUE unchanged; `0x89[5]` not yet checked.
5. Is the response linear enough that ±2 EV means ±2 EV in pixel values? (For
   Mertens it only affects the weights; for any future HDR path it matters.)
   **Partially measured:** linear until clipping (mean 37→71→125→174 at AEC
   128→256→512→1024); the exact EV-per-AEC still needs a controlled target.
6. Does the backlight flicker or warm up across a 5-frame burst?
   **Measured:** stable over 10 frames (mean spread 0.2 levels, std 0.05).
7. Do exposure changes alter frame geometry or Bayer phase? (Expected: no.)
8. Does the +EV frame at long exposure introduce rolling-shutter banding with
   the backlight?

**Software/UX**

9. Should the bracket profile be persisted per film mode in the queue/config,
   or only for the session? (Proposal: session only, like the save dialog.)
10. Should a bracket also update the Image tab sliders to the last exposure,
    or always restore the pre-bracket values? (Proposal: restore.)
11. How should the filmstrip label the fused capture - `negative` as today, or
    `negative (bracket 3)`? (Proposal: keep `mode`, show bracket info in the
    tooltip/status.)
12. What is acceptable memory on the target machines? (Measured: ~0.8 GB peak
    for 3 frames, ~1.3-1.4 GB for 5; cap at 5 and document 2 GB free RAM.)
13. PNG encoding of the fused 13 MP image happens on the GUI thread inside
    `CaptureQueue.add`; if it stutters, lower `PNG_COMPRESSION` or move the
    queue write off-thread in a later phase.
14. Is `auto_exposure`'s hardcoded `[1, 0x40]` search range enough for dark
    slides? A dark frame converges at `hi` and skews the whole bracket.
    **Resolved:** no - the range was widened to the measured cap; `0x40` is
    far below the sensor's usable exposure.
15. During a burst, should a physical button press cancel the bracket or be
    ignored? (Proposal: ignored, with the debounce reset afterwards.)

## 10. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| +EV is impossible at the frame-period cap | bracket is asymmetric, shadows not recovered | gain fallback (decided) + Phase 0 cap measurement |
| Too few settle frames | +EV frame is actually the old exposure | frame-count settle (3), Phase 0 H2, mean sanity check |
| AEC/AWB auto re-asserts | exposure drifts inside the burst | lock COM8, verify with H4, restore in `finally` |
| Mertens desaturates or flattens aged slides | color fidelity | fixed WB, saturation weight tuning, compare on real slides |
| 5-frame memory peak | ~1 GB transient | cap 5, release sources, measure |
| KS 0.30 s/grab | 5-frame bracket ≥ 6 s | progress + cancel; settle tuning |
| Fusion ghosts if the film moves | double edges | ECC alignment option; static rig makes it unlikely |
| GUI stutter from PNG encode | brief freeze after the burst | acceptable now; off-thread later |
| Auto-level after merge double-stretches | washed-out result | existing *Color* toggle; tune weights on hardware |

## 11. Out of scope

- Radiometric HDR merge and tone mapping (hook left in `merge_exposures`).
- 16-bit queue/save output and HDR sidecars.
- Dark-frame capture and per-exposure calibration.
- Changes to the scanner backends or the USB protocol.
- Automatic per-film-mode bracket presets.

## 12. Independent pipeline proposal - what we adopt

An external agent proposed a fuller RAW pipeline (sensor setup, pre-fusion
processing, Mertens gamma input, 16-bit output). Comparison with this design:

| Proposal | Where we stand | Decision |
|---|---|---|
| Lock AEC/AGC/AWB; vary integration time | The burst locks all three and plans shutter first | **Already done** |
| Lock analog gain at 1x | We hold the base gain and raise it only when the measured frame-period cap is hit; the dark-slide base was already at the cap | **Mostly adopted**: 1x is the normal case, the gain fallback stays. A "clamp instead of gain" toggle is cheap later |
| Asymmetric spread (-1 / 0 / +1.5 EV) | Profiles are symmetric by default; explicit offsets are supported | **Implemented**: `explicit_offsets` with a -1/0/+1.5 preset (default stays symmetric) |
| Base exposure calibrated to a 210-230 highlight, not a mean | One-shot AE targets the frame mean 85-105; a highlight search now exists | **Implemented as an option**: `highlight_base` (*Protect highlights*, off by default after a dark-slide test showed a much darker base) |
| Average 2-4 frames at the +EV step | Not implemented | **Implemented**: `average_ev_frames` (1-4) in the profile, UI and CLI |
| Black-level subtraction / dark frame | Already listed as Phase 4 | **Deferred** (unchanged roadmap) |
| Bayer-domain flat field before debayer | Flat field is applied after fusion in RGB; the backend debayers internally | **Technically better, architectural**: needs a raw-Bayer path. Separate backend project |
| 16-bit debayer | `raw_to_rgb` debayers uint8 | **Small quality win**, but it changes every capture. Evaluate separately in the backend |
| Linear-space white balance from an empty-gate reference | We only lock the sensor's AWB gains | **Deferred**: host-side WB calibration is a separate feature |
| Gamma 1/2.2 before Mertens | Not implemented | **Rejected after visual review**: it lifts shadows (p5 0→55 average, 30→84 dark) but adds a white haze; the linear input looked better on both slides. Mertens stays on linear frames |
| 16-bit fused output | Queue and save dialog are 8-bit | **Out of scope** until 16-bit output exists |

What we already implement from the proposal: Mertens fusion, manual
AEC/AGC/AWB lock, shutter-first planning with gain fallback, RGB flat-field,
and bracket metadata.
