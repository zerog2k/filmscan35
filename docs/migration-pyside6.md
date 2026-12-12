# PySide6 UI migration plan

Status: **stages 0-8 done** - the Qt UI is the only UI, and the macOS bundle
builds and self-tests; the manual hardware parity pass (macOS/Windows) and the
final review remain.

The Tk front end is replaced by a PySide6 front end with full feature
parity. The backend, `Scanner` and CLI layers do not change (except where a
cancellation hook is explicitly agreed).

## Confirmed decisions

| Topic | Decision |
|---|---|
| Scope | Full replacement: Qt becomes the only GUI on this branch and the Tk code is deleted before merge. |
| Worker | Rewritten as a `QThread` (blocking loop in `run()`, Qt signals to the GUI). |
| Preview | `QGraphicsView` + `QGraphicsScene` + `QGraphicsPixmapItem`. |
| Look | Native Qt style per platform - no custom QSS. |
| First cut | Full parity: toolbar, preview, filmstrip, save dialog, advanced tabs, tooltips. |
| Widgets | Hand-written Python - no `.ui` files / `pyside6-uic`. |
| Tests | `pytest-qt` with `QT_QPA_PLATFORM=offscreen` in CI. |
| Packaging | PyInstaller bundles for Windows and macOS. |
| Preview rate | Keep ~1 fps (`PREVIEW_INTERVAL = 1.0`). |
| Final layout | Qt modules live in `filmscan/ui/qt/` while porting, then a rename-only cutover puts them at `filmscan/ui/` **before** the hardware parity pass. |
| macOS minimum | 14.4+ (required by PySide6 6.12). |
| Shutdown | Hide the window, wait for the worker, quit on `QThread.finished`; no `terminate()`. |
| HiDPI | 100% = one logical pixel per scene unit (Qt default). |
| Advanced panel | Bottom pane of a vertical splitter, as today. |

## What exists today (Tk)

| Module | Responsibility |
|---|---|
| `app.py` | `FilmScanApp(tk.Tk)`: toolbar (connect, film combo, preview, capture, auto exposure, advanced toggle), paned preview/filmstrip, advanced notebook, status bar with connection dot. |
| `preview.py` | Zoomable/pannable canvas, PPM rendering, coalesced redraws, Fit / 100%. |
| `filmstrip.py` | Thumbnail tree + Remove / Undo / Clear / Save one / Save all, context menu, persistent `CaptureQueue`. |
| `savedialog.py` | Folder / pattern / format / quality, example label, Save / Cancel. |
| `controls.py` | `AdvancedPanel(ttk.Notebook)`: Image, White balance, De-Noise, Color, Shading, Registers tabs; sends `(command, args)` through `send`. |
| `worker.py` | `ScannerWorker(threading.Thread)`: owns `Scanner` + COM on one STA thread; command queue in, event/frame queues out; preview pacing; lamp; button polling; error recovery. |
| `tooltip.py` | Custom hover tooltips. |
| `__init__.py`, `__main__.py` | Entry wrappers. |

UI test surface today: only `tests/test_ui_worker.py` (queue-based worker
tests with a fake backend/scanner) and `tests/test_ui_tooltip.py` (stub
widget) import UI code; no test creates a Tk root.

## Target layout

Qt modules are built in `filmscan/ui/qt/` **alongside** the Tk UI so the app
stays runnable on hardware during the port. A rename-only cutover (step 6)
then moves them to `filmscan/ui/`, deletes the Tk modules and switches the
entry point - before the hardware parity pass, so the verified code is the
final code.

| Tk module | Qt replacement |
|---|---|
| `app.py` | `qt/mainwindow.py` (`QMainWindow`, toolbar, status bar, splitter) + `qt/app.py` (`QApplication` bootstrap, `main()`) |
| `preview.py` | `qt/preview.py` - `PreviewView(QGraphicsView)` |
| `filmstrip.py` | `qt/filmstrip.py` - `QListWidget` + buttons + context menu |
| `savedialog.py` | `qt/savedialog.py` - `SaveDialog(QDialog)` |
| `controls.py` | `qt/controls.py` - `AdvancedPanel(QTabWidget)` + tab widgets |
| `worker.py` | `qt/worker.py` - `ScannerThread(QThread)` + signals |
| `tooltip.py` | deleted - `QWidget.setToolTip()` |
| `__init__.py`, `__main__.py` | entry points unchanged after cutover (`filmscan.ui.app:main`) |

