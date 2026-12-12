# Hardware

The scanner is a 35mm film/slide scanner built around an **OV550** USB 2.0
bridge and an **OV5620** 5.17 MP CMOS sensor. The film is lit from behind by a
backlight, imaged onto the sensor, and streamed over USB as raw Bayer video.
A physical snap button on the device triggers a capture. The device is a
vendor-specific USB device, not a UVC webcam.

Diagrams, photos, and schematics can be found from FCC filings: https://fccid.io/WFZSCND502E1231

Confidence tags used below:

- **[confirmed]** - observed on hardware, on the USB wire, or in the vendor
  binaries/registry.
- **[inferred]** - consistent evidence, but not independently verified.
- **[unverified]** - no evidence yet.

## Components

| Part | Role | Notes |
|---|---|---|
| OV550 | USB 2.0 bridge | SCCB master, GPIO, video FIFO |
| OV5620 | 5.17 MP CMOS sensor | 2592x1944 array, RAW8 Bayer BGGR output |
| USB interface | Host connection | VID `0x05A9`, PID `0x35E3` |
| Backlight | Film/slide illumination | Driven by OV550 GPIO4 **[confirmed]** |
| Snap button | Physical capture | OV550 GPIO2, active low (`0x22` bit 2) **[confirmed]** |

## OV550 USB bridge

The OV550 is the only part the host talks to directly. It exposes a register
space over vendor USB control requests, forwards sensor video from its FIFO to
the isochronous endpoint, and drives the board's GPIOs (backlight, button
latch).

| Register(s) | Function |
|---|---|
| `0xF0`-`0xF6` | SCCB master: speed/ID/address/data/control/status for OV5620 access |
| `0x1C`, `0x1D` | Indirect video-register index/data port |
| `0x20`-`0x23`, `0x27` | GPIO pads: mode, direction, input, output (`0x27` covers GPIO8-10) |
| `0x31` | GPIO pulse detect, bit0 GPIO0 ... bit3 GPIO3; write 0 to clear |
| `0x88`-`0x8D` | Video H/V size, ISO and RAW input format (vendor firmware) |
| `0xE0` | RESET0; bit3 holds the video FIFO in reset |
| `0xE7` | SYS_CTRL; bit0 camera power (`0x3A` on, `0x3B` down from the INF) |

The OV550 datasheet does not document the firmware registers at
`0x50/54/58/5B/5C/5E/61/88-8D`; their meaning comes from the vendor profile
comments and captures **[inferred]**.

## OV5620 sensor

The OV5620 is a 5.17 MP CMOS sensor with a 2592x1944 full array. The scanner
streams a windowed 2592x1678 RAW8 Bayer image, so the full array height is
never delivered. The sensor outputs **RAW8 Bayer BGGR** - it has no
negative-inversion, monochrome or color-matrix mode; those are applied on the
host.

| Item | Value |
|---|---|
| SCCB write / read address | `0x60` / `0x61` |
| Product ID | `0x0A` = `0x56`, `0x0B & 0xF0` = `0x20` (OV5620) |
| Output | RAW8 Bayer BGGR |

Sensor registers used by the project include `COM7 0x12` (bit7 soft reset),
`COM8 0x13` (auto gain/white balance/exposure), `AEC 0x10`, channel gains
`0x00/0x01/0x02/0x16`, luminance thresholds `AEW/AEB/VV 0x24`-`0x26`, and the
window registers `0x17`-`0x1A`. The 101-entry power-up table relies on many
registers outside the datasheet's documented subset - they are factory-reserved
but used by the vendor firmware.

## Film path and optics

A 35mm film strip or a mounted slide sits in the film gate between the
backlight and the lens. The sensor is 2592 pixels across the 36 mm frame,
which is 72 px/mm - about **1829 DPI**, i.e. the "1800 DPI" the vendor software
offers. The vendor's "3600 DPI" output (5184x3360) is exactly a 2x upscale of
the same 2592-wide capture: changing the setting produces no register writes
and adds no real detail **[confirmed]**. This project always keeps the native
1:1 resolution.

