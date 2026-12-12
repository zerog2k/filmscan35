"""Wiring tests for the Qt main window (offscreen, fake scanner)."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame  # noqa: E402

from fakes import BlockingScanner, FakeBackend, FakeScanner  # noqa: E402
from filmscan.metadata import read_metadata  # noqa: E402
from filmscan.registers import FilmMode  # noqa: E402
from filmscan.session import CaptureQueue  # noqa: E402
from filmscan.ui.mainwindow import MainWindow, _format_register_result  # noqa: E402

@pytest.fixture
def make_window(qtbot, keep_app_alive, tmp_path):
    windows = []

    def factory(*, backend=None, scanner=None):
        backend = backend if backend is not None else FakeBackend()
        scanner = scanner if scanner is not None else FakeScanner()
        window = MainWindow(
            capture_queue=CaptureQueue(tmp_path / "captures"),
            backend_factory=lambda: backend,
            scanner_factory=lambda _backend: scanner,
        )
        qtbot.addWidget(window)
        window.show()
        qtbot.wait(10)
        windows.append(window)
        return window, backend, scanner

    yield factory
    for window in windows:
        if window.worker.isRunning():
            window.worker.request_stop()
            window.worker.wait(3000)


def connect(window, qtbot):
    window.connect_button.click()
    qtbot.waitUntil(
        lambda: window.connect_button.text() == "Disconnect", timeout=3000
    )


def test_auto_exposure_tooltip_does_not_claim_sensor_side(make_window):
    window, _backend, _scanner = make_window()
    tip = window.auto_button.toolTip().lower()
    assert "host-side" in tip
    # The sensor's own continuous AE is the Automatic checkbox, not this.
    assert "on the sensor" not in tip


def test_register_result_includes_binary():
    assert _format_register_result(
        {"target": "sensor", "register": 0x63, "value": 0x44, "operation": "read"}
    ) == "sensor 0x63 = 0x44 (68) b01000100"
    assert _format_register_result(
        {"target": "bridge", "register": 0x23, "value": 0x10, "operation": "write"}
    ) == "wrote bridge 0x23 = 0x10 b00010000"


def test_orientation_buttons_compose_and_send(make_window):
    window, _backend, _scanner = make_window()
    sent = []
    window._send = lambda name, *args: sent.append((name, args))
    window.mirror_button.click()
    assert sent[-1] == ("set_orientation", (True, False, 0))
    window.rotate_button.click()
    assert sent[-1] == ("set_orientation", (True, False, 90))
    window.flip_button.click()
    assert sent[-1] == ("set_orientation", (True, True, 90))
    for _ in range(3):
        window.rotate_button.click()
    assert sent[-1] == ("set_orientation", (True, True, 0))
    assert window.mirror_button.isChecked()
    assert window.flip_button.isChecked()


def test_orientation_buttons_have_icons_and_tooltips(make_window):
    window, _backend, _scanner = make_window()
    for button in (
        window.mirror_button,
        window.flip_button,
        window.rotate_button,
    ):
        assert not button.icon().isNull()
        assert button.toolTip()


def test_status_bar_has_section_separators(make_window):
    window, _backend, _scanner = make_window()
    separators = [
        widget
        for widget in window.statusBar().findChildren(QFrame)
        if widget.frameShape() == QFrame.Shape.VLine
    ]
    assert len(separators) >= 2


def test_busy_indicator_animates_and_clears(make_window, qtbot):
    window, _backend, _scanner = make_window()
    window._set_busy(True)
    assert window.busy_label.text() != ""
    assert window._busy_timer.isActive()
    qtbot.wait(300)
    assert window.busy_label.text() != ""
    window._set_busy(False)
    assert window.busy_label.text() == ""
    assert not window._busy_timer.isActive()


def test_auto_exposure_shows_activity_until_the_result(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window.auto_button.click()
    assert window.busy_label.text() != ""
    qtbot.waitUntil(lambda: window.busy_label.text() == "", timeout=3000)


def test_flat_event_updates_the_shading_state_label(make_window):
    window, _backend, _scanner = make_window()
    window._on_event("flat", {"width": 2592, "height": 1680})
    assert (
        window.advanced_panel.flat_state_label.text()
        == "Flat field loaded (2592x1680)"
    )


def test_window_title_has_the_version(make_window):
    from filmscan import __version__

    window, _backend, _scanner = make_window()
    assert __version__ in window.windowTitle()


def test_preview_title_follows_the_shown_frame(make_window, qtbot):
    window, _backend, _scanner = make_window()
    assert window.preview.title_label.text() == "Preview"
    connect(window, qtbot)
    window.capture_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 1, timeout=3000)

    window.filmstrip.list.setCurrentRow(0)
    assert window.preview.title_label.text().startswith("#001")

    window.preview_button.click()  # clears the selection again
    assert window.preview.title_label.text() == "Preview Capture"


def test_dark_action_switches_the_palette(make_window, monkeypatch):
    from filmscan.ui import theme

    saved = []
    monkeypatch.setattr(theme, "dark_enabled", lambda: False)
    monkeypatch.setattr(theme, "set_dark_enabled", saved.append)
    window, _backend, _scanner = make_window()
    app = QApplication.instance()
    original = app.palette().color(QPalette.ColorRole.Window)

    window.dark_action.setChecked(True)
    assert saved[-1] is True
    assert app.palette().color(QPalette.ColorRole.Window).lightness() < 100

    window.dark_action.setChecked(False)
    assert saved[-1] is False
    assert app.palette().color(QPalette.ColorRole.Window) == original


def test_zebra_action_toggles_the_preview(make_window):
    window, _backend, _scanner = make_window()
    assert not window.preview.canvas._zebra
    window.zebra_action.setChecked(True)
    assert window.preview.canvas._zebra
    window.zebra_action.setChecked(False)
    assert not window.preview.canvas._zebra


def test_stats_show_the_clipping_percentage(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window.capture_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 1, timeout=3000)
    assert "clip" in window.stats_label.text()


def test_orientation_applies_to_the_selected_capture(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window.capture_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 1, timeout=3000)
    window.filmstrip.list.setCurrentRow(0)

    before = window.capture_queue[0].image.shape
    window.rotate_button.click()
    after = window.capture_queue[0].image.shape
    assert after == (before[1], before[0], before[2])


def test_orientation_state_resets_when_moving_between_captures(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    for _ in range(2):
        window.capture_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 2, timeout=3000)

    window.filmstrip.list.setCurrentRow(0)
    window.mirror_button.click()
    assert window.mirror_button.isChecked()
    window.filmstrip.list.setCurrentRow(1)
    assert not window.mirror_button.isChecked()


def test_orientation_state_resets_when_preview_stops(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window.preview_button.click()
    qtbot.waitUntil(
        lambda: window.preview_button.text() == "Stop preview", timeout=3000
    )
    window.mirror_button.click()
    assert window.mirror_button.isChecked()

    window.preview_button.click()
    qtbot.waitUntil(
        lambda: window.preview_button.text() == "Start preview", timeout=3000
    )
    assert not window.mirror_button.isChecked()


def test_connect_enables_controls(make_window, qtbot):
    window, _backend, _scanner = make_window()
    assert not window.preview_button.isEnabled()

    connect(window, qtbot)
    assert window.preview_button.isEnabled()
    assert window.capture_button.isEnabled()
    assert window.auto_button.isEnabled()

    window.connect_button.click()  # disconnect
    qtbot.waitUntil(
        lambda: window.connect_button.text() == "Connect", timeout=3000
    )
    assert not window.preview_button.isEnabled()


def test_mode_chosen_before_connect_is_applied(make_window, qtbot):
    window, _backend, scanner = make_window()
    index = window.mode_combo.findData(FilmMode.SLIDE.value)
    window.mode_combo.setCurrentIndex(index)
    window.mode_combo.activated.emit(index)

    connect(window, qtbot)
    # The slide mode was applied to the scanner on connect.
    assert ("apply_mode", FilmMode.SLIDE) in scanner.calls
    assert window.mode_combo.isEnabled()


def test_preview_shows_a_frame(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)

    window.preview_button.click()
    qtbot.waitUntil(
        lambda: window.preview.canvas.frame_size is not None, timeout=3000
    )
    assert window.preview_button.text() == "Stop preview"

    window.preview_button.click()
    qtbot.waitUntil(
        lambda: window.preview_button.text() == "Start preview", timeout=3000
    )


def test_capture_updates_preview_and_status(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)

    window.capture_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 1, timeout=3000)
    assert "in queue" in window.message_label.text()
    assert window.preview.canvas.frame_size == (12, 8)
    assert "12x8" in window.stats_label.text()
    assert window.filmstrip.count_label.text() == "1 capture"


def test_selecting_a_capture_stops_preview(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window.capture_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 1, timeout=3000)

    window.preview_button.click()
    qtbot.waitUntil(
        lambda: window.preview_button.text() == "Stop preview", timeout=3000
    )
    window.filmstrip.list.setCurrentRow(0)
    qtbot.waitUntil(
        lambda: window.preview_button.text() == "Start preview", timeout=3000
    )


def test_close_waits_for_the_worker(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)

    window.close()
    assert not window.isVisible()  # hidden while the device closes
    qtbot.waitUntil(lambda: not window.worker.isRunning(), timeout=5000)


def test_close_while_a_capture_blocks(make_window, qtbot):
    scanner = BlockingScanner()
    window, _backend, _scanner = make_window(scanner=scanner)
    connect(window, qtbot)

    window.capture_button.click()
    assert scanner.entered.wait(2000)
    window.close()
    assert not window.isVisible()
    assert window.worker.isRunning()  # cooperative: waits for the capture

    scanner.release.set()
    qtbot.waitUntil(lambda: not window.worker.isRunning(), timeout=5000)


def test_close_emits_closed_after_the_worker_finishes(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    closed = []
    window.closed.connect(lambda: closed.append(True))
    window.close()
    qtbot.waitUntil(lambda: bool(closed), timeout=5000)
    assert not window.worker.isRunning()


def test_advanced_panel_commands_reach_the_worker(make_window, qtbot):
    window, _backend, scanner = make_window()
    connect(window, qtbot)
    window.advanced_action.setChecked(True)
    assert window.advanced_panel.isVisible()

    window.advanced_panel.aec_slider.set_value(16)
    window.advanced_panel.auto_exposure_check.setChecked(False)
    window.advanced_panel.apply_exposure_button.click()
    qtbot.waitUntil(
        lambda: ("set_aec", 16) in scanner.calls, timeout=3000
    )


def test_delete_key_in_the_register_entry_keeps_captures(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window.capture_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 1, timeout=3000)

    entry = window.advanced_panel.register_edit
    entry.setText("0xAB")
    entry.setFocus()
    qtbot.keyClick(entry, Qt.Key.Key_Delete)
    qtbot.keyClick(entry, Qt.Key.Key_Backspace)
    assert window.filmstrip.list.count() == 1


def test_bracket_button_stores_metadata(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window.advanced_action.setChecked(True)
    panel = window.advanced_panel

    panel.bracket_combo.setCurrentIndex(0)  # 3 frames, +/-1 EV
    qtbot.waitUntil(lambda: window.worker._bracket_profile is not None, timeout=3000)

    window.bracket_button.click()
    qtbot.waitUntil(lambda: window.filmstrip.list.count() == 1, timeout=3000)
    capture = window.capture_queue[0]
    assert capture.metadata["bracket"]["frames"] == 3
    assert capture.metadata["bracket"]["ev_offsets"] == [-1.0, 0.0, 1.0]
    # The sensor snapshot is stored with the capture and embedded in its PNG.
    assert capture.metadata["sensor"]["aec"] == 0x123
    embedded = read_metadata(capture.path.read_bytes())
    assert embedded["sensor"]["aec"] == 0x123
    assert embedded["context"]["mode"] == "negative"
    from filmscan import __version__

    assert embedded["app"]["version"] == __version__
    # The bracket button returns to its normal label once the burst is stored.
    qtbot.waitUntil(
        lambda: window.bracket_button.text() == "Capture bracket", timeout=3000
    )


def test_cancel_bracket_button_requests_a_cancel(make_window, qtbot):
    scanner = FakeScanner()
    scanner.bracket_block = True
    window, _backend, _scanner = make_window(scanner=scanner)
    connect(window, qtbot)
    window.advanced_action.setChecked(True)
    window.advanced_panel.bracket_combo.setCurrentIndex(1)
    qtbot.waitUntil(lambda: window.worker._bracket_profile is not None, timeout=3000)

    window.bracket_button.click()
    assert scanner.bracket_entered.wait(2000)
    qtbot.waitUntil(
        lambda: window.bracket_button.text() == "Cancel bracket", timeout=3000
    )
    window.bracket_button.click()  # cancel, not a second capture
    scanner.bracket_release.set()
    qtbot.waitUntil(
        lambda: window.bracket_button.text() == "Capture bracket", timeout=3000
    )
    qtbot.wait(50)
    assert window.filmstrip.list.count() == 0


def test_bracket_progress_updates_the_status_bar(make_window, qtbot):
    window, _backend, _scanner = make_window()
    connect(window, qtbot)
    window._on_event(
        "bracket",
        {"index": 2, "total": 3, "ev": 0.0, "aec": 128, "gain": 0},
    )
    assert "2/3" in window.message_label.text()
    assert window.bracket_button.text() == "Cancel bracket"
    assert window.capture_button.text() == "Capture"

    window._on_event("status", "bracket cancelled")
    assert window.bracket_button.text() == "Capture bracket"
