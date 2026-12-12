# Architecture

The code is layered so the device logic never depends on the UI or the
transport:

```
  filmscan-ui (Qt)        filmscan (CLI)
        |                      |
        +--- filmscan.Scanner +      device-independent control
                     |
              ScannerBackend            transport interface
              /              \
   LibusbBackend        KsDirectShowBackend
   (macOS, Linux)       (Windows, vendor driver)
```

`Scanner` knows the OV550/OV5620 register sequences and film modes; a backend
only moves bytes to and from the device.

## Modules

| Module | Responsibility |
|---|---|
| `filmscan/scanner.py` | High-level control: open/close, sensor init, film modes, exposure, auto exposure, streaming, automatic backlight, button polling, multi-exposure burst capture, still and flat-field capture. |
| `filmscan/registers.py` | Recovered register tables: sensor init, per-film-mode sensor tables, bridge tables, color matrices, `FilmMode`. |
| `filmscan/processing.py` | Host-side image pipeline: color matrix, per-film output (invert/monochrome), auto level, lens-shading correction. |
| `filmscan/bracketing.py` | UI-free bracketing: profile/step planning, AEC-first gain fallback, ECC translation alignment, Mertens exposure fusion. |
| `filmscan/naming.py` | Output filename patterns (`scan_NNN`, `{n:03d}`) and collision-free numbering. |
| `filmscan/session.py` | Persistent capture queue: PNG blobs + `index.json` in the platform user-data directory. |
| `filmscan/cli.py` | Full command line: capture, batch scan, queue operations, flat field, register access. |
| `filmscan/ui/` | Qt application: `app` (bootstrap), `mainwindow` (window, toolbar, status bar), `preview` (`QGraphicsView` zoom/pan), `filmstrip` (capture queue), `savedialog`, `controls` (advanced tabs), `modes` (film labels), `helpers` (widget-free helpers), `worker` (scanner `QThread`). |
| `filmscan/backends/base.py` | `ScannerBackend` interface plus the shared SCCB master helpers (register protocol is identical on every transport). |
| `filmscan/backends/libusb_backend.py` | Raw libusb transport: bridge register access, isochronous RAW8 capture and frame assembly, debayer, event endpoint. |
| `filmscan/backends/ks_directshow.py` | Windows KS/DirectShow transport using the vendor driver; the driver configures the sensor and delivers frames. |

## Threading model (UI)

Qt widgets live on the main thread, and the Windows DirectShow backend is
COM apartment-bound, so the UI never touches the scanner directly:

- The Qt main thread builds the widgets; the worker's results arrive as
  queued Qt signals (`event`, `capture_done`, `frame_ready`).
- One `ScannerThread(QThread)` creates the backend and the `Scanner`, calls
  `comtypes.CoInitialize()` on Windows, and executes commands from a
  thread-safe queue (`(name, args)` tuples) - a queued Qt slot could not run
  while the thread blocks on USB I/O.
- Preview frames keep size-1 semantics: the worker stores the newest frame
  in a mutex-protected slot and emits one payload-less `frame_ready` at a
  time; a slow UI drops stale frames instead of growing memory. Status
  events travel as separate signals.
- The preview is capped at one displayed frame per second
  (`PREVIEW_INTERVAL` in `worker.py`): the USB stream runs faster, and the
  button is still polled between displayed frames.
- A multi-exposure bracket is one worker command: the GUI sends only the
  profile (`set_bracket_profile`) and `capture`, and can cancel the burst with
  the thread-safe `request_bracket_cancel()` (a queued command cannot be read
  while the worker is inside the burst). Closing the window interrupts the
  thread, which aborts the burst between frames.
- On close the window hides and requests a stop; the worker closes the
  device in a `finally` block (switching the backlight off), and the
  application quits when the thread finishes. The wait is bounded by
  `CLOSE_TIMEOUT`.

Only plain numpy arrays and strings cross the thread boundary.