The optics vignette the corners; a flat-field capture (empty, backlit film
gate) is used for lens-shading correction.

## USB identity and endpoints

The scanner enumerates as `05A9:35E3` (OmniVision).

| Endpoint | Transfer | Direction | Use | Descriptor |
|---|---|---|---|---|
| `0x81` | Isochronous | IN | Video stream (RAW8) | `wMaxPacketSize 0x13FC`, interval 1, interface 0, alternate setting 1 |
| `0x83` | Interrupt | IN | Button/still events | 4-byte packets, interval 10 |
| `0x00` | Control | both | Bridge register requests | vendor request, see [protocol.md](protocol.md) |

The streaming alternate setting is the one carrying endpoint `0x81` with the
largest packet size; on this device that is alternate setting 1 of interface 0.
The Windows KS driver converts the raw stream to **2592x1680 RGB24** for
DirectShow, while the raw libusb path receives the sensor's **2592x1678 RAW8**
frames.

## GPIO and backlight

| Register | Name | Meaning |
|---|---|---|
| `0x20` | GPIO_N0 | Pad mode |
| `0x21` | GPIO_C0 | Direction, 1 = output |
| `0x22` | GPIO_I0 | Input value (read) |
| `0x23` | GPIO_V0 | Output value |
| `0x31` | GPIO_P | Pulse detect / latch clear |

**The film/slide backlight is GPIO4** **[confirmed on hardware]**:

- `0x21` bit4 = 1 selects output, `0x23` bit4 = 1 turns the lamp on, 0 turns
  it off. The frame mean switches between ~3 (off) and ~78 (on).
- Left as an input, the pin floats high and the lamp stays on.
- The backlight is switched automatically: on while the video stream runs,
  off when it is stopped or the application closes.
- The vendor INF's `TurnOnLed`/`TurnOffLed` lists drive bit 7 of `0x21`/`0x23`,
  but bit 7 has no visible effect - it is not the film backlight
  **[confirmed]**. It may control another LED or a different board revision.

## Physical button

- The snap button is OV550 GPIO2, **active low**, and it is readable as bit 2
  of the GPIO input register `0x22` **[confirmed on hardware]**: pressing the
  button toggles `0x22` between `0xFD` (released) and `0xF9` (pressed), and the
  pulse latch `0x31` bit 2 sets on the press edge. This works through every
  transport, including the Windows KS driver.
- The INF's still-image latch is `31 04 04` (register `0x31`, mask `0x04` =
  GPIO2) **[confirmed registry]**; the vendor app writes `0x31=0x07` at
  capture to clear the latched pulses.
- Endpoint `0x83` (interrupt IN) also carries button/still packets, observed
  in the vendor capture as `82 22 05 44` / `8a 22 05 44` pairs with no
  preceding control traffic. The exact bit-level decode is **unverified**
  (the difference is bit 3, consistent with two button/still states), and on
  our own setup the pipe stays silent even while `0x22` clearly toggles on a
  press. The application therefore polls `0x22` for the button and only
  drains `0x83` as an additional trigger when the transport provides it.
- The backlight is unrelated to the button; both live on the OV550 GPIO block
  (GPIO4 vs GPIO2).

## Power and startup

- Camera power is OV550 `SYS_CTRL 0xE7` bit0: `0x3A` on, `0x3B` down according
  to the INF **[inferred]** - no `0xE7` write was observed in the captured
  stream-open sequence, and the exact driver site that applies it is
  unresolved.
- **Sensor register state does not survive a USB reconnect or power cycle.**
  The OV5620 must be re-initialized in every session: the Windows KS driver
  does it when the stream opens, while raw transports (libusb) must send the
  101-entry table themselves.
- At stream start the OV550 video FIFO is held in reset while the sensor is
  configured, then released. Without the release no video payload arrives at
  all.