During the port, `python -m filmscan.ui.qt` launches the Qt app without
changing the Tk entry point.

## Threading design (QThread)

Constraints preserved from today: COM is apartment-bound (Windows KS
backend), so one thread owns `CoInitialize`, the backend, the `Scanner` and
`CoUninitialize`; only plain numpy arrays and strings cross threads.

- `ScannerThread(QThread)` runs the blocking loop in `run()`;
  `comtypes.CoInitialize()` / `CoUninitialize()` stay inside `run()`.
- `comtypes` is imported at module level (as in the Tk worker): the import
  itself initializes a COM apartment on the importing (GUI) thread and
  registers an atexit uninit, so the worker thread does its own **balanced**
  `CoInitialize()`/`CoUninitialize()` pair inside `run()`. Which thread
  releases each COM object is documented in the module docstring.
- Commands stay a thread-safe `queue.Queue`: the loop blocks on USB reads, so
  queued Qt slots would not run while waiting. A `QThread` object lives in
  the GUI thread, so the queue is the correct seam.
- Outputs become Qt signals emitted from `run()`; `AutoConnection` delivers
  them queued to the GUI thread:
  - `event = Signal(str, object)` for status/device/preview/info/register/
    shading/... payloads (replaces the events queue),
  - `capture_done = Signal(object)` for a finished `FramePayload` - capture
    payloads travel **only** here, never also through the preview slot,
  - preview frames keep size-1 semantics: the worker stores the newest
    payload in a mutex-protected slot and emits a payload-less `frame_ready`
    only when none is pending; the GUI takes the frame and clears the flag in
    a `try/finally`. The GUI clears it even when it intentionally discards
    the frame (while a capture is viewed), or preview delivery stops.
- Event ordering is part of the contract (e.g. `image_controls` before
  `device` on connect): signals from one worker thread preserve emission
  order per receiver, and mixing them with the frame slot must not reorder
  events ahead of frames.
- `requestInterruption()` is checked in the loop as a second cancellation
  path. One blocking read is bounded by `CAPTURE_TIMEOUT`, but a single
  command can chain long Scanner operations (sensor init, film-mode table,
  auto-exposure with several grabs), so shutdown is not strictly bounded by
  that timeout - see below.

## Shutdown design

A `QThread` cannot be abandoned like today's daemon thread: destroying a
running `QThread` aborts the process.

- `closeEvent`: hide and disable the window, post `shutdown`, call
  `requestInterruption()`, and **do not accept the close yet**.
- `QApplication.setQuitOnLastWindowClosed(False)`; connect
  `QThread.finished` to `QApplication.quit` (and `deleteLater`).
- A watchdog `QTimer` logs if the thread is still running after
  `CLOSE_TIMEOUT`. The default is to keep waiting rather than call
  `terminate()`: COM objects would be leaked in an unknown state. A forced
  quit (process kill) is documented as the last resort.
- A regression test uses a fake scanner whose `capture()` blocks on a
  `threading.Event` and asserts the window hides, the app stays alive, and
  quits once the event is released.

## Qt connection rules

- Connect **bound methods of GUI-thread QObjects** only. In PySide6 a lambda
  slot without a QObject receiver can execute in the worker thread and touch
  widgets off-thread; lambdas that touch widgets are forbidden (or the
  connection must pass `Qt.QueuedConnection` explicitly). A test asserts
  `QThread.currentThread() is qapp.thread()` inside a connected slot.
- Qt emits change signals for programmatic updates, Tk did not. Every
  worker-driven control update is wrapped in `QSignalBlocker` (or a guard
  flag) or the panel echoes commands back to the scanner:
  - `QSlider.setValue`, `QCheckBox.setChecked`, `QComboBox.setCurrentIndex`,
    `QLineEdit.setText`, `QSpinBox.setValue` and `QAction.setChecked` all
    emit.
  - Use user-only signals where Tk used callbacks: `QCheckBox.clicked`,
    `QComboBox.activated`, `QAction.triggered`.
  - `LabeledSlider` pairs a slider and a spin box: sync them with a guard
    flag or they ping-pong.
  - `QLineEdit.returnPressed` and `editingFinished` both fire on Return - the
    color matrix entry must de-duplicate or it sends `set_process` twice.
  - `QSlider.valueChanged` fires continuously; the shading strength applies
    on `sliderReleased` plus a keyboard path. The Tk scale is float (0-2,
    step 0.05), so map `QSlider` 0-200 to 0.0-2.0.
  - Selection signals fire repeatedly while a list is rebuilt - keep the
    `_refreshing` / `_last_emitted` guards and use `QSignalBlocker`.
