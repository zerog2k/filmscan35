"""Qt main window: toolbar, preview, advanced panel and worker wiring."""
from __future__ import annotations

import logging
import queue
from typing import Any, Optional

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QAction,
    QColor,
    QIcon,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from filmscan import __version__ as FILMSCAN_VERSION
from filmscan.registers import FilmMode
from filmscan.session import CaptureQueue

from filmscan.ui.controls import AdvancedPanel
from filmscan.ui import theme
from filmscan.ui.filmstrip import Filmstrip
from filmscan.ui.modes import (
    MODE_DISPLAY,
    MODE_LABELS,
    MODE_ORDER,
    capture_name,
)
from filmscan.ui.preview import PreviewView
from filmscan.ui.worker import CLOSE_TIMEOUT, FramePayload, ScannerThread

logger = logging.getLogger(__name__)

#: Status dot colors: dark shades for the light theme, bright for dark mode.
_DOT_DISCONNECTED = "#8B0000"
_DOT_CONNECTED = "#006400"
_DOT_DISCONNECTED_DARK = "#EF5350"
_DOT_CONNECTED_DARK = "#66BB6A"


def _arrow_head(painter: QPainter, tip: QPointF, direction: tuple) -> None:
    dx, dy = direction
    length = (dx * dx + dy * dy) ** 0.5 or 1.0
    dx, dy = dx / length, dy / length
    painter.drawLine(
        tip, QPointF(tip.x() - 4 * dx - 2 * dy, tip.y() - 4 * dy + 2 * dx)
    )
    painter.drawLine(
        tip, QPointF(tip.x() - 4 * dx + 2 * dy, tip.y() - 4 * dy - 2 * dx)
    )


def _draw_orientation_icon(
    painter: QPainter, kind: str, size: int, ink: QColor
) -> None:
    center = size / 2.0
    painter.setPen(QPen(ink.lighter(160), 1.0, Qt.PenStyle.DashLine))
    if kind in ("mirror", "flip"):
        if kind == "mirror":
            painter.drawLine(QPointF(center, 2), QPointF(center, size - 2))
        else:
            painter.drawLine(QPointF(2, center), QPointF(size - 2, center))
    painter.setPen(QPen(ink, 1.6))
    if kind == "mirror":
        painter.drawLine(QPointF(center, center), QPointF(3, center))
        painter.drawLine(QPointF(center, center), QPointF(size - 3, center))
        _arrow_head(painter, QPointF(3, center), (-1, 0))
        _arrow_head(painter, QPointF(size - 3, center), (1, 0))
    elif kind == "flip":
        painter.drawLine(QPointF(center, center), QPointF(center, 3))
        painter.drawLine(QPointF(center, center), QPointF(center, size - 3))
        _arrow_head(painter, QPointF(center, 3), (0, -1))
        _arrow_head(painter, QPointF(center, size - 3), (0, 1))
    else:  # rotate: a circular arc with an arrow at its end
        # The app rotates clockwise: mirror the arc so the arrow follows the
        # turn, then turn the whole glyph 90 degrees clockwise so the arrow
        # sits at 12 o'clock like the usual "rotate right" symbol.
        painter.save()
        painter.translate(center, center)
        painter.rotate(90)
        painter.translate(-center, -center)
        painter.translate(size, 0)
        painter.scale(-1, 1)
        painter.drawArc(QRectF(4, 4, size - 8, size - 8), 60 * 16, 300 * 16)
        radius = (size - 8) / 2.0
        tip = QPointF(center + radius, center)
        _arrow_head(painter, tip, (0, -1))
        painter.restore()


def _orientation_icon(kind: str, size: int = 20) -> QIcon:
    """Draw an orientation icon - the project ships no image assets."""
    app = QApplication.instance()
    ink = (
        app.palette().color(QPalette.ColorRole.WindowText)
        if app is not None
        else QColor("#202020")
    )
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _draw_orientation_icon(painter, kind, size, ink)
    finally:
        painter.end()
    return QIcon(pixmap)