- The first frame(s) after the release are dark/unstable, and auto exposure
  needs a few seconds to converge after the sensor's soft reset.

## Exposure and bracketing characterization

Measured on the OV5620/OV550 rig (macOS, libusb, film in the gate, AWB locked,
analog gain held at `0x08` = 1.5x) with the bracketing code from
`feature/multi-exposure-design`:

| Quantity | Result |
|---|---|
| Exposure model | `TEX = tLINE x AEC`, linear until the frame-period cap |
| Frame-period cap | brightness stops changing at **AEC ~1984** (identical frame from 1984 to 8192). Conservative usable limit: **1920** (`AEC_FRAME_PERIOD_LIMIT`) |
| Exposure latency | after an AEC write the next **2 frames** still carry the old exposure; frame 3 onward is stable, so 3 discarded settle frames are safe |
| Lock stability | `COM8`, `GAIN`, `RED/GREEN/BLUE` unchanged across an alternating-exposure burst |
| Lamp stability | 10 frames at a fixed exposure: mean spread 0.20 levels, std 0.05 |
| Frame period | libusb ~0.485 s (~2.1 fps) on this rig; the KS path documents ~3.75 fps |
| Real 3-frame bracket | 5.8 s burst + 0.23 s Mertens merge |
| Real 5-frame bracket | 9.9 s burst + 0.27 s Mertens merge |

Exposure sweep (frame mean, gain fixed): AEC 128 = 37.3, 256 = 70.8,
512 = 124.8, 1024 = 173.8, 2048 = 200.6, 8192 = 200.7.

Consequences: `auto_exposure` now searches up to the measured cap (the old
`0x40` bound left dark slides under-exposed), bracket planning defaults to
`AEC_FRAME_PERIOD_LIMIT`, and the UI bracket progress matters for 5-frame
brackets. Not yet measured: the exact cap mechanism and the Windows KS path.

### Real-slide bracket check

Same film, same host pipeline, one single-exposure capture versus 3- and
5-frame brackets at ±2 EV (slide mode, `feature/multi-exposure-design`):

| Slide | Image | clip | p5 | p50 | p95 |
|---|---|---|---|---|---|
| average | single | 15.65% | 12 | 125 | 255 |
| average | fused 3 | 0.01% | 0 | 126 | 179 |
| average | fused 5 | 0.05% | 5 | 137 | 190 |
| dark | single | 5.09% | 14 | 36 | 251 |
| dark | fused 3 | 2.54% | 25 | 98 | 233 |
| dark | fused 5 | 3.39% | 34 | 116 | 242 |

On the dark slide the base exposure already converged at AEC 1913, i.e. the
frame-period cap: the +2 EV step used 4x analog gain and +4 EV used 16x.
The fused images still recover midtones and shadows (p50 36 -> 98 -> 116),
but the extra +EV frames are gain-limited and noisier, so 3 frames is the
better trade-off there. The average slide is the opposite case: fusion
removes essentially all clipping.

### VV (0x26) fast-mode characterization

Measured by locking AEC/AGC/AWB, holding the exposure, moving the AEW/AEB
window and comparing the AEC step after re-enabling AE for different VV
values:

- The fast-mode decision compares **YAVG** with a band built from VV, not
  the AE error: `lower = VV[3:0] x 16`, `upper = VV[7:4] x 16`.
- YAVG inside the band -> small proportional steps (~AEC/16). Outside the
  band - or when it is inverted or zero-width - -> fast steps that double AEC
  when increasing and halve it when decreasing.
- Evidence: VV `0x00`/`0x0F` -> fast, `0x70`/`0xF0`/`0xF1` -> slow,
  `0x7F`/`0xF8`/`0xFF` -> fast - all eight predicted by the band model. With
  VV `0x70` and an AE error of ~167 the steps stayed slow, which rules out a
  simple error-threshold model.
- Default slide value `0x72` = band [32, 112]. This is inferred from hardware
  behavior; the datasheet subset does not define the comparison. The reported
  chip default is `0xD4` = [64, 208]. See
  [ov5620-register-notes.md](ov5620-register-notes.md) for the errata
  cross-reference.