- Enablement parity: the film-mode combo stays enabled while disconnected,
  the Color tab stays enabled (host-side), and only the device widget groups
  disable on disconnect.

## GUI mapping

- **Main window**: `QMainWindow` with `QToolBar` (Connect, film `QComboBox`,
  Preview toggle, Capture, Auto exposure, checkable Advanced action),
  `QSplitter` central widget (preview | filmstrip), status bar with a colored
  connection dot (`QLabel`), status text and frame statistics. Keep the Tk
  constructor seams (`capture_queue`, `backend_factory`, `scanner_factory`)
  so the window is testable, and add an offscreen wiring test
  (connect -> command, `device(True)` -> buttons enabled, capture payload ->
  filmstrip count + preview pixmap, mode change while disconnected ->
  `apply_mode`, close -> `shutdown`).
- **Preview**: `QGraphicsPixmapItem` in a `QGraphicsView` with
  `AnchorUnderMouse`, `SmoothPixmapTransform` and `SmartViewportUpdate`.
  Behavior checklist:
  - fit = `fitInView(item, KeepAspectRatio)`, re-applied on resize while in
    fit mode; any manual zoom or pan exits fit mode; `set_frame` keeps
    zoom/pan unless the frame size changes;
  - 100% = scale 1.0 and centered;
  - wheel zoom `1.25 ** (angleDelta().y() / 120)`, clamped 0.1-8x, with a
    `pixelDelta` path for macOS trackpads;
  - drag pan via `ScrollHandDrag`, fast transformation while dragging and
    smooth on release, double-click = fit;
  - placeholder strings and the "reject invalid/empty frame" rule are
    preserved; the zoom readout is a `QLabel` in the header.
  - `set_frame(np.ndarray)` converts RGB uint8 -> `QImage` -> `QPixmap` on
    the GUI thread; `QImage` does not own the numpy buffer, so it is copied
    (or the array kept referenced) before the pixmap is created, and
    `bytesPerLine` uses the row stride (Qt wants 4-byte-aligned scanlines;
    `Format_RGBA8888` is the fallback for odd widths).
- **Filmstrip**: `QListWidget` with thumbnails as icons, Remove / Clear /
  Save one / Save all buttons, right-click context menu. The Delete/Backspace shortcut
  is attached to the list with `Qt.WidgetWithChildrenShortcut` - a
  window-level shortcut would delete captures while typing in a dialog or
  register entry (test that it does not fire from a line edit). The
  disk-backed `CaptureQueue` stays on the GUI thread (it is documented
  single-threaded); if its I/O ever moves off it, access must be serialized
  and the widget updated on the GUI thread.
- **Advanced panel**: `QTabWidget` (Image, White balance, De-Noise, Color,
  Shading, Registers). Sliders use a small reusable `LabeledSlider`
  (`QSlider` + value `QSpinBox`/label). A single `command = Signal(str, object)`
  goes to the main window, which forwards it to the worker queue - the same
  single wiring point as the Tk `send`.
- **Save dialog**: `QDialog` opened with `open()` + `setModal(True)` (not
  `exec()`, which would block `save_all()`):
  - singleton reference cleared on both `finished` and `destroyed` (with a
    double-clear guard); closing the main window closes it;
  - live validation against the queue, names re-planned at save time;
  - in-memory `SaveSettings` session state preserved;
  - `QMessageBox.critical` on save failure, quality slider hidden for PNG;
  - folder entry stays free-form (Tk allowed non-existent paths) even though
    `QFileDialog.getExistingDirectory` only returns existing folders.
- **Tooltips**: native `setToolTip()` - the custom tooltip module and its
  tests are deleted. Static text is refreshed in the state setters for the
  dynamic Connect/Preview hints (Qt tooltips are static). Disabled widgets do
  not reliably show tooltips, so hints for controls that are disabled while
  disconnected go on the containing group.

## Worker behavior parity

The QThread port must preserve, with a test or a manual check each:

