# USB protocol

This document describes what a replacement driver or application needs to
know to talk to the OV550 bridge and OV5620 sensor. It summarizes the facts
recovered from USB captures, the vendor driver/registry, the datasheets and
hardware testing - not the reverse-engineering process.

Confidence tags:

- **[confirmed]** - observed on hardware or on the USB wire.
- **[inferred]** - consistent evidence, not independently verified.
- **[unverified]** - no evidence yet / open question.

## 1. Transport overview

The scanner is a vendor-specific USB device (`05A9:35E3`) with three relevant
channels:

- the **control pipe** for OV550 register access (all sensor and GPIO
  traffic),
- **endpoint `0x81`**, isochronous IN, for the RAW8 video stream,
- **endpoint `0x83`**, interrupt IN, for button/still events.

## 2. Bridge register access

Every OV550 register access is one vendor control request **[confirmed]**
(1387 requests in one staged capture):

| Field | Value |
|---|---|
| `bmRequestType` | `0x40` (vendor, host-to-device) or `0xC0` (vendor, device-to-host) |
| `bRequest` | `0x01` |
| `wValue` | `0x0000` |
| `wIndex` | Bridge register number (16-bit, observed `0x00`-`0xF6`) |
| `wLength` | `0x0001` |
| Data stage | One byte: the value to write, or the value read |

```text
write:  bmRequestType=0x40 bRequest=1 wValue=0 wIndex=reg  data=[value]
read:   bmRequestType=0xC0 bRequest=1 wValue=0 wIndex=reg  data=1 byte
```

This is the whole low-level register interface; everything else (SCCB,
streaming, GPIO) is a policy on top of it. The OV550 occasionally fails a
control transfer transiently (macOS reports "overflow" right after opening),
so accesses are retried a few times before an error is reported.

### Windows KS path

With the vendor driver installed, user-mode code reaches the same registers
through the vendor property set on `IKsPropertySet`:

- Property-set GUID `{8A576281-DD2E-415D-97D9-0A7C97F0646E}`, property ID 0.
- A 40-byte payload embeds a `KSPROPERTY` header:

| Offset | Size | Meaning |
|---|---|---|
| `+0x00` | 16 | `KSPROPERTY.Set` = vendor GUID |
| `+0x10` | 4 | `KSPROPERTY.Id` = 0 (register) |
| `+0x14` | 4 | Flags: 1 = GET, 2 = SET |
| `+0x18` | 4 | Value (write) / read result |
| `+0x1C` | 4 | OV550 bridge register number |
| `+0x20` | 4 | Path: `0x80` = bridge register, `4` = sensor pseudo-register bank |
| `+0x24` | 4 | 1 in every observed call |

Writes use `IKsPropertySet::Set`, reads `IKsPropertySet::Get`. Path `4` goes
to a software shadow dispatcher that silently ignores most registers - use
`0x80` for real bridge registers. The libusb transport bypasses this layer
and speaks the control request directly.

## 3. SCCB sensor access

The OV5620 is reached through the OV550's SCCB master. One sensor register
access is a handful of bridge register writes:

| Register | Name | Role |
|---|---|---|
| `0xF0` | MS_SP | SCCB master speed |
| `0xF1` | MS_ID | SCCB slave ID (`0x60` = OV5620 write address) |
| `0xF2` | MS_ADDRESS | Sensor register address |
| `0xF3` | MS_DO | Data out (value on write, address byte on read) |
| `0xF4` | MS_DI | Data in (read result) |
| `0xF5` | MS_CTRL | Command sequencer |
| `0xF6` | MS_STATUS | Busy / NAK / slave status |

### Write

```text
F2 = addr
F3 = value
F5 = 0x37
poll F6 until bit0 (busy) == 0
if F6 & 0x06 -> NAK/slave error (retry)
```

### Read

```text
F2 = addr
F5 = 0x33            # address phase
poll F6 until bit0 == 0
F5 = 0xF9            # data phase
poll F6 until bit0 == 0
data = F4
```