## Data flow

**Preview:** backend frame (RAW8 Bayer) -> debayer to RGB -> `apply_film_output`
(invert/monochrome for the film type) -> optional `process_frame` (matrix,
level, shading) -> `FramePayload` -> pending-frame slot -> `QGraphicsView`
(letterboxed and zoomed/panned with Qt's scene transform).

**Capture:** the same processed image the user sees is appended to the
`CaptureQueue`, written as a lossless PNG plus an index entry. Saving later
re-encodes every queued image to the chosen folder/format with
`plan_save()`, which skips names that already exist.

**Bracket capture:** `Scanner.bracket_base_exposure()` picks the base (running
one host-side AE pass when the sensor is in continuous AE and restoring the
AWB gains), `plan_bracket()` derives the AEC/gain steps, `capture_bracket()`
locks AEC/AGC/AWB and grabs the burst, and `merge_exposures()` fuses it with
Mertens (optionally after ECC translation alignment).  The fused frame then
takes exactly the same path as a single capture, including the *Color*
pipeline and the `"bracket"` metadata entry in the queue.  Auto level
therefore runs once, on the fused image - never per source frame.

**Backlight:** `Scanner.start_stream()` switches it on and `stop_stream()`
switches it off; the UI additionally switches it off when the preview is
paused and back on for a capture outside the preview. No lamp controls are
exposed to the user.

## Backend capabilities

`ScannerBackend` declares two capabilities:

- `sensor_configured_by_driver` - the Windows KS driver initializes the
  OV5620 when the stream opens; raw transports (libusb) must call
  `Scanner.initialize_sensor()` themselves.
- `event_source` - `"button"` when the transport exposes the OV550 event
  endpoint. The button is polled through GPIO2 (`0x22` bit 2, active low) on
  every transport, so the event pipe is only an extra trigger.

Adding a backend means implementing `open`, `close`, bridge register
read/write, `start_stream`, `stop_stream` and `grab_frame`; SCCB access,
button polling and the rest of `Scanner` work unchanged on top.

## Persistence

`CaptureQueue` stores each capture as `images/capture_NNNN.png` with an
atomically replaced `index.json` (`next_id` never reuses numbers after a
removal).  Removals from the UI are detachable rather than destructive: the
files are moved to `trash/<id>[-N]/` (outside `images/`, so numbering never
sees them) and restored by the filmstrip's Undo action.  Stale trash older than
24 hours is swept on load, and `clear()` removes the trash as well.  Locations:

- macOS: `~/Library/Application Support/filmscan/captures`
- Windows: `%APPDATA%\filmscan\captures`
- Linux: `$XDG_DATA_HOME/filmscan/captures` (default `~/.local/share`)

A corrupt index or a missing image degrades to an empty/partial queue with a
logged warning instead of failing to start.  Each capture's metadata is also
embedded in its PNG (and in exported JPEGs), so the image file is
self-describing - see `docs/picture-tuning.md` §8.

## Error handling

- USB errors become `ScannerError` with platform hints; transient bridge
  errors are retried.
- The CLI always closes the device through the `Scanner` context manager and
  returns exit code 1 with a friendly message.
- The UI worker reports errors as status events and attempts one clean
  reconnect after a backend failure; it never lets an exception kill the Qt
  event loop.

## Testing

- Unit tests (`tests/`) cover processing, registers, naming, bracketing
  planning/merge, the capture queue, the Scanner lifecycle with a mock
  backend, the worker with fake backend/scanner objects, the CLI with a
  mocked Scanner, the libusb event helpers and the Qt widgets (offscreen via
  pytest-qt and `QT_QPA_PLATFORM=offscreen`). No test needs hardware or a
  display.
- `python -m filmscan.backends.libusb_backend` runs an offline self-test of
  the ctypes/libsub ABI mirroring and the frame assembler.
- Hardware checks (capture, backlight, button) are manual: they need the
  scanner connected.