| Behavior | Today |
|---|---|
| Lamp sequencing | connect off; preview on/off; capture, auto exposure and flat calibration on then off in `finally`; failures logged, never fatal |
| Physical button | polled whenever connected (idle loop and after each preview grab), edge-debounced in `Scanner`, triggers the normal capture path |
| Preview pacing | grabs every loop iteration, displays at most 1 fps, first frame immediate, fps smoothed over displayed frames |
| Reprocessing | `_last_raw` re-rendered on mode/process/shading change even without preview |
| Flat mismatch | auto-disables shading once and posts one error |
| Error recovery | one disconnect + connect after a preview failure, preview left off |
| Event order | `image_controls` before `device` on connect; `preview(False)`, `device(False)`, `status` on disconnect |

Tests for error recovery and for lamp transitions during preview are added
during the port (both are currently untested).

## Testing strategy

- `tests/conftest.py` sets `QT_QPA_PLATFORM=offscreen` before importing Qt and
  provides a session-wide `QApplication` (`qapp` fixture from pytest-qt
  >= 4.5); `qt_api = "pyside6"` is set in the pytest configuration.
- UI test modules use `pytest.importorskip("PySide6")` so the rest of the
  suite still runs without the `gui` extra. `pytest-qt` lives in a separate
  `gui-dev` extra (the pytest-qt plugin imports a Qt binding on load, so
  plain `.[dev]` environments must not get it).
- `test_ui_worker.py` is converted from `unittest.TestCase` to pytest style
  (pytest fixtures are not injected into unittest methods); the existing
  `FakeBackend`/`FakeScanner` stay. `SavePlanTests`/`HexParseTests` move to a
  Qt-free module. A teardown fixture guarantees `worker.wait()`.
- Signal assertions use a test-side `QObject` recorder with slots that append
  `(kind, payload)` to a list, then `qtbot.waitUntil(lambda: recorder.has(kind))`
  - not one `waitSignal` per burst (connect emits several events at once and
  events emitted before the wait would be lost). Preview tests consume frames
  through the same pending-flag handshake as the GUI.
- The worker port keeps the module-level `PREVIEW_INTERVAL`, the
  `filmscan.ui.worker` logger name, `FramePayload`, the
  `backend_factory`/`scanner_factory` injection seams and `is_alive`/`join`
  equivalents so the tests port mechanically. `parse_hex_byte` and
  `plan_example_names` stay widget-free pure helpers.
- New widget tests cover the regressions that matter:
  - `QImage` buffer lifetime (mutate the numpy array after `set_frame`, the
    pixmap must not change) and odd-width stride;
  - preview continues after a discarded frame;
  - advanced panel emits nothing when updated from the worker
    (`QSignalBlocker`);
  - save-dialog singleton cleanup and live queue changes;
  - Delete-key scope (list focused vs dialog entry);
  - dynamic tooltip text;
  - close while a capture is blocked (shutdown test above);
  - fit/clamp math as pure helpers.
- CI: keep the full unittest matrix for non-GUI tests and add a smaller GUI
  matrix (3 OSes x Python 3.11, plus ubuntu at 3.10/3.14), installing
  `.[usb,dev,gui,gui-dev]`. Set a job-level
  `env: { QT_QPA_PLATFORM: offscreen }` (the `VAR=value command` prefix is
  invalid on Windows PowerShell), run `python -m pytest`, and install
  `libegl1 libxkbcommon0 libdbus-1-3 libfontconfig1 fonts-dejavu-core` on
  Ubuntu.
- Hardware verification stays manual: `docs/hardware-checklist.md` extended
  with lamp transitions, button while paused/previewing, error recovery
  after unplug, queue persistence across restart, PNG/JPEG saves with
  collisions, closing while previewing/capturing, zoom/pan/fit/100% on
  Retina, filmstrip actions, tooltips, advanced readouts not echoing
  commands, and both backends (KS on Windows, libusb on macOS).

## Parity checklist

`docs/ui-parity.md` is a deliverable of the port: one row per Tk widget or
behavior, its Qt replacement, and the automated test or manual check that
covers it. Merge requires every row checked. It is also the definition of
"full parity" and the rollback reference for the cutover commit.

## Packaging

- `pyproject.toml`: new extras
  - `gui = ["PySide6-Essentials>=6.12.1,<6.13"]` (only QtCore/QtGui/QtWidgets
    are needed - confirm before pinning; the full `PySide6` meta-package
    would add hundreds of MB),
  - `gui-dev = ["pytest-qt>=4.5"]`,
  - `build = ["pyinstaller>=6.22"]`.
  The `filmscan-ui` entry point keeps its name and prints a helpful
  "install filmscan[gui]" message when PySide6 is missing.
