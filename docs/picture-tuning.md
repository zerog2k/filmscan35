# Picture tuning

How the image controls fit together: what runs in the OV5620 sensor, what runs
in the OV550 bridge, what runs on the host, when each control is effective, and
how to tune a slide or a negative.

Register names and bit layouts are in [protocol.md](protocol.md) §7; hardware
facts in [hardware.md](hardware.md); multi-exposure in
[multi-exposure.md](multi-exposure.md).

## 1. The three layers

| Layer | Controls | Where in the UI | Code |
|---|---|---|---|
| OV5620 sensor | Exposure (AEC), analog gain (AGC), digital gain, AWB gains, automatic AE/AGC/AWB, AEW/AEB targets, AGC ceiling, de-noise | Image, White balance, De-Noise tabs | `scanner.py` |
| OV550 bridge | Backlight (GPIO4), physical button (GPIO2) | none (automatic) | `scanner.py` |
| Host | Film polarity/monochrome, 3x3 color matrix, auto level, lens-shading correction, orientation, bracket fusion | Image (Multi-exposure, orientation), Color, Shading tabs | `processing.py`, `bracketing.py`, `ui/worker.py` |

The sensor streams **RAW8 Bayer**; the backend debayers it to RGB8. Everything
after that is host-side.

## 2. Which control is effective when

`E` = automatic exposure, `G` = automatic gain, `W` = automatic white balance
(the three switches).

| Control | Effective when | Notes |
|---|---|---|
| Exposure slider + *Apply exposure* | `E` off | Writing clears only the AEC auto bit; AGC/AWB modes are preserved |
| Gain slider + *Apply gain* | `G` off | Writing clears only the AGC auto bit |
| Automatic exposure / gain / WB | always | Each switch applies immediately and owns its loop |
| AEW / AEB + *Apply targets* | `E` or `G` on | Luminance window for the AE/AGC loop |
| AGC ceiling | `G` on | Caps the gain the loop may use; applied immediately |
| WB R/G/B + *Apply white balance* | `W` off | Writing clears the AWB auto bit |
| De-noise | always | Independent of the auto loops |
| Digital gain | always | `DGCTRL 0x83[1:0]`; no automatic mode, readout only in the UI |
| Shading, color matrix, auto level, orientation, bracket | always | Host-side |

The UI greys out an editor while a loop owns it but keeps showing the live
value; the automatic switch is the explicit way to take control.

## 3. The pipeline, in order

Single capture / preview:

```
OV5620 RAW8 Bayer
  -> backend debayer (RGB8)
  -> [bracket fusion, for a multi-exposure capture]
  -> lens-shading correction (if a flat field is enabled)
  -> color matrix            ) only when "Color process" is on
  -> film polarity / mono    ) always
  -> auto level              ) only when "Color process" is on
  -> orientation (rotate, mirror, flip)
  -> QImage / capture queue
```

`process_frame()` implements the middle block; the worker applies the same
order with or without color processing. Auto level runs **once per displayed
image**, never per bracket source frame.

## 4. Sensor controls

### 4.1 Exposure (AEC)

17-bit integration time: `TEX = tLINE x AEC`, capped at one frame period.
Measured on this rig: brightness stops changing at AEC ~1984, so the app
plans against **1920** (`AEC_FRAME_PERIOD_LIMIT`).

- Larger AEC = brighter, but the useful range is scene-dependent: a bright
  slide clips around 400-500, a dense slide needs the 1500-1920 range.
- The sensor's continuous loop (switch on) and the host one-shot
  (*Auto exposure* in the toolbar) both adjust AEC. The host search meters the
  histogram (median, p95, p99.5) and converges with a damped proportional step
  in log-AEC space: it drives the median into 85-105 but treats p99.5 above
  245 as too bright, so highlights are protected. With *Protect highlights*
  the base targets p99.5 at 205-230 instead. Each step settles two frames
  before measuring.
- Above the cap the frame simply stops brightening - it does not wrap or
  drop fps (measured).

### 4.2 Analog gain

`Gain = (b6+1)(b5+1)(b4+1)(1 + b3:0/16)`, 1x-16x, register `0x00[6:0]`.
The AGC ceiling (`COM9[7:5]`) limits it while automatic gain runs. The UI shows
the resulting multiplier next to the gain box (16x is the assumed maximum; a
reported 64x extension via `0x45[7:6]` is unverified - see
[ov5620-register-notes.md](ov5620-register-notes.md)).

Prefer exposure over gain: +1 EV of exposure halves the relative read noise,
+1 EV of gain only prevents clipping at the bottom of the range. Digital gain
(1x/2x/4x) amplifies quantized values and adds no information.

### 4.3 AEW / AEB and YAVG

YAVG (`0x2F`) is the sensor's measured average luma. AEB (`0x25`, low) and
AEW (`0x24`, high) are the window the continuous loop tries to keep it in:

- `YAVG > AEW` -> the loop lowers exposure and/or gain;
- `YAVG < AEB` -> it raises them;
- in between -> it holds (the gap is hysteresis).

They are active only while `E` or `G` is on. Raising both targets brightens
the auto result; lowering them protects highlights. Slide mode ships lower
targets than negative mode.

### 4.4 White balance

Manual gains are RED `0x02`, GREEN `0x16`, BLUE `0x01`; `0x80` is neutral.
With `W` on the sensor updates them itself; *Apply white balance* freezes the
current values. `0x89[5]` enables the AWB gain stage and `0xB8-0xBA` are its
limits - both visible in the readout.

### 4.5 De-noise

`COM34 0x63`: bit6 enables, bit5 selects x4 strength, bits [4:0] the
threshold. Higher thresholds remove more noise but smear detail. The film-mode
tables force it on (`0x44`); an explicit setting is re-applied after a mode
change.

