# Qt UI parity checklist

Every Tk feature, its Qt replacement and how it is verified.
**Auto** = covered by the offscreen test suite; **HW** = manual check with
the scanner connected.

Run the automated part with:

```bash
QT_QPA_PLATFORM=offscreen python -m pytest
```

and the hardware part with `filmscan-ui` on each platform.

## Main window

| Feature | Check |
|---|---|
| Connect / Disconnect text, connection dot color | Auto |
| Film mode combo - enabled while disconnected, applied on connect | Auto |
| Start / Stop preview button | Auto |
| Capture and Capture bracket buttons (bracket becomes Cancel) | Auto |
| Auto exposure | Auto, HW |
| Advanced toggle shows/hides the bottom panel | Auto |
| Status message + frame statistics | Auto |
| Close hides the window, waits for the worker, then quits | Auto |

## Preview

| Feature | Check |
|---|---|
| Fit clamped to 0.1-8x, sticky across resizes; 100% centers | Auto |
| Wheel zoom anchored under the cursor (trackpad `pixelDelta` path) | Auto |
| Drag pan, fast while dragging / smooth on release, double-click fit | Auto, HW |
| Placeholder states (`No preview`, `Connect the scanner to start`, ...) | Auto |
| numpy -> QImage copy (buffer reuse safe), odd-width stride | Auto |
| Retina/HiDPI appearance, real pan/zoom feel | HW |

## Filmstrip

| Feature | Check |
|---|---|
| Add capture, count label, thumbnail, selection emits index | Auto |
| Remove selected, neighbor re-selection, empty queue | Auto |
| Undo removal (button, `Cmd+Z`/`Ctrl+Z`, context menu) | Auto |
| Clear with confirmation (cancel keeps captures) | Auto |
| Context menu enable states | Auto |
| Delete / Backspace scoped to the list, not the register entry | Auto |
| Save dialog singleton, closes with the main window | Auto |
| Queue survives an application restart | HW |

## Save dialog

| Feature |
|---|
| Live validation (folder, pattern, format, empty queue) - Auto |
| Example names skip existing files - Auto |
| PNG/JPEG output, JPEG quality hidden for PNG - Auto |
| Settings remembered for the session - Auto |
| Save failure shows an error, `on_saved` exceptions are swallowed - Auto |
| Name collisions on disk handled with `plan_save` - Auto (naming tests) |

## Advanced tabs

| Tab | Check |
|---|---|
| Image - automatic switches, AEC/gain, AEW/AEB, AGC ceiling, apply/read | Auto, HW |
| Image - orientation (mirror, flip, rotate 90°, icon buttons + tooltips) | Auto, HW |
| Image - multi-exposure (preset/Custom, EV step, frames, align, offsets, tooltips) | Auto, HW |
| White balance - R/G/B apply and read | Auto, HW |
| De-Noise - enable, threshold, strength, apply/read | Auto, HW |
| Color - process toggle and matrix scale | Auto |
| Shading - calibrate, enable, strength (mouse and keyboard) | Auto, HW |
| Registers - target, hex validation, read/write, info box | Auto, HW |
| Worker updates never echo commands back | Auto |

## Worker and hardware

| Behavior | Check |
|---|---|
| Connect, sensor init, film-mode table, preview, capture | HW |
| Lamp sequencing (connect off, preview on/off, capture on/off) | HW |
| Physical button while paused and while previewing | HW |
| Bracket burst: lock/restore AEC/AGC/AWB, progress, cancel, fused queue entry | Auto (fake), HW |
| Physical button runs the active bracket profile; debounce reset afterwards | Auto (fake), HW |
| One reconnect after a backend failure, preview left off | Auto (fake), HW |
| Clean close while capturing | Auto (blocking fake), HW |

## Platforms

| Platform | Transport | Status |
|---|---|---|
| macOS | libusb | Automated Qt smoke test passed (connect, preview, capture, close) - manual checklist pending |
| Windows | KS/DirectShow (vendor driver) | Tk UI was verified; the Qt UI needs the manual pass |
| Linux | libusb | Untested on hardware |