The read command values differ between sources: this implementation and
`FilmScan.sys` use `0x33`/`0xF9`, while `SCCBCore.dll` disassembly showed
`0x17`/`0x24`. Both command sets appear in the vendor stack; the
implementation's sequence is the one verified on hardware.

### Status and retries

- `F6` bit0 = busy, bit1 = NAK, bit2 = slave status/error.
- The OV550 sometimes reports NAK/slave status for a transaction that
  actually succeeded. The vendor driver never checked these bits; this
  implementation retries the whole operation 3 times before giving up.
- `F1 = 0x60` must be written once per session (the vendor driver does it at
  init; raw transports latch it lazily on first sensor access).

## 4. Stream setup

The vendor driver performs this sequence at stream open; raw transports must
replay it **[confirmed]**. The order matters.

1. **Select the streaming alternate setting.** Interface 0, alternate setting
   1, which carries isochronous endpoint `0x81`.
2. **Hold the video FIFO in reset and park the GPIOs:**

   ```text
   E0=08  21=90  23=00  21=10
   ```

   `0xE0` bit3 = FIFO reset. The vendor driver performs this housekeeping
   twice; the FIFO must stay in reset until the sensor is configured.
3. **Bridge stream settings** (from `FrameRate1\UsbSetting`):

   ```text
   F1=60
   88=20  89=0A  8A=90  8B=06  8C=01  8D=10
   1C=00  1D=48  1D=00  1D=FF
   1C=0A  1D=2E  1D=1E
   61=02
   ```

   `0x88/0x89` = 2592 horizontal size, `0x8A/0x8B` = 1680 vertical size,
   `0x8C` = ISO, `0x8D` = RAW input, `0x1C/0x1D` configure raw isochronous
   output (JPEG disabled), `0x61` = mirror.
4. **OV5620 power-up table** (101 register writes, see
   `filmscan/registers.py`). It starts with `0x12=0x80` (soft reset); wait
   about 50 ms before the following writes.
5. **Film-mode table** (section 6), if a film type is selected.
6. **Release the FIFO:** `E0=00`. **Without this release no isochronous
   payload arrives at all** - transfers complete with zero bytes.

Stopping is symmetric: switch the backlight off, then return the interface to
alternate setting 0. The vendor driver's close sequence also parks the GPIOs
and re-asserts the FIFO reset.

On Windows the KS driver performs the stream-open part (steps 1-4 and 6)
itself, so a user-mode application only writes film-mode changes (step 5)
through the property set. On raw transports the application drives all of it.

## 5. Video stream and frame geometry

Endpoint `0x81` carries RAW8 Bayer data. Every firmware segment starts with a
**12-byte prefix whose first byte is `0x0C`**; the rest of the segment is
image payload. The prefix is per USB packet, and packets carry 1020 or 2040
payload bytes.

| Quantity | Value | Status |
|---|---|---|
| Line stride | 2592 bytes | confirmed (autocorrelation) |
| Active lines per frame | **1678** | confirmed (image phase stability) |
| Frame payload | 4,349,376 bytes (2592 x 1678) | confirmed |
| Firmware block | 2592 x 840 bytes | inferred from the profile; two blocks minus 2 lines = one frame |
| Segment prefix | 12 bytes, first byte `0x0C` | confirmed |
| Metadata segment | 60 payload bytes, trailer `ff 5a a5 01` | confirmed |

**The frame is 1678 lines, not the 1680 implied by the window registers.**
Slicing at 1678 keeps the image seam fixed; slicing at 1680 rotates the image
by two lines per frame. The sensor's active output is therefore 2592x1678.

**Drop the metadata segment.** Between frames the firmware emits a 60-byte
segment of sensor statistics ending in `ff 5a a5 01`. It is not image data: if
it is left in the stream, every later frame slice shifts by 60 bytes, which
rotates the image by about one line every 43 frames.

**The 32-bit header field at offset 2 is a firmware timestamp, not a frame
index.** It advances by a constant step per frame, so it cannot anchor the
frame phase.

