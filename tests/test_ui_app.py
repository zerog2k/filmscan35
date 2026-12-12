"""Smoke tests for the PySide6 main window (offscreen)."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from filmscan import __version__  # noqa: E402
from filmscan.session import CaptureQueue  # noqa: E402
from filmscan.ui.mainwindow import MainWindow  # noqa: E402


@pytest.fixture
def window(qtbot, keep_app_alive, tmp_path):
    window = MainWindow(capture_queue=CaptureQueue(tmp_path / "captures"))
    qtbot.addWidget(window)
    yield window
    if window.worker.isRunning():
        window.worker.request_stop()
        assert window.worker.wait(3000)


def test_main_window_builds(window):
    assert window.windowTitle() == "35mm Film Scanner v%s" % __version__
    assert window.minimumWidth() == 960
    assert window.minimumHeight() == 640
    assert window.centralWidget() is not None


def test_main_window_shows(window):
    window.show()
    assert window.isVisible()