def _status_separator() -> QFrame:
    """A vertical rule between the status-bar sections."""
    line = QFrame()
    line.setFrameShape(QFrame.Shape.VLine)
    line.setFrameShadow(QFrame.Shadow.Sunken)
    return line


class MainWindow(QMainWindow):
    """Main window: owns the worker, the preview and the capture queue."""

    #: Emitted once the worker has finished after the window was closed.
    closed = Signal()

    def __init__(
        self,
        capture_queue: Optional[CaptureQueue] = None,
        *,
        backend_factory: Optional[Any] = None,
        scanner_factory: Optional[Any] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("35mm Film Scanner v%s" % FILMSCAN_VERSION)
        self.resize(1200, 780)
        self.setMinimumSize(960, 640)

        self.commands: "queue.Queue" = queue.Queue()
        self.capture_queue = (
            capture_queue if capture_queue is not None else CaptureQueue()
        )
        self.worker = ScannerThread(
            self.commands,
            backend_factory=backend_factory,
            scanner_factory=scanner_factory,
        )

        self._connected = False
        self._connecting = False
        self._preview_running = False
        self._viewing_capture = False
        self._closing = False
        self._worker_finished = False
        self._mode = FilmMode.NEGATIVE
        self._bracket_running = False
        self._viewing_index: Optional[int] = None
        # Host-side orientation, applied to the preview and to captures.
        self._mirror = False
        self._flip = False
        self._rotation = 0
        self._busy = False
        self._busy_dots = 0

        self._watchdog = QTimer(self)
        self._watchdog.setSingleShot(True)
        self._watchdog.timeout.connect(self._on_close_watchdog)

        self._build_widgets()
        self.worker.event.connect(self._on_event)
        self.worker.capture_done.connect(self._on_capture_payload)
        self.worker.frame_ready.connect(self._on_frame_ready)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()
        # The Multi-exposure dropdown has no "off" state: hand the worker the
        # initial profile so a bracket works before the user touches anything.
        self._send("set_bracket_profile", self.advanced_panel.bracket_profile())
        self._set_connected(False)

    # -- layout -------------------------------------------------------------
    def _build_widgets(self) -> None:
        toolbar = QToolBar("Main", self)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self._on_connect)
        toolbar.addWidget(self.connect_button)
        toolbar.addSeparator()

        toolbar.addWidget(QLabel("Film:"))
        self.mode_combo = QComboBox()
        for mode in MODE_ORDER:
            self.mode_combo.addItem(MODE_LABELS[mode], mode.value)
        self.mode_combo.activated.connect(self._on_mode_changed)
        self.mode_combo.setToolTip(
            "Film type: Negative (Color), Negative (B&W) or Slide.\n"
            "Sets the sensor tuning and the host-side color pipeline."
        )
        toolbar.addWidget(self.mode_combo)

        self.preview_button = QPushButton("Start preview")
        self.preview_button.clicked.connect(self._on_preview)
        toolbar.addWidget(self.preview_button)

        self.capture_button = QPushButton("Capture")
        self.capture_button.clicked.connect(self._on_capture)
        self.capture_button.setToolTip(
            "Grab a full-resolution frame and add it to the capture queue"
        )
        toolbar.addWidget(self.capture_button)

        self.bracket_button = QPushButton("Capture bracket")
        self.bracket_button.clicked.connect(self._on_bracket_capture)
        self.bracket_button.setToolTip(
            "Capture several exposures and fuse them (settings in the "
            "Multi-exposure group)"
        )
        toolbar.addWidget(self.bracket_button)

        self.auto_button = QPushButton("Auto exposure")
        self.auto_button.clicked.connect(self._on_auto_exposure)
        self.auto_button.setToolTip(
            "Host-side one-shot: adjust the exposure until the frame is well "
            "exposed.\nThe sensor's own continuous auto-exposure is the "
            "Automatic checkbox in the Image tab."
        )
        toolbar.addWidget(self.auto_button)
        toolbar.addSeparator()

        self.mirror_button = QToolButton()
        self.mirror_button.setCheckable(True)
        self.mirror_button.setIcon(_orientation_icon("mirror"))
        self.mirror_button.setToolTip(
            "Mirror horizontally - applies to the preview and saved captures"
        )
        self.mirror_button.toggled.connect(self._on_mirror)
        self.flip_button = QToolButton()
        self.flip_button.setCheckable(True)
        self.flip_button.setIcon(_orientation_icon("flip"))
        self.flip_button.setToolTip(
            "Flip vertically - applies to the preview and saved captures"
        )
        self.flip_button.toggled.connect(self._on_flip)
        self.rotate_button = QToolButton()
        self.rotate_button.setIcon(_orientation_icon("rotate"))
        self.rotate_button.setToolTip("Rotate 90° clockwise (now 0°)")
        self.rotate_button.clicked.connect(self._rotate)
        for button in (
            self.mirror_button,
            self.flip_button,
            self.rotate_button,
        ):
            button.setIconSize(QSize(20, 20))
            toolbar.addWidget(button)

        toolbar.addSeparator()
        self.zebra_action = QAction("Zebra", self)
        self.zebra_action.setCheckable(True)
        self.zebra_action.setToolTip(
            "Paint red stripes over clipped pixels in the preview"
        )
        self.zebra_action.toggled.connect(self._toggle_zebra)
        toolbar.addAction(self.zebra_action)

        spacer = QWidget()
        spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        toolbar.addWidget(spacer)

        self.advanced_action = QAction("Advanced", self)
        self.advanced_action.setCheckable(True)
        self.advanced_action.toggled.connect(self._toggle_advanced)
        self.advanced_action.setToolTip("Show or hide the advanced sensor controls")
        toolbar.addAction(self.advanced_action)

        self.dark_action = QAction("Dark", self)
        self.dark_action.setCheckable(True)
        self.dark_action.setChecked(theme.dark_enabled())
        self.dark_action.setToolTip(
            "Force the dark color scheme (off follows the system appearance)"
        )
        self.dark_action.toggled.connect(self._toggle_dark)
        toolbar.addAction(self.dark_action)

        central = QWidget(self)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 4, 8, 0)

        self.preview = PreviewView()
        self.filmstrip = Filmstrip(
            self.capture_queue,
            on_select=self._on_capture_selected,
            on_status=self._set_message,
            on_queue_changed=self._on_queue_changed,
        )

        self.horizontal_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.horizontal_splitter.addWidget(self.preview)
        self.horizontal_splitter.addWidget(self.filmstrip)
        self.horizontal_splitter.setStretchFactor(0, 1)
        self.horizontal_splitter.setStretchFactor(1, 0)
        self.horizontal_splitter.setSizes([900, 300])

        self.advanced_panel = AdvancedPanel()
        self.advanced_panel.command.connect(self._on_advanced_command)
        self.advanced_panel.notify.connect(self._set_message)
        self.advanced_panel.bracket_changed.connect(self._on_bracket_changed)
        self.advanced_panel.hide()

        self.vertical_splitter = QSplitter(Qt.Orientation.Vertical)
        self.vertical_splitter.addWidget(self.horizontal_splitter)
        self.vertical_splitter.addWidget(self.advanced_panel)
        layout.addWidget(self.vertical_splitter)
        self.setCentralWidget(central)

        self.status_dot = QLabel("\u25cf")
        dot_font = self.status_dot.font()
        dot_font.setPointSize(13)
        self.status_dot.setFont(dot_font)
        self.connection_label = QLabel("Disconnected")
        self.busy_label = QLabel("")
        self.busy_label.setMinimumWidth(26)
        self.busy_label.setToolTip("A scanner operation is running")
        self.message_label = QLabel("ready")
        self.stats_label = QLabel("no frame")
        status = self.statusBar()
        status.addWidget(self.status_dot)
        status.addWidget(self.connection_label)
        status.addWidget(self.busy_label)
        status.addWidget(_status_separator())
        status.addWidget(self.message_label, 1)
        status.addPermanentWidget(_status_separator())
        status.addPermanentWidget(self.stats_label)

        self._busy_timer = QTimer(self)
        self._busy_timer.setInterval(250)
        self._busy_timer.timeout.connect(self._animate_busy)

        self._device_widgets = [
            self.preview_button,
            self.capture_button,
            self.bracket_button,
            self.auto_button,
        ]
        self.preview.set_placeholder("Connect the scanner to start")

    # -- toolbar callbacks --------------------------------------------------
    def _send(self, name: str, *args: Any) -> None:
        self.commands.put((name, args))

    def _on_connect(self) -> None:
        if self._connected:
            self._send("disconnect")
            self._set_message("disconnecting...")
            return
        if self._connecting:
            return
        self._connecting = True
        self.connect_button.setEnabled(False)
        self.connection_label.setText("Connecting...")
        self._set_message("opening the scanner...")
        self._send("connect")

    def _on_preview(self) -> None:
        if not self._connected:
            return
        if self._preview_running:
            self._send("stop_preview")
            self._set_message("pausing preview...")
        else:
            self._viewing_capture = False
            self.filmstrip.clear_selection()
            self.preview.set_title("Preview Capture")
            self.preview.set_placeholder("Starting preview...")
            self._set_message("starting preview...")
            self._send("start_preview")

    def _on_capture(self) -> None:
        if not self._connected or self._bracket_running:
            return
        self._send("capture")
        self._set_busy(True)
        self._set_message("capturing...")

    def _on_bracket_capture(self) -> None:
        if not self._connected:
            return
        if self._bracket_running:
            # A queued command could not be read inside the burst, so the
            # worker exposes a thread-safe cancellation method.
            self.worker.request_bracket_cancel()
            self._set_message("cancelling the bracket...")
            return
        profile = self.advanced_panel.bracket_profile()
        self._send("capture_bracket")
        self._set_busy(True)
        self._set_bracket_running(True)
        if profile is not None:
            self._set_message(
                "capturing a %d-frame bracket..." % int(profile["frames"])
            )
        else:
            self._set_message("capturing a bracket...")

    def _on_bracket_changed(self, profile: Any) -> None:
        self._send("set_bracket_profile", profile)
        self._update_capture_button()

    def _set_bracket_running(self, running: bool) -> None:
        self._bracket_running = bool(running)
        self._update_capture_button()

    def _update_capture_button(self) -> None:
        profile = self.advanced_panel.bracket_profile()
        # A single capture is not available while a burst owns the device.
        self.capture_button.setEnabled(
            self._connected and not self._bracket_running
        )
        if self._bracket_running:
            self.bracket_button.setText("Cancel bracket")
            self.bracket_button.setToolTip(
                "Cancel the running multi-exposure bracket"
            )
        else:
            self.bracket_button.setText("Capture bracket")
            if profile is not None:
                self.bracket_button.setToolTip(
                    "Capture %d frames at different exposures and fuse them"
                    % int(profile["frames"])
                )
            else:
                self.bracket_button.setToolTip(
                    "Capture several exposures and fuse them"
                )
        self.bracket_button.setEnabled(self._connected)

    def _on_auto_exposure(self) -> None:
        if not self._connected:
            return
        self._send("auto_exposure")
        self._set_busy(True)
        self._set_message("auto exposure...")

    # -- orientation --------------------------------------------------------
    def _on_mirror(self, checked: bool) -> None:
        self._mirror = bool(checked)
        self._send_orientation()
        self._transform_selected("mirror")

    def _on_flip(self, checked: bool) -> None:
        self._flip = bool(checked)
        self._send_orientation()
        self._transform_selected("flip")

    def _rotate(self) -> None:
        self._rotation = (self._rotation + 90) % 360
        self.rotate_button.setToolTip(
            "Rotate 90° clockwise (now %d°)" % self._rotation
        )
        self._send_orientation()
        self._transform_selected("rotate")

    def _send_orientation(self) -> None:
        self._send("set_orientation", self._mirror, self._flip, self._rotation)

    def _transform_selected(self, operation: str) -> None:
        """Apply an orientation operation to the selected queued capture too."""
        if self.filmstrip.selected_index() is not None:
            self.filmstrip.transform_selected(operation)

    def _toggle_zebra(self, enabled: bool) -> None:
        """Show or hide the clipping overlay on the preview."""
        self.preview.set_zebra(bool(enabled))

    def _toggle_dark(self, enabled: bool) -> None:
        """Force the dark palette or return to the platform appearance."""
        app = QApplication.instance()
        if app is not None:
            theme.apply_dark(app, bool(enabled))
            self._refresh_orientation_icons()
            self._update_status_dot()
        theme.set_dark_enabled(bool(enabled))

    def _refresh_orientation_icons(self) -> None:
        """Redraw the orientation icons for the current palette."""
        self.mirror_button.setIcon(_orientation_icon("mirror"))
        self.flip_button.setIcon(_orientation_icon("flip"))
        self.rotate_button.setIcon(_orientation_icon("rotate"))

    def _update_status_dot(self) -> None:
        dark = self.dark_action.isChecked() if hasattr(self, "dark_action") else False
        if self._connected:
            color = _DOT_CONNECTED_DARK if dark else _DOT_CONNECTED
        else:
            color = _DOT_DISCONNECTED_DARK if dark else _DOT_DISCONNECTED
        self.status_dot.setStyleSheet("color: %s" % color)

    def _reset_orientation_controls(self) -> None:
        """Return the orientation buttons (and the live transform) to normal.

        Called when leaving the live preview or moving to another capture: the
        button state describes the preview, not the stored image.
        """
        if not (self._mirror or self._flip or self._rotation):
            return
        for button in (self.mirror_button, self.flip_button):
            blocked = button.blockSignals(True)
            try:
                button.setChecked(False)
            finally:
                button.blockSignals(blocked)
        self._mirror = False
        self._flip = False
        self._rotation = 0
        self.rotate_button.setToolTip("Rotate 90° clockwise (now 0°)")
        self._send("set_orientation", False, False, 0)

    def _on_mode_changed(self, index: int) -> None:
        mode_value = self.mode_combo.itemData(index)
        if mode_value is None:
            return
        mode = FilmMode(mode_value)
        self._mode = mode
        self._send("apply_mode", mode.value)
        self._set_message("film mode: %s" % MODE_LABELS[mode])

    def _toggle_advanced(self, checked: bool) -> None:
        self.advanced_panel.setVisible(checked)
        if checked:
            sizes = self.vertical_splitter.sizes()
            total = sum(sizes) or 1
            self.vertical_splitter.setSizes(
                [int(total * 0.7), int(total * 0.3)]
            )

    @Slot(str, object)
    def _on_advanced_command(self, name: str, args: tuple) -> None:
        self._send(name, *args)
        if name == "calibrate_flat":
            self._set_busy(True)

    # -- worker -> UI -------------------------------------------------------
    @Slot(str, object)
    def _on_event(self, kind: str, payload: Any) -> None:
        if kind == "status":
            if str(payload) == "bracket cancelled":
                self._set_bracket_running(False)
                self._set_busy(False)
            self._set_message(str(payload))
        elif kind == "error":
            logger.warning("worker error: %s", payload)
            if self._bracket_running:
                self._set_bracket_running(False)
            self._set_busy(False)
            self._set_message("ERROR: %s" % payload)
        elif kind == "bracket":
            # Progress also arrives for a bracket started by the physical
            # button, so adopt the running state here.
            self._set_busy(True)
            self._set_bracket_running(True)
            self._set_message(
                "bracket frame %d/%d (EV %s)"
                % (
                    int(payload.get("index", 0)),
                    int(payload.get("total", 0)),
                    _format_ev(payload.get("ev", 0.0)),
                )
            )
        elif kind == "device":
            self._set_connected(bool(payload))
            if not payload:
                self._set_bracket_running(False)
                self._set_busy(False)
        elif kind == "preview":
            self._set_preview_running(bool(payload))
        elif kind == "flat":
            self._set_busy(False)
            self.advanced_panel.set_flat_state(
                True,
                int(payload.get("width", 0)),
                int(payload.get("height", 0)),
            )
            self._set_message(
                "flat field calibrated (%dx%d)"
                % (payload.get("width", 0), payload.get("height", 0))
            )
        elif kind == "aec":
            self._set_busy(False)
            self.advanced_panel.set_aec(int(payload))
        elif kind == "image_controls":
            self.advanced_panel.set_image_controls(payload)
        elif kind == "info":
            self.advanced_panel.set_info(_format_backend_info(payload))
        elif kind == "register":
            self.advanced_panel.set_register_result(
                _format_register_result(payload)
            )
        elif kind == "shading":
            self.advanced_panel.set_shading_state(
                bool(payload.get("enabled", False)), payload.get("strength")
            )
        else:
            logger.debug("unhandled event %r", kind)

    @Slot()
    def _on_frame_ready(self) -> None:
        payload = self.worker.take_frame()
        if payload is None or self._viewing_capture:
            return
        self._show_frame(payload)

    @Slot(object)
    def _on_capture_payload(self, payload: FramePayload) -> None:
        mode = payload.mode or self._mode.value
        metadata = {
            "width": payload.width,
            "height": payload.height,
            "mean": payload.mean,
            "std": payload.std,
            "clipped": payload.clipped,
            "fps": payload.fps,
            "timestamp": payload.timestamp,
        }
        # Bracket (or other capture-specific) data travels on the payload.
        metadata.update(payload.metadata)
        self._viewing_capture = False
        self._viewing_index = None
        self.filmstrip.clear_selection()
        self._show_frame(payload)
        self._set_bracket_running(False)
        self._set_busy(False)
        try:
            self.filmstrip.add_capture(payload.image, mode=mode, metadata=metadata)
        except Exception as exc:  # disk full, unreadable frame, ...
            logger.exception("could not add the capture to the queue")
            self._set_message("ERROR: could not store the capture: %s" % exc)
            return
        count = len(self.capture_queue)
        bracket = metadata.get("bracket")
        if bracket:
            self._set_message(
                "bracket captured %d frames  |  %d in queue"
                % (int(bracket.get("frames", 0)), count)
            )
        else:
            self._set_message(
                "captured %dx%d  |  %d in queue"
                % (payload.width, payload.height, count)
            )

    def _show_frame(self, payload: FramePayload) -> None:
        self.preview.set_title("Preview Capture")
        self.preview.set_frame(payload.image)
        self.stats_label.setText(
            "%dx%d  |  %.1f fps  |  mean %.1f  |  clip %.2f%%"
            % (
                payload.width,
                payload.height,
                payload.fps,
                payload.mean,
                payload.clipped,
            )
        )

    def _on_capture_selected(self, index: int, capture: Any) -> None:
        if index != self._viewing_index:
            # Moving through the queue starts each capture from a clean
            # orientation state: the buttons describe the live preview only.
            self._viewing_index = index
            self._reset_orientation_controls()
        self._viewing_capture = True
        if self._preview_running:
            self._send("stop_preview")
            self._set_message("preview paused for capture %d" % (index + 1))
        self.preview.set_title(capture_name(index, capture.mode))
        self.preview.set_frame(capture.image)
        height, width = capture.image.shape[:2]
        mode = MODE_DISPLAY.get(capture.mode, capture.mode or "capture")
        clipped = capture.metadata.get("clipped")
        clip_text = (
            "" if clipped is None else "  |  clip %.2f%%" % float(clipped)
        )
        self.stats_label.setText(
            "%dx%d  |  capture %d  |  %s%s"
            % (width, height, index + 1, mode, clip_text)
        )

    def _on_queue_changed(self) -> None:
        if not self.capture_queue and self._viewing_capture:
            self._viewing_capture = False
            self._viewing_index = None
            self.preview.set_title("Preview")
            self.preview.set_placeholder("No captures")
            self.stats_label.setText("no frame")

    def _set_connected(self, connected: bool) -> None:
        self._connected = connected
        self._connecting = False
        self.connection_label.setText(
            "Connected" if connected else "Disconnected"
        )
        self._update_status_dot()
        self.connect_button.setText(
            "Disconnect" if connected else "Connect"
        )
        self.connect_button.setToolTip(
            "Close the scanner connection"
            if connected
            else "Open the scanner over USB"
        )
        self.connect_button.setEnabled(True)
        for widget in self._device_widgets:
            widget.setEnabled(connected)
        # The film mode is remembered by the worker and applied on connect,
        # so it can be chosen before the scanner is plugged in.
        self.mode_combo.setEnabled(True)
        self.advanced_panel.set_connected(connected)
        if not connected:
            self._preview_running = False
            self.preview_button.setText("Start preview")
            self.preview.set_title("Preview")
            self.preview.set_placeholder("Connect the scanner to start")
            self.stats_label.setText("no frame")
            self._viewing_capture = False
            self._viewing_index = None
            self._reset_orientation_controls()
            self._set_busy(False)
        self._update_preview_button()
        self._update_capture_button()

    def _set_preview_running(self, running: bool) -> None:
        self._preview_running = running
        if running:
            self._viewing_capture = False
            self._viewing_index = None
        else:
            # Leaving the live preview also leaves its orientation state.
            self._reset_orientation_controls()
        self._update_preview_button()

    def _update_preview_button(self) -> None:
        self.preview_button.setText(
            "Stop preview" if self._preview_running else "Start preview"
        )
        self.preview_button.setToolTip(
            "Stop the live preview"
            if self._preview_running
            else "Start the live preview"
        )

    def _set_message(self, message: str) -> None:
        self.message_label.setText(str(message))

    def _set_busy(self, busy: bool) -> None:
        """Show the animated activity indicator next to the connection state."""
        self._busy = bool(busy)
        if self._busy:
            self._busy_dots = 1
            self.busy_label.setText(".")
            self._busy_timer.start()
        else:
            self._busy_timer.stop()
            self.busy_label.setText("")

    def _animate_busy(self) -> None:
        self._busy_dots = self._busy_dots % 3 + 1
        self.busy_label.setText("." * self._busy_dots)

    # -- shutdown -----------------------------------------------------------
    def closeEvent(self, event) -> None:
        """Wait for the worker instead of abandoning a running QThread."""
        if self._worker_finished:
            event.accept()
            return
        if not self._closing:
            self._closing = True
            self.filmstrip.close_save_dialog()
            self.hide()
            self.worker.request_stop()
            self._watchdog.start(int(CLOSE_TIMEOUT * 1000))
        event.ignore()

    def shutdown_for_quit(self) -> None:
        """Stop the worker on a quit that bypasses closeEvent (e.g. Cmd+Q)."""
        self.filmstrip.close_save_dialog()
        self.worker.request_stop()
        if not self.worker.wait(int(CLOSE_TIMEOUT * 1000)):
            logger.warning(
                "scanner worker did not stop within %.0f s", CLOSE_TIMEOUT
            )

    @Slot()
    def _on_worker_finished(self) -> None:
        self._worker_finished = True
        self._watchdog.stop()
        if self._closing:
            self.close()
            # Closing an already hidden window does not emit
            # lastWindowClosed, so the owner quits the app explicitly.
            self.closed.emit()

    @Slot()
    def _on_close_watchdog(self) -> None:
        logger.warning(
            "scanner worker did not stop within %.0f s", CLOSE_TIMEOUT
        )


def _format_ev(value: Any) -> str:
    ev = float(value)
    return "0" if ev == 0 else "%+.1f" % ev


def _format_backend_info(info: dict) -> str:
    lines = [
        "Backend: %s" % info.get("backend", "unknown"),
        "Class: %s" % info.get("class", "unknown"),
        "Sensor configured by driver: %s"
        % ("yes" if info.get("sensor_configured_by_driver") else "no"),
    ]
    return "\n".join(lines)


def _format_register_result(result: dict) -> str:
    target = result.get("target", "?")
    register = int(result.get("register", 0))
    value = int(result.get("value", 0))
    binary = "b%s" % format(value & 0xFF, "08b")
    if result.get("operation") == "write":
        return "wrote %s 0x%02X = 0x%02X %s" % (
            target, register, value, binary
        )
    return "%s 0x%02X = 0x%02X (%d) %s" % (
        target, register, value, value, binary
    )