The Bayer pattern is **BGGR** (row 0: B G B G). OpenCV names patterns by the
second row/column, so the correct conversion is `COLOR_BayerRG2RGB`
(`COLOR_BayerBG2RGB` would swap red and blue).

Frame *period* is exact, but the absolute frame phase is session-dependent:
an assembled frame can be cyclically rotated by a few lines. This is a known
open issue - there is no marker to anchor to yet.

The Windows KS path differs: the vendor driver debayers and converts the
stream, and DirectShow delivers 2592x1680 RGB24 instead of the raw geometry.

## 6. Film modes

The film-mode tables are sensor writes only. They retune the OV5620 analog
front end (channel gains, AE targets, window start); they do not change the
data format. The OV5620 always streams raw Bayer, so the per-film look is
applied on the host:

| Mode | OV5620 writes | Host output stage |
|---|---|---|
| Negative | `63=44 13=C3 00=08 01=40 02=90 16=4E 24=58 25=48 26=73 19=22` | Invert |
| Slide | `63=44 13=C3 00=08 01=40 02=75 16=4E 10=10 24=50 25=40 26=72 19=22` | Positive (no change) |
| B&W | `63=44 13=C3 00=08 24=40 25=30 26=62 19=22` | Invert + monochrome |

These sensor tables were confirmed on the wire. The vendor config
(`35mm FilmScanner.cfg`) also encodes bridge-register values as `0x01XX`
entries (`0x0150` -> bridge `0x50`, etc.). They were **never observed on the
wire** and are kept optional (`--apply-bridge`) **[unverified]**.

The host-side color matrices come from the same config:

| Mode | Matrix |
|---|---|
| Negative | `[[395,-90,-10],[-30,395,-70],[-10,-90,375]]` |
| Slide | `[[355,-25,-25],[-30,355,-20],[-25,-25,355]]` |
| B&W | `[[320,-25,-25],[-30,320,-20],[-25,-25,320]]` |

Coefficient scaling is undocumented (`256` = Q8 fixed point is the default).

## 7. Picture quality controls (AEC / AGC / AWB)

From the OV5620 datasheet (v1.3, Table 11). The sensor contains a complete
auto-exposure / auto-gain / auto-white-balance block; `Scanner` exposes it and
the UI's advanced panel drives it with live readouts. For datasheet errata,
measured register behavior and confidence levels, see
[ov5620-register-notes.md](ov5620-register-notes.md).

| Register | Name | Function |
|---|---|---|
| `00` | GAIN | [6:0] analog gain (AGC) |
| `01` / `02` / `16` | BLUE / RED / GREEN | AWB channel gains (0-4x) |
| `04` | REG04 | [2:0] AEC[2:0]; [7:6] mirror/flip |
| `10` | AEC | AEC[10:3] |
| `13` | COM8 | bit0 AEC auto, bit1 AWB auto, bit2 AGC auto, bit7 AEC speed |
| `14` | COM9 | [7:5] AGC ceiling (2x/4x/8x/16x), bit1 frame drop |
| `24` / `25` | AEW / AEB | luminance high/low targets (AEC/AGC decrease above AEW, increase below AEB) |
| `26` | VV | fast-mode luma band: `[3:0]` lower bound x16, `[7:4]` upper bound x16 (measured; see hardware.md) |
| `2F` | YAVG | measured luminance average (read-only, auto-updated) |
| `45` | REG45 | [7:6] AGC[9:8], [5:0] AEC[16:11] |
| `63` | COM34 | bit6 de-noise enable, bit5 strength (x1/x4), [4:0] threshold |
| `83` | DGCTRL | [1:0] digital gain (1x/2x/4x) |
| `89` | DSP09 | bit5 AWB gain enable |
| `B8`-`BA` | RED / GREEN / BLUELMT | AWB gain limits |

**Exposure (17 bits).** AEC is spread over three registers:
`AEC = (0x45[5:0] << 11) | (0x10 << 3) | (0x04[2:0])`, and the exposure time is
`TEX = tLINE x AEC` (capped at one frame period). Writes must preserve
`0x04[7:3]` (mirror/flip) and `0x45[7:6]` (AGC high bits).

