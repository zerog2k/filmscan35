"""Widget tests for the Qt preview (offscreen)."""
from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from filmscan.ui.preview import (  # noqa: E402
    MAX_ZOOM,
    MIN_ZOOM,
    PreviewView,
    wheel_zoom_factor,
)


def rgb(value=20, shape=(8, 12, 3)):
    return np.full(shape, value, dtype=np.uint8)


class TestWheelFactor:
    def test_one_notch_is_one_zoom_step(self):
        assert wheel_zoom_factor(120, 0) == pytest.approx(1.25)
        assert wheel_zoom_factor(-120, 0) == pytest.approx(0.8)

    def test_trackpad_pixel_delta(self):
        assert wheel_zoom_factor(0, 50) == pytest.approx(1.25)

    def test_no_delta_is_neutral(self):
        assert wheel_zoom_factor(0, 0) == 1.0


class TestPreviewView:
    @pytest.fixture
    def view(self, qtbot):
        view = PreviewView()
        qtbot.addWidget(view)
        view.resize(400, 300)
        view.show()
        qtbot.wait(10)
        return view

    def test_frame_is_converted_and_shown(self, view):
        image = np.zeros((8, 12, 3), np.uint8)
        image[:, :6] = (255, 0, 0)
        view.set_frame(image)
        assert view.canvas.frame_size == (12, 8)
        pixmap = view.canvas._item.pixmap()
        assert (pixmap.width(), pixmap.height()) == (12, 8)
        color = pixmap.toImage().pixelColor(0, 0)
        assert (color.red(), color.green(), color.blue()) == (255, 0, 0)

    def test_qimage_copies_the_numpy_buffer(self, view):
        image = rgb(20)
        view.set_frame(image)
        image[:] = 0  # the caller reuses its buffer
        color = view.canvas._item.pixmap().toImage().pixelColor(0, 0)
        assert color.red() == 20

    def test_odd_width_keeps_the_pixels(self, view):
        image = np.zeros((4, 13, 3), np.uint8)
        image[:, 12] = (10, 20, 30)  # last pixel of each row
        view.set_frame(image)
        color = view.canvas._item.pixmap().toImage().pixelColor(12, 0)
        assert (color.red(), color.green(), color.blue()) == (10, 20, 30)

    def test_invalid_shape_raises(self, view):
        with pytest.raises(ValueError):
            view.set_frame(np.zeros((8, 12), np.uint8))
        with pytest.raises(ValueError):
            view.set_frame(np.zeros((8, 12, 4), np.uint8))

    def test_empty_frame_is_ignored(self, view):
        view.set_frame(np.zeros((0, 0, 3), np.uint8))
        assert view.canvas.frame_size is None

    def test_zebra_toggle_recolors_clipped_pixels(self, view):
        view.set_frame(np.full((8, 12, 3), 255, dtype=np.uint8))
        view.set_zebra(True)
        image = view.canvas._item.pixmap().toImage()
        colors = {
            image.pixelColor(x, y).getRgb()[:3]
            for x in range(12)
            for y in range(8)
        }
        assert (255, 0, 0) in colors
        view.set_zebra(False)
        image = view.canvas._item.pixmap().toImage()
        colors = {
            image.pixelColor(x, y).getRgb()[:3]
            for x in range(12)
            for y in range(8)
        }
        assert colors == {(255, 255, 255)}

    def test_title_labels_what_is_shown(self, view):
        assert view.title_label.text() == "Preview"
        view.set_title("Preview Capture")
        assert view.title_label.text() == "Preview Capture"

    def test_zoom_label_sits_left_of_the_fit_buttons(self, view):
        view.set_frame(rgb())
        assert view.title_label.x() < view.zoom_label.x() < view.fit_button.x()

    def test_fit_and_100_percent(self, view):
        view.set_frame(np.zeros((800, 1000, 3), np.uint8))
        assert view.canvas.zoom < 1.0  # fitted into the 400x300 window
        view.show_100()
        assert view.canvas.zoom == pytest.approx(1.0)
        view.fit()
        assert view.canvas.zoom < 1.0

    def test_fit_is_clamped_to_max_zoom(self, view):
        view.set_frame(rgb(shape=(2, 3, 3)))
        assert view.canvas.zoom == MAX_ZOOM

    def test_zoom_is_clamped(self, view):
        view.set_frame(rgb())
        view.canvas.set_zoom(100.0)
        assert view.canvas.zoom == MAX_ZOOM
        view.canvas.set_zoom(0.001)
        assert view.canvas.zoom == MIN_ZOOM

    def test_placeholder_clears_the_frame(self, view):
        view.set_frame(rgb())
        view.set_placeholder("No captures")
        assert view.canvas.frame_size is None
        assert view.canvas._item.pixmap().isNull()

    def test_zoom_readout_updates(self, view):
        view.set_frame(rgb())
        view.show_100()
        assert view.zoom_label.text() == "100%"