- PyInstaller: `packaging/filmscan-ui.spec` producing an **onedir** windowed
  app (Windows `.exe`, macOS `.app`). onefile is ruled out: Qt would be
  unpacked to a temp folder on every launch. Start from the default PySide6
  hook output and exclude only verified-unused modules; keep the platform and
  imageformats plugins. A `build.yml` workflow builds on tags and manual
  dispatch and uploads artifacts with checksums (PyInstaller cannot
  cross-compile - each OS builds on its own runner).
- **macOS libusb**: the backend deliberately does not bundle libusb today and
  relies on `find_library`. A `.app` without Homebrew would fail to find
  `libusb-1.0`. The spec must bundle the dylib in `Contents/Frameworks`, the
  loader/pyusb backend must find it there, its license ships along, and the
  bundle is tested on a Mac without Homebrew libusb.
- macOS: PySide6 6.12 requires macOS 14.4+ (and is the last release with
  Intel binaries) - confirm this is acceptable for the scanner's users,
  otherwise pin the 6.8/6.10 line. PyInstaller ad-hoc signs by default;
  Developer ID signing and notarization are a later step, with the Qt
  frameworks in `Contents/Frameworks` as the usual notarization pitfall.
- Windowed bundles have no stderr: logging goes to a rotating file next to
  the settings when frozen.
- PySide6 is LGPLv3: keep it dynamically linked (PyInstaller does) and ship
  the license notice with the bundle.
- A frozen-bundle smoke test (`--self-test` / `--version` headless mode) runs
  in CI, and the bundle gets a hardware smoke test on both OSes.

## Docs to update at cutover

`README.md` (Tk requirements, quick start, platform table, dev install),
`docs/architecture.md` (layer diagram, module table, threading model, data
flow, testing section), `filmscan/ui/__init__.py` docstring, and the CI
instructions.

## Staged rollout (one commit series on the branch)

0. **Bootstrap** (done): extras, `qt/app.py` with an empty `QMainWindow`, conftest,
   offscreen smoke test. Tk stays the default entry point.
1. **Worker** (done): `qt/worker.py` (`QThread` + signals + shutdown design); port
   the worker tests to pytest-qt.
2. **Preview** (done): `QGraphicsView` widget + zoom/fit/clamp tests.
3. **Main window shell** (done): toolbar, status bar, connect/preview/capture
   wiring; runnable on hardware via `python -m filmscan.ui.qt`.
4. **Filmstrip + save dialog** (done).
5. **Advanced panel** (done, all six tabs).
6. **Cutover** (done): rename-only commit - move `qt/*` to `filmscan/ui/`, delete Tk
   modules and tooltip tests, switch the entry point, update docs.
7. **Hardware parity pass**: the automated macOS smoke test passed (connect,
   preview, capture, close); the manual pass on macOS and Windows is still to
   be filled in `docs/ui-parity.md`.
8. **Packaging** (done): PyInstaller spec + build workflow + frozen-bundle
   smoke test - the macOS bundle self-tests and finds its bundled libusb.
9. **Final review + merge**.

## Risks

- PySide6 6.12 needs macOS 14.4+ and glibc 2.34+ (Linux); the CI matrix is
  fine, but macOS 14.4 is a user-facing minimum. Python 3.10 is EOL since
  October 2026 and may be dropped.
- Shutdown can exceed `CLOSE_TIMEOUT` if the worker is inside a long Scanner
  operation on a wedged device; the hidden-window approach avoids COM
  corruption but can delay quitting.
- Frame flooding of the GUI event loop - addressed by the pending-frame slot.
- A lambda connected to a worker signal can touch widgets off-thread - only
  bound methods of GUI-thread objects are allowed.
- macOS trackpad wheel deltas differ from mouse wheels (`pixelDelta`).
- PyInstaller must collect the Qt platform plugins and libusb; bundle size
  is large.
- HiDPI: Qt 6 scales automatically; the pixmap item is scaled by the view.
  100% means one logical pixel per scene unit (Qt default) unless decided
  otherwise.

## Open items

- App icons (`.ico` / `.icns`) for the PyInstaller bundles.
- Whether to keep Python 3.10 in the CI matrix after its October 2026 EOL.
