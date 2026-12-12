# filmscan

This project is an attempt at a replacement app for a nearly 20-year old budget
USB 35mm film scanner known as "FilmScan35 I", sold under various names & brands such as 
Innovative Technology ITNS-300, Veho VFS-001, Ion Slides2PC, and model numbers 
such as FS502E or SCND502E1231.

It was Windows-only, and while Windows 10 at least has the OEM driver, the OEM app, 
if you can find it, is buggy, preview is small, and with no real image controls.

This is a cross-platform Python application and control library for a 35mm film scanner
built on the OmniVision **OV550** USB bridge and **OV5620** CMOS sensor.

The scanner's native output is **2592x1678** RAW8 Bayer video (line stride
2592). There is no 3600-DPI sensor mode: the vendor's "3600 DPI" setting is a
2x host-side upscale of the same capture - native resolution is about
1800 DPI across a 36 mm frame. This project keeps the sensor's 1:1 output.

![filmscan35 application screenshot](docs/screenshot-filmscan35.png)

## quality
Firstly, a note about quality. This is a budget, consumer film/slide scanner...
from 20 years ago. It's not great by today's standards. It will scan slides, but you 
may find you get better quality captures out of an Iphone from the past 5 years.
With that said, they may still be useful for digitizing some old family photos.

## Features

- **PySide6 desktop app** (`filmscan-ui`): live preview, film-mode selection,
  full AEC/AGC/AWB picture-quality controls with live readouts, color-processing
  toggle and a capture filmstrip.
- **Multi-exposure bracketing**: 3 or 5 frames with a selectable ±0.5-2 EV
  range (plus asymmetric offsets), captured with AEC/AGC/AWB locked and fused
  host-side with Mertens exposure fusion - useful for under/over-exposed or
  aged slides.  Optional ECC translation alignment, +EV frame averaging,
  highlight-protected base exposure, progress and cancel in the UI.
- **Self-describing captures**: each image carries its exposure/sensor
  snapshot, processing context and bracket plan as embedded PNG/JPEG metadata
  (also kept in the queue index).
- **Full CLI** (`filmscan`): capture, batch scan, flat-field capture, queue
  management and raw register access.
- **Persistent capture queue**: every capture is stored on disk (lossless PNG
  plus an index) so a session survives an application restart, and can be
  exported later as PNG or JPEG.  Accidentally removed captures can be
  restored from the filmstrip with Undo (`Cmd+Z`/`Ctrl+Z`).
- **Film modes**: negative, slide and B&W, each with the vendor's sensor
  tuning table and host-side output stage (inversion, monochrome).
- **Color processing**: per-mode color matrix, auto level and optional
  lens-shading correction from a flat field.
- **Automatic backlight**: the film/slide lamp follows the video stream - on
  while streaming, off when stopped.
- **Physical button capture**: the scanner's snap button (OV550 GPIO2)
  triggers the same capture action as the UI button on every transport.

## Platform support

| Platform | Transport | Status |
|---|---|---|
| macOS | libusb | **Verified end to end** (capture, UI) |
| Windows | KS/DirectShow (vendor driver) | **Verified earlier** with the vendor driver |
| Windows | libusbK | Untested on hardware |
| Linux | libusb | Untested on hardware |

The macOS/libusb path is verified end to end. The Windows KS path was verified
earlier with the vendor driver. Linux and the Windows libusbK path have not been
tested on hardware.

## Requirements

- Python 3.10 or newer
- `numpy` and `opencv-python` (installed automatically)
- `pyusb` for the libusb transport (macOS, Linux; optional on Windows)
- `comtypes` for the Windows KS/DirectShow transport
- PySide6 for the desktop UI: install the `gui` extra
  (`pip install -e ".[gui]"`). Not needed for CLI-only use.

## Installation

### macOS

```bash
brew install libusb
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[usb]"
```

No driver replacement is needed: macOS lets libusb talk to the device
directly.

### Linux

```bash
sudo apt install libusb-1.0-0 python3-venv libgl1 libglib2.0-0 libegl1 libxkbcommon0   # or your distro's equivalent
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[usb]"
```

Your user must be able to open the scanner's USB device node. Either run with
appropriate permissions or install a udev rule, for example:

```udev
# /etc/udev/rules.d/99-filmscan.rules
SUBSYSTEM=="usb", ATTR{idVendor}=="05a9", ATTR{idProduct}=="35e3", TAG+="uaccess"
```

Reload the rules with `sudo udevadm control --reload-rules` and
`sudo udevadm trigger`, then replug the scanner.
Adjust the rule to your distribution's permission model if needed.

### Windows

The scanner is normally owned by the vendor `FilmScan.sys` kernel-streaming
driver. Two transports are possible:

- **KS/DirectShow (vendor driver)** - keep the vendor driver installed and use
  the `ks` backend (the default on Windows).