**Gain.** `Gain = (b6+1)(b5+1)(b4+1)(1 + b3:0/16)` (1x-16x). `COM8[2] = 0`
disables AGC; `COM9[7:5]` caps it at 2x/4x/8x/16x; `0x45[7:6]` hold AGC[9:8].

**White balance.** Manual gains are `RED 0x02`, `GREEN 0x16`, `BLUE 0x01`
(`0x80` is neutral in the vendor tables); `COM8[1] = 0` switches AWB to manual.

**Auto/manual bits** are the low three bits of `COM8` (`0x13`): bit0 exposure,
bit1 white balance, bit2 gain.

**De-noise.** `COM34` (`0x63`) bit6 enables the de-noise filter, bit5 selects
`DNSTH x 4` instead of x 1, and bits [4:0] are the threshold. The film-mode
tables write `0x63 = 0x44` (enabled, x1, threshold 4); an explicit setting from
the application is re-applied after a film-mode change so it is not silently
overridden.

## 8. Bridge GPIO registers

| Register | Function |
|---|---|
| `0x20` | GPIO pad mode |
| `0x21` | GPIO direction (bit set = output) |
| `0x22` | GPIO input value |
| `0x23` | GPIO output value |
| `0x31` | GPIO pulse detect; write 0 to a bit to clear the latched pulse (bit0 GPIO0 ... bit3 GPIO3) |

- **Backlight = GPIO4**: `0x21` bit4 = output, `0x23` bit4 = on/off
  **[confirmed]**. The lamp is switched on automatically while streaming.
  See [hardware.md](hardware.md) for the full story, including why bit 7 of
  the vendor INF LED list has no effect.
- **Still latch = GPIO2**: the INF configures `0x31` with mask `0x04`. The
  vendor app writes `0x31=0x07` at capture to clear the latched pulses.

## 9. Button

The button is **GPIO2, active low**, and the application reads it directly:
`0x22` (GPIO_I0) bit 2 is `1` when released and `0` while pressed
**[confirmed on hardware: `0x22` toggles `0xFD` <-> `0xF9`]**. A press edge
also sets bit 2 of the pulse latch `0x31`. Polling `0x22` works on every
transport (libusb and the Windows KS driver), so no interrupt pipe is needed.

Endpoint `0x83` is an interrupt IN pipe with 4-byte packets, interval 10
**[confirmed descriptor]**. Observed traffic in the vendor capture
**[confirmed]**:

- A physical button press produced `82 22 05 44` / `8a 22 05 44` pairs with
  no preceding control traffic.
- About 1.2 s later the vendor app wrote `0x31=0x07` twice, and each write was
  followed by another packet pair.

The exact bit decode of the payload is **unverified** - the only difference
between the two packets is bit 3 (`0x82` vs `0x8a`), and no driver code that
parses the bytes was found. In our own setup the pipe delivered nothing even
while `0x22` toggled on a press, so the application treats it as an optional
extra trigger (drained with a short finite timeout) and debounces presses.

## 10. Confidence summary

| Item | Status |
|---|---|
| Vendor control request (`0x40`/`0xC0`, `bRequest 1`, `wIndex` = register) | confirmed |
| SCCB write and read through `F1`-`F6` | confirmed on hardware |
| FIFO must be released (`E0=00`) or no video arrives | confirmed |
| 2592x1678 frame geometry, metadata segment | confirmed by measurement |
| Backlight on GPIO4 (`0x21`/`0x23` bit 4) | confirmed on hardware |
| Button on GPIO2, active low (`0x22` bit 2) | confirmed on hardware |
| EP `0x83` packets on button press | seen in vendor capture; bit decode unverified |
| `0xE7` camera power (`0x3A` on / `0x3B` down) | inferred from the INF; write site unresolved |
| Bridge `0x01XX` film-mode values | unverified (never seen on the wire) |
| Absolute frame phase in the stream | open |
