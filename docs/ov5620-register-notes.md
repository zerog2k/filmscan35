# OV5620 register notes: measured behavior, errata and omissions

Cross-reference of what we measured on the OV5620/OV550 rig, what the OV5620
v1.3 datasheet says, and what an external cross-reference against sibling
OmniVision sensors (OV7670/OV7725/OV9650/OV9655/OV2640) reports.

## Confidence tags

| Tag | Meaning |
|---|---|
| **[verified]** | Measured on our hardware (macOS libusb; Windows KS where noted) |
| **[documented]** | Stated in the OV5620 v1.3 datasheet subset we have |
| **[reported]** | From the external errata cross-reference; not independently verified here |
| **[sibling]** | Inferred from other OmniVision sensors of the era |
| **[open]** | Contradictory or unknown - needs the full datasheet or a hardware test |

Register bit layouts and the protocol itself are in [protocol.md](protocol.md)
§7; hardware measurements in [hardware.md](hardware.md).

## 1. Measured on our hardware

| Register / behavior | Result | Tag |
|---|---|---|
| AEC `0x10`/`0x04[2:0]`/`0x45[5:0]` | The 17-bit layout works; `TEX = tLINE x AEC` is capped at one frame period | [verified] |
| Usable AEC ceiling | Brightness stops changing at ~1984; planning limit 1920 (`AEC_FRAME_PERIOD_LIMIT`) | [verified] |
| Exposure settle | 2 frames of latency; the KS Sample Grabber repeats buffers, settling counts changed frames | [verified] |
| COM8 auto bits / GAIN / WB gains | Stay locked across a burst | [verified] |
| VV `0x26` | Luma band: `low = VV[3:0] x 16`, `high = VV[7:4] x 16`, compared against YAVG. Inside -> slow steps (~AEC/16); outside or inverted/zero-width -> fast steps (x2 up, /2 down) | [verified] |
| VV values used | Mode tables write `0x73` (negative), `0x72` (slide), `0x62` (B&W) | [verified in our tables] |
| YAVG `0x2F` | 8-bit measured luminance, the value the AE loop watches | [verified] |
| Sensor pedestal | Lamp off: frame mean ~6.5 (the KS blank-frame guard needs < 1.0) | [verified, Windows] |
| Frame geometry | 2592x1678 RAW8 (libusb) vs 2592x1680 RGB24 (KS driver) | [verified] |

## 2. Datasheet errata and cross-reference

### 2.1 Bit-field scaling and width

| Item | Claim | Status here |
|---|---|---|
| VV implicit x16 | Each 4-bit nibble is the upper nibble of an 8-bit threshold (x16); `VV[7:4]` upper, `VV[3:0]` lower. Datasheet default `0xD4` -> [64, 208] | **Agrees with our band model** [verified for the x16 band and nibble assignment]; the `0xD4` default is [reported] - our mode tables overwrite it |
| AEC width | `0x45[5:0]` is labelled AEC[15:10] in one place while the 17-bit `AEC[16:0]` layout is used elsewhere; the 17-bit layout is valid and DMLNH/DMLNL extend integration beyond 65535 lines | [documented] + consistent with our 17-bit code; the 16-bit label is a documentation inconsistency [reported] |
| Gain extension | `REG45[7:6]` = AGC[9:8] adds two 2x stages above `GAIN[6:0]`, allowing up to 64x manual gain even with a 16x AGC ceiling | [reported], **not verified**. Our `agc_gain()` covers the 7-bit/16x formula and our gain writes always leave `0x45[7:6]` at 0. If real, it would affect the gain fallback range. Needs a hardware gain test |

### 2.2 Register-table errors and mislabelings

All of these are [reported] and unverified here; none is used by filmscan.

| Item | Claim |
|---|---|
| COM3[1:0] `0x0C` | Titled "array horizontal output size select" but its value table lists vertical heights copied from COM3[7:5]. Actual widths are said to be 2592/1280/864 when COM3[2]=0, or `2 x {COM31[7:0], COM30[2:0]}` when COM3[2]=1 |
| COM4 `0x0D` | COM3[4:3]/COM3[2] tell the user to program COM4[7]/COM4[6:3], but COM4 marks bits [7:3] "reserved" (default `0x06`); they are said to be active in silicon |
| ZOOMSL `0x48` | Named as the vertical zoom start LSB (pairing with ZOOMSH `0x49`), but its description header reads "Common Control 19" |
| Slave pin names | Page 5 says RESET_B -> MHSYNC and PWDN -> MVSYNC in slave mode; COM2[3] says PWDN -> SLVS and RESET_B -> SLHS. Both describe the same physical remap with mixed naming conventions |

### 2.3 Omitted blocks

| Omitted block | Evidence | Status |
|---|---|---|
| PLL multiplier/clock control | Page 5 advertises PLL frame-rate control and CLKRC `0x11` references the PLL output, but no PLL register is documented; sibling parts put bits in `CLKRC[7]` and `0x3B-0x3D`/`0x05-0x08` | [reported] / [sibling]. We never touch the PLL |
| Lens shading correction + color matrix | Page 3 advertises hardware LSC; DSP09/DSP0B expose partial DSP controls; CCM at `0x4F-0x58` and LSC at `0x62-0x66`/`0x8C-0x95` in siblings | [reported] / [sibling]. **filmscan does LSC and the color matrix on the host**, so we don't depend on these |
| Zoom windowing trigger/scaling | ZOOMSH/ZOOMSL define a vertical start but no horizontal start or zoom enable/scale registers are documented | [reported]. Not used |

## 3. Open discrepancies worth checking

1. **COM8[5] as the fast-mode enable.** The cross-reference says fast mode is enabled by COM8[5]. Our mode tables write `COM8 = 0xC3`, where bit 5 is **0**, yet the band-driven fast/slow stepping was clearly observed [verified]. Either the bit is not the enable, another path enables it, or the x2 step outside the band is the loop's normal behavior rather than a "fast mode". The measured band model stands regardless.
2. **64x gain.** Verify by setting `REG45[7:6]` and measuring frame brightness at a fixed exposure; if it holds, `agc_gain()` and the gain ceiling docs need extending.
3. **VV default `0xD4`.** The reported chip default [64, 208] is overwritten by our init/mode tables; worth checking whether any code path leaves it at the default.

## 4. What filmscan relies on

- AEC 17-bit layout, COM8 auto bits, AEW/AEB, `GAIN[6:0]`, WB gains,
  COM9 AGC ceiling codes, de-noise, and the mode tables (which include VV).
- VV is written only by the vendor mode tables; it is not exposed in the UI.
- Hardware LSC/CCM/PLL/zoom blocks are not used - shading correction and the
  color matrix are host-side.
- The sensor is treated as 16x gain maximum until a 64x test proves otherwise.

## 5. Disclaimers

The errata summary is an external cross-reference, not our own reading of the
full datasheet: treat those items as [reported] until checked against the
actual v1.3 document or hardware. Our measurements come from one OV5620 unit
at the current frame timing; register behavior can vary with firmware or board
revision.