- **libusb** - replace the vendor driver with **libusbK** using
  [Zadig](https://zadig.akeo.ie/) and use the `libusb` backend. WinUSB
  isochronous support requires Windows 8.1+ and libusb >= 1.0.23 and is
  described as less mature by libusb; libusbK is the tested choice for
  capture. Zadig installs the driver, not the user-mode `libusb-1.0.dll`:
  pyusb also needs that DLL on `PATH` (e.g. from a `libusb` release archive
  or the `libusb-package` wheel).

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[win]"          # KS backend with the vendor driver
pip install -e ".[usb,win]"      # add pyusb for the libusbK experiment
```

Replacing the driver means the vendor application can no longer use the
scanner; reinstalling the vendor driver restores it.

## Quick start

After activating the virtual environment:

```bash
filmscan-ui                        # PySide6 application
filmscan info                      # open the device and dump a few registers
filmscan capture --out shot.png     # capture one frame
```

On the raw libusb transport, add `--init` for the first capture after the
scanner was plugged in: the sensor configuration does not survive a USB
reconnect, and only the Windows KS driver restores it automatically.

## CLI overview

`filmscan --backend ks|libusb <command>` - the default backend is `ks` on
Windows and `libusb` elsewhere.

| Command | Purpose |
|---|---|
| `info` | Open the device and dump SCCB status registers |
| `capture` | Capture one frame (or a fused exposure bracket) and save it |
| `scan` | Capture a numbered sequence into a folder |
| `flat` | Capture a blurred flat field for lens-shading correction |
| `queue list` | List queued captures |
| `queue add` | Capture one frame and append it to the queue |
| `queue save` | Export every queued capture as PNG or JPEG |
| `queue remove` / `queue clear` | Delete one entry / the whole queue |
| `regread` / `regwrite` | Read/write an OV550 bridge register |
| `sensorread` / `sensorwrite` | Read/write an OV5620 sensor register |

Capture and scan also accept the bracket options:

| Option | Purpose |
|---|---|
| `--bracket {3,5}` | Capture N exposures and fuse them (default: off) |
| `--bracket-step EV` | EV step between frames (default: 1.0; a 5-frame bracket spans ±2 x step) |
| `--bracket-align` | Align frames (ECC translation) before merging |
| `--bracket-settle N` | Frames discarded after each exposure change (default: 3) |

Examples:

```bash
filmscan scan --count 6 --folder scans --pattern roll1_NNN
filmscan capture --bracket 3 --bracket-step 1 --out fused.png
filmscan capture --bracket 5 --bracket-step 1 --bracket-align --out aged.png
filmscan queue add --mode slide --label frame-01
filmscan queue save --folder out --format jpg --quality 90
filmscan capture --mode bw --auto-exposure --process --out bw.png
```

Use `filmscan <command> --help` for all options.

## Library usage

```python
from filmscan import Scanner
from filmscan.backends.libusb_backend import LibusbBackend

with Scanner(LibusbBackend()) as scanner:
    scanner.start_stream()        # also switches the backlight on
    scanner.initialize_sensor()   # raw transports only; the KS driver does this
    scanner.apply_mode("slide")
    frame = scanner.capture_settled()

print(frame.shape)  # (1678, 2592, 3) RGB uint8
```

On Windows with the vendor driver, use
`filmscan.backends.ks_directshow.KsDirectShowBackend` instead of the libusb
backend. `Scanner` exposes the film modes, exposure control, auto exposure,
still capture and button polling; the backlight is handled automatically by
the stream lifecycle.

## Troubleshooting

- **Device busy / access denied**: close the vendor application and any other
  `filmscan` instance. On Linux also check the udev rule and that no kernel
  driver is bound to the vendor interface.
- **No video or black frames on libusb**: run with `--init` (CLI) or call
  `Scanner.initialize_sensor()` after `start_stream()` - the OV5620 loses its
  register state on a USB reconnect.
- **Backlight stays on**: the lamp is on whenever the stream is running. If a
  crashed session leaves it on, unplug/replug the scanner or run the app again
  and close it cleanly (the pin floats high when left undriven).
- **Windows video does not work with libusb**: WinUSB isochronous support
  needs Windows 8.1+ and libusb >= 1.0.23 and may be unreliable; use libusbK
  via Zadig, or the `ks` backend with the vendor driver. Make sure
  `libusb-1.0.dll` is on `PATH`.
- **Transient USB errors on macOS right after opening**: the OV550 occasionally
  returns an "overflow" error for a control transfer; register accesses are
  retried automatically.

## Documentation

- [docs/hardware.md](docs/hardware.md) - the scanner hardware: bridge, sensor,
  optics, USB identity, GPIOs and the physical button.
- [docs/protocol.md](docs/protocol.md) - the USB protocol: register access,
  SCCB, stream setup, frame geometry, film modes and the event pipe.
- [docs/architecture.md](docs/architecture.md) - layers, threading model,
  data flow, persistence and testing.
- [docs/picture-tuning.md](docs/picture-tuning.md) - every picture control:
  sensor vs host, when each is effective, the pipeline order and tuning
  workflows.
- [docs/ov5620-register-notes.md](docs/ov5620-register-notes.md) - measured
  OV5620 register behavior, datasheet errata and omitted blocks, with
  confidence tags.

## Development

```bash
pip install -e ".[dev]"          # add "win" on Windows for the KS backend
python -m unittest discover -s tests -v
```

The CI workflow runs the same tests on Linux, macOS and Windows for Python
3.10-3.14.

## Versioning

The version lives in `filmscan/_version.py` (single source of truth;
`pyproject.toml` reads it dynamically). It uses `MAJOR.MINOR` - bump MINOR for
features, MAJOR for breaking changes - and is currently **0.1**. It appears in
the window title, `filmscan --version`, and every embedded capture metadata
blob.