## Windows KS re-measurement (2026-12-10)

Measured on the Windows box (Windows 10 Pro 22H2, Omnivision KS/DirectShow
driver 5.2.5500.35, `KsDirectShowBackend`, 2592x1680 RGB24 via the Sample
Grabber), with AEC/AGC/AWB locked manually and gain 0 unless a burst needed
the fallback:

| Quantity | Windows KS result |
|---|---|
| Grab rate | 0.30-0.31 s per grab (the backend floor), but **~1 in 3 grabs is an exact duplicate** of the previous buffer |
| Real unique-frame rate | ~2.2 fps (the earlier 3.75 fps figure was wrong) |
| Exposure sweep (mean, gain 0) | AEC 128=18.6, 256=24.2, 512=33.4, 1024=47.3, 1536=66.1, 1920=80.6, 1984=89.9, 2048=91.3, 4096=91.5, 8192=91.6 |
| Frame-period cap | ~1984, same as macOS. At AEC 8192 the frame period is unchanged (0.309 vs 0.313 s): the sensor clamps, it does not drop fps or wrap. `AEC_FRAME_PERIOD_LIMIT = 1920` remains right |
| Exposure latency | the new exposure appears 3-5 grabs after the write, varying with the duplicates |
| Lock stability | COM8 auto bits, GAIN and RED/GREEN/BLUE unchanged across a 5-step burst |
| Lamp stability | spread < 0.6 levels at a fixed exposure |
| 3/5-frame burst, old raw-grab settle 3 | 3.75 s / 6.22 s - but under-settled |
| Real worker 3-frame bracket | 7.0-9.2 s including one-shot AE and merge |
| Blank-frame guard | inert on dark content: a lamp-off frame has mean ~6.5 (sensor pedestal), the guard needs < 1.0 |
| Shading | flat at 2592x1680; empty-gate corner/centre 0.944; after correction a fused raw bracket went 0.945 -> 1.000 |
| Physical button | one press = one 3-frame bracket and one capture, no repeat while held. GPIO `0xED` released / `0xE9` pressed (bit 2; other bits differ from the earlier `0xFD`/`0xF9` unit) |
| Shutdown during a burst | worker finished in 1.28 s, no capture after stop |
| Cancel | 2.14 s, 2 progress events, no capture |

Consequences now handled on the branch:

- **Duplicate buffers made settle-by-grab-count unsafe.** A 3-frame bracket
  with settle 3 had non-monotonic means (e.g. 89.9, 64.1, 124.3 - the -EV
  frame was still the base exposure); 6 raw grabs were monotonic and
  repeatable. `Scanner` now counts *changed* frames: `settle_frames` means new
  frames, duplicates do not count, and the loop is capped at
  `(settle + 1) x 3 + 2` grabs. The default stays 3 - the equivalent of the
  validated 6 raw grabs on KS - and on libusb, where every grab is new, the
  behavior is unchanged.
- **`auto_exposure()` had the same defect** (one grab per AEC write) and
  mis-converged on KS (it picked AEC 960, saturated, on the empty gate). It
  now skips repeated buffers before measuring. Offline test: with 3x repeated
  frames the old path converged to mean 120, the fixed path to 90.
- **`index.json` used backslashes on Windows.** `CaptureQueue._relative` now
  stores POSIX separators (`as_posix()`), so a queue written on Windows loads
  on POSIX and vice versa.
- The KS backend no longer claims 3.75 fps; ~2.2 unique fps is measured.
- `pyusb` moved into the `dev` extra: two test modules import the libusb
  backend even on Windows.

Still open: the first 2-3 frames after stream start are dark (a CLI single
capture with the default 0.5 s settle right after open can return mean ~2),
and only a dark slide was available on the Windows box - no average, aged or
negative slide was tested there. The full suite passes on Windows (293 tests
before this round's additions) after the path fix.