## 5. Host-side controls

### 5.1 Film polarity and monochrome

Part of the film type, not the sensor: negatives are inverted, B&W is also
desaturated (Rec.601), slides are left positive. Applied on every frame.

### 5.2 Color matrix

Per film mode 3x3 matrix from the vendor config, with a tunable scale
(`256` = Q8 fixed point). It corrects channel cross-talk (the film base and
sensor filters). Applied only when *Color process* is on; wrong scale shows as
over-saturated (too low) or washed-out (too high) color.

### 5.3 Auto level

Stretches luminance with the 1st/99th percentiles to 0-255 using **one gain
for all channels** (so color balance is preserved). It is skipped when the
histogram is nearly uniform (empty gate), and only runs with *Color process*.
Because it re-normalizes the image, it also re-stretches a fused bracket - if
the result looks flat or washed out, that is the interaction to check first.

### 5.4 Shading (flat field)

A flat is a blurred frame of the empty, backlit gate. Each pixel is divided by
the flat normalized to its peak, with a strength slider (0-2). It corrects
vignetting and channel falloff. Rules:

- the gate must be **empty** - the worker now rejects a flat that is too dark
  or looks like image content;
- the flat must match the frame geometry (libusb 2592x1678, KS 2592x1680);
- in the UI it lives for the session only; the CLI can save/reload a PNG.

### 5.5 Orientation

Rotate (90° steps), mirror and flip are host-side display/output transforms,
applied last. They are independent of the sensor's own mirror/flip bits. While
a queued capture is selected, the toolbar buttons also rewrite that capture in
place (PNG, thumbnail and index entry), so the change survives saving.

## 6. Tuning workflows

### Slides (positive)

1. Empty gate, calibrate the flat field.
2. Film mode *Slide*.
3. Start with all three automatic switches on and let the image settle.
4. For a dense slide, switch automatic exposure off and raise Exposure until
   the brightest real highlight is just below clipping; YAVG in the readout is
   a quick guide, the saved-image histogram is the truth.
5. Aged/faded or badly exposed slide: enable a 3-frame bracket at ±1 EV
   (widen to ±2 only if the histogram is still clipped).
6. If colors look wrong, enable *Color process* and tune the matrix scale.

### Negatives

1. Flat field on the empty gate.
2. Film mode *Negative* (or *B&W*).
3. The orange mask is handled by the per-mode matrix - enable *Color process*
   for a balanced result, and tune the matrix scale against a reference.
4. Auto level does the final contrast stretch; a very dark frame with a few
   bright specks can skew it, so check the saved result.

### Diagnosing

| Symptom | Likely cause |
|---|---|
| Entirely white frame | Exposure too high, empty/bright gate, or lamp on with no film |
| Noisy shadows | Gain too high, or +EV bracket step that is gain-limited |
| Clipped highlights | Exposure too high or base AE targeting the mean on a bright slide |
| Color cast | AWB still automatic, wrong matrix scale, or film mode |
| Bright corners | No flat field, or a flat from another frame geometry |
| Dark corners after shading | Flat captured with a slide in the gate (now rejected) |
| Bracket frame not brighter | AEC cap hit (check `aec_clipped` in the metadata) |
| Preview frozen at ~1 fps | Expected: preview is capped at one displayed frame per second |

## 7. Readouts

The Image tab readout shows the raw sensor state:

```
AEC   960 (0x003C0)
Gain  0 (0x00) = 1.00x   AGC high bits 0
AEW/AEB 120 / 104   AGC ceiling 8x   Digital gain 1x   YAVG 65 (0x41)
```

The White-balance tab shows R/G/B gains and whether the AWB gain stage is on;
the De-Noise tab shows the COM34 decode. The status-bar frame mean/std are
computed on the raw frame **before** film polarity is applied - a negative can
show a bright image with a low mean. The same line shows the clipping
percentage (channels at or above 250), and the toolbar **Zebra** toggle paints
those pixels with red diagonal stripes in the preview.

## 8. Saved metadata

Every capture stores a metadata blob in the queue index and embeds it in its PNG
(`tEXt` keyword `filmscan`) and in exported JPEGs (EXIF `ImageDescription`), as
ASCII JSON with `"schema": 1`:

| Key | Contents |
|---|---|
| `width`, `height`, `mean`, `std`, `fps`, `timestamp` | frame statistics at capture time |
| `sensor` | full `read_picture_quality()` snapshot: AEC, gain and multiplier, auto bits, AEW/AEB, AGC ceiling, digital gain, YAVG, WB gains and enable, de-noise |
| `context` | film mode, color process and matrix scale, shading state/strength, orientation |
| `app` | name and version |
| `bracket` | for a bracket: EV offsets, per-step AEC/gain/achieved EV, base, method, alignment, settle/average settings, duration, gain fallback, AEC-clipped flag |

Read it with exiftool or any PNG text reader; `filmscan.metadata.read_metadata`
does it in Python. No file paths are stored.

## 9. Gotchas

- Automatic modes override manual values; the UI disables the overridden
  editor and says why. The switch is the way out, not the slider.
- Exposure is capped by the frame period (~1984); values above it are
  equivalent.
- The +EV step of a bracket can hit the cap and fall back to analog gain -
  the metadata records `gain_fallback`.
- The first frames after the stream starts are dark; the scanner now discards
  three of them once per stream.
- The Windows Sample Grabber repeats frames; settling counts changed frames,
  not raw grabs.
- The UI flat field is not saved across restarts.
- `Color process` off means no matrix and no auto level - only flat field,
  polarity/mono and orientation are applied.
