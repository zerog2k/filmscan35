"""Resizable, zoomable preview for Qt: a pixmap item inside a graphics view."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from filmscan.ui.helpers import apply_zebra

MIN_ZOOM = 0.1
MAX_ZOOM = 8.0
ZOOM_STEP = 1.25
BACKGROUND = "#101010"


def wheel_zoom_factor(angle_delta: int, pixel_delta: int) -> float:
    """Zoom multiplier for a wheel event.

    ``angle_delta`` is in 1/8 degree units (120 per notch).  macOS trackpads
    can send only ``pixel_delta``; it is scaled so a swipe zooms at a similar
    rate.  Pure helper, unit-tested without a widget.
    """
    if angle_delta:
        steps = angle_delta / 120.0
    elif pixel_delta:
        steps = pixel_delta / 50.0
    else:
        return 1.0
    return ZOOM_STEP**steps


def rgb_to_qimage(image: np.ndarray) -> QImage:
    """Convert an RGB uint8 array to a QImage that owns its pixels.

    QImage does not own the numpy buffer, so the result is copied before the
    array can be released.  Qt wants 32-bit aligned scanlines, so rows of
    odd-width images are padded with ``bytesPerLine`` set accordingly.
    """
    height, width = image.shape[:2]
    bytes_per_line = width * 3
    buffer = image
    if bytes_per_line % 4:
        padded = np.zeros(
            (height, bytes_per_line + 4 - bytes_per_line % 4), dtype=np.uint8
        )
        padded[:, :bytes_per_line] = image.reshape(height, bytes_per_line)
        buffer = padded
        bytes_per_line = padded.shape[1]
    qimage = QImage(
        buffer.data,
        width,
        height,
        bytes_per_line,
        QImage.Format.Format_RGB888,
    )
    return qimage.copy()


class PreviewCanvas(QGraphicsView):
    """Image view with fit/100%, wheel zoom at the cursor and drag panning."""

    zoom_changed = Signal(float)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._item = QGraphicsPixmapItem()
        self._scene.addItem(self._item)

        self._frame_size = None
        self._fit_mode = True
        self._zoom = 1.0
        self._placeholder = "No preview"
        self._fitting = False
        self._zebra = False
        self._last_image = None

        self.setBackgroundBrush(QColor(BACKGROUND))
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setTransformationAnchor(
            QGraphicsView.ViewportAnchor.AnchorUnderMouse
        )
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setViewportUpdateMode(
            QGraphicsView.ViewportUpdateMode.SmartViewportUpdate
        )

    # -- public API ---------------------------------------------------------
    def set_frame(self, image: np.ndarray) -> None:
        """Show *image* (HxWx3 RGB uint8), keeping the current zoom/pan."""
        image = np.asarray(image)
        if image.ndim != 3 or image.shape[2] != 3:
            raise ValueError(
                "preview frame must be HxWx3 RGB, got %r" % (image.shape,)
            )
        if image.shape[0] < 1 or image.shape[1] < 1:
            return
        image = np.ascontiguousarray(image, dtype=np.uint8)
        self._last_image = image
        display = apply_zebra(image) if self._zebra else image
        height, width = display.shape[:2]
        self._item.setPixmap(QPixmap.fromImage(rgb_to_qimage(display)))
        self._scene.setSceneRect(QRectF(self._item.pixmap().rect()))
        self._placeholder = ""
        if self._frame_size != (width, height):
            self._frame_size = (width, height)
            self.fit()
        else:
            self.viewport().update()

    def set_zebra(self, enabled: bool) -> None:
        """Turn the clipping overlay on or off and redraw the current frame."""
        self._zebra = bool(enabled)
        if self._last_image is not None:
            self.set_frame(self._last_image)

    def clear(self) -> None:
        """Remove the frame and show the default placeholder."""
        self._reset_image()
        self._placeholder = "No preview"
        self._notify_zoom()
        self.viewport().update()

    def set_placeholder(self, text: str) -> None:
        """Remove the frame and show *text* instead (read-only/empty state)."""
        self._reset_image()
        self._placeholder = text or "No preview"
        self._notify_zoom()
        self.viewport().update()

    def fit(self) -> None:
        """Zoom so the whole frame is visible (kept across window resizes)."""
        self._fit_mode = True
        if self._item.pixmap().isNull():
            return
        viewport = self.viewport().size()
        if viewport.width() <= 1 or viewport.height() <= 1:
            return  # not mapped yet; resizeEvent fits later
        pixmap = self._item.pixmap()
        zoom = min(
            viewport.width() / float(pixmap.width()),
            viewport.height() / float(pixmap.height()),
        )
        zoom = max(MIN_ZOOM, min(MAX_ZOOM, zoom))
        self.resetTransform()
        self.scale(zoom, zoom)
        self._zoom = zoom
        self.centerOn(self._item)
        self._notify_zoom()

    def set_zoom(self, zoom: float) -> None:
        """Set an absolute zoom factor, keeping the image center."""
        if self._frame_size is None:
            return
        self._fit_mode = False
        zoom = max(MIN_ZOOM, min(MAX_ZOOM, float(zoom)))
        self.resetTransform()
        self.scale(zoom, zoom)
        self._zoom = zoom
        self.centerOn(self._item)
        self._notify_zoom()

    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def frame_size(self):
        return self._frame_size

    # -- internals ----------------------------------------------------------
    def _reset_image(self) -> None:
        self._item.setPixmap(QPixmap())
        self._scene.setSceneRect(QRectF())
        self._frame_size = None
        self._fit_mode = True
        self._zoom = 1.0
        self._last_image = None
        self.resetTransform()

    def _notify_zoom(self) -> None:
        self.zoom_changed.emit(self._zoom)

    # -- events -------------------------------------------------------------
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._fit_mode and not self._fitting and self._frame_size is not None:
            self._fitting = True
            try:
                self.fit()
            finally:
                self._fitting = False

    def wheelEvent(self, event) -> None:
        factor = wheel_zoom_factor(event.angleDelta().y(), event.pixelDelta().y())
        if factor == 1.0 or self._frame_size is None:
            return
        target = max(MIN_ZOOM, min(MAX_ZOOM, self._zoom * factor))
        if abs(target - self._zoom) < 1e-9:
            return
        self._fit_mode = False
        step = target / self._zoom
        self.scale(step, step)
        self._zoom = target
        self._notify_zoom()
        event.accept()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            # Nearest-neighbour while dragging; smooth again on release.
            self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.fit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def drawForeground(self, painter: QPainter, rect) -> None:
        super().drawForeground(painter, rect)
        if not self._item.pixmap().isNull() or not self._placeholder:
            return
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        painter.save()
        painter.setPen(QColor("#808080"))
        painter.drawText(visible, Qt.AlignmentFlag.AlignCenter, self._placeholder)
        painter.restore()


class PreviewView(QWidget):
    """Preview canvas plus the Fit and 100% buttons."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        self.title_label = QLabel("Preview")
        header.addWidget(self.title_label)
        header.addStretch(1)
        self.zoom_label = QLabel("")
        header.addWidget(self.zoom_label)
        self.fit_button = QPushButton("Fit")
        self.percent_button = QPushButton("100%")
        header.addWidget(self.fit_button)
        header.addWidget(self.percent_button)
        layout.addLayout(header)

        self.canvas = PreviewCanvas(self)
        layout.addWidget(self.canvas, 1)

        self.fit_button.clicked.connect(self.canvas.fit)
        self.percent_button.clicked.connect(self.show_100)
        self.canvas.zoom_changed.connect(self._on_zoom)
        self.fit_button.setToolTip("Fit the whole frame in the window")
        self.percent_button.setToolTip("Show at 100% (one image pixel per point)")
        self.canvas.setToolTip("Drag to pan, scroll to zoom, double-click to fit")

    def _on_zoom(self, zoom: float) -> None:
        self.zoom_label.setText("%.0f%%" % (zoom * 100.0))

    def set_title(self, text: str) -> None:
        """Label what the preview is showing (live capture or a queue item)."""
        self.title_label.setText(str(text))

    # -- delegated API ------------------------------------------------------
    def set_frame(self, image: np.ndarray) -> None:
        self.canvas.set_frame(image)

    def clear(self) -> None:
        self.canvas.clear()

    def set_placeholder(self, text: str) -> None:
        self.canvas.set_placeholder(text)

    def set_zebra(self, enabled: bool) -> None:
        """Turn the clipping overlay on or off."""
        self.canvas.set_zebra(enabled)

    def fit(self) -> None:
        self.canvas.fit()

    def show_100(self) -> None:
        self.canvas.set_zoom(1.0)

    @property
    def zoom(self) -> float:
        return self.canvas.zoom
