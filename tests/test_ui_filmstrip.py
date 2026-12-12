"""Widget tests for the Qt filmstrip (offscreen)."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QKeySequence  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QLineEdit, QMessageBox  # noqa: E402

from fakes import frame  # noqa: E402
from filmscan.session import CaptureQueue  # noqa: E402
from filmscan.ui.filmstrip import Filmstrip  # noqa: E402


class Recorder:
    def __init__(self) -> None:
        self.selected: list = []
        self.status: list = []
        self.queue_changed = 0

    def on_queue_changed(self) -> None:
        self.queue_changed += 1


@pytest.fixture
def strip(qtbot, tmp_path):
    queue = CaptureQueue(tmp_path / "captures")
    recorder = Recorder()
    strip = Filmstrip(
        queue,
        on_select=lambda index, _capture: recorder.selected.append(index),
        on_status=recorder.status.append,
        on_queue_changed=recorder.on_queue_changed,
    )
    strip.recorder = recorder
    qtbot.addWidget(strip)
    strip.show()
    qtbot.wait(10)
    return strip


def test_add_capture_inserts_a_row(strip):
    capture = strip.add_capture(frame())
    assert strip.list.count() == 1
    assert strip.count_label.text() == "1 capture"
    assert strip.queue[0] is capture


def test_transform_selected_rotates_and_reselects(strip):
    strip.add_capture(frame())
    strip.list.setCurrentRow(0)
    assert strip.transform_selected("rotate") is True
    assert strip.queue[0].image.shape == (12, 8, 3)
    assert strip.list.currentRow() == 0
    assert strip.recorder.selected[-1] == 0


def test_transform_selected_without_a_selection_does_nothing(strip):
    strip.add_capture(frame())
    assert strip.transform_selected("rotate") is False
    assert strip.queue[0].image.shape == (8, 12, 3)


def test_selecting_emits_the_index(strip):
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(1)
    assert strip.recorder.selected == [1]


def test_remove_selected(strip):
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(0)
    strip.remove_selected()
    assert len(strip.queue) == 1
    assert strip.list.count() == 1
    assert strip.count_label.text() == "1 capture"


def test_remove_without_selection_only_reports(strip):
    strip.add_capture(frame())
    strip.remove_selected()
    assert strip.recorder.status == ["select a capture first"]
    assert len(strip.queue) == 1


def test_clear_asks_for_confirmation(strip, monkeypatch):
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.clear()
    assert len(strip.queue) == 0
    assert strip.list.count() == 0
    assert strip.recorder.queue_changed == 1


def test_clear_can_be_cancelled(strip, monkeypatch):
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.No,
    )
    strip.add_capture(frame())
    strip.clear()
    assert len(strip.queue) == 1


def test_clear_selection(strip):
    strip.add_capture(frame())
    strip.list.setCurrentRow(0)
    strip.clear_selection()
    assert strip.selected_index() is None


def test_delete_key_removes_the_selected_capture(strip, qtbot):
    strip.add_capture(frame())
    strip.list.setCurrentRow(0)
    strip.list.setFocus()
    qtbot.keyClick(strip.list, Qt.Key.Key_Delete)
    assert len(strip.queue) == 0


def test_delete_key_does_not_fire_from_another_widget(strip, qtbot):
    strip.add_capture(frame())
    strip.list.setCurrentRow(0)
    edit = QLineEdit()
    qtbot.addWidget(edit)
    edit.setText("hello")
    edit.show()
    edit.setFocus()
    qtbot.keyClick(edit, Qt.Key.Key_Backspace)
    assert len(strip.queue) == 1  # the capture survived


def test_save_dialog_is_a_singleton(strip, qtbot):
    strip.add_capture(frame())
    strip.save_all()
    dialog = strip._save_dialog
    assert dialog is not None and dialog.isVisible()
    strip.save_all()
    assert strip._save_dialog is dialog
    dialog.reject()
    qtbot.waitUntil(lambda: strip._save_dialog is None, timeout=2000)


def test_save_one_scopes_the_dialog_to_the_selection(strip, qtbot):
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(1)
    strip.save_one()
    dialog = strip._save_dialog
    assert dialog is not None
    assert len(dialog.captures) == 1
    assert dialog.captures[0] is strip.queue[1]
    assert dialog.windowTitle() == "Save capture"
    dialog.reject()
    qtbot.waitUntil(lambda: strip._save_dialog is None, timeout=2000)


def test_save_one_without_a_selection_reports(strip):
    strip.add_capture(frame())
    strip.clear_selection()
    strip.save_one()
    assert strip.recorder.status[-1] == "select a capture first"
    assert strip._save_dialog is None


def test_refresh_keeps_the_selection_without_reemitting(strip):
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(1)
    emitted = len(strip.recorder.selected)
    strip.refresh()
    assert strip.selected_index() == 1
    assert len(strip.recorder.selected) == emitted  # no duplicate emission


def test_removing_the_last_row_reselects_the_neighbour(strip):
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(1)
    strip.remove_selected()
    assert len(strip.queue) == 1
    assert strip.selected_index() == 0


def test_context_menu_enable_states(strip):
    from PySide6.QtWidgets import QMenu

    def states():
        menu = QMenu()
        strip._prepare_menu(menu)
        return [
            action.isEnabled()
            for action in menu.actions()
            if not action.isSeparator()
        ]

    # undo, remove, clear, save one, save all
    assert states() == [False, False, False, False, False]  # nothing selected, no items
    strip.add_capture(frame())
    strip.list.setCurrentRow(0)
    assert states() == [False, True, True, True, True]
    strip.remove_selected()
    assert states() == [True, False, False, False, False]


def test_remove_reports_the_removed_row(strip):
    for value in range(3):
        strip.add_capture(frame(value))
    strip.list.setCurrentRow(1)
    strip.remove_selected()
    assert strip.recorder.status[-1] == "removed capture 2 - Undo available"


def test_undo_restores_row_count_and_selection(strip):
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(0)
    strip.remove_selected()
    assert strip.list.count() == 1
    assert strip.recorder.selected[-1] == 0

    strip.undo_remove()

    assert len(strip.queue) == 2
    assert strip.list.count() == 2
    assert strip.count_label.text() == "2 captures"
    assert strip.selected_index() == 0
    assert strip.recorder.selected[-1] == 0
    assert strip.recorder.status[-1] == "restored capture 1"
    assert int(strip.queue[0].image[0, 0, 0]) == 20
    assert int(strip.queue[1].image[0, 0, 0]) == 30


def test_undo_button_is_disabled_with_an_empty_stack(strip):
    assert not strip.undo_button.isEnabled()
    strip.add_capture(frame())
    strip.list.setCurrentRow(0)
    strip.remove_selected()
    assert strip.undo_button.isEnabled()
    strip.undo_remove()
    assert not strip.undo_button.isEnabled()


def test_undo_shortcut_is_scoped_to_the_list(strip, qtbot):
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(0)
    strip.remove_selected()
    sequence = QKeySequence(QKeySequence.StandardKey.Undo)

    edit = QLineEdit()
    qtbot.addWidget(edit)
    edit.setText("hello")
    edit.show()
    edit.setFocus()
    QTest.keySequence(edit, sequence)
    assert len(strip.queue) == 1  # the text field keeps its own undo

    strip.list.setFocus()
    QTest.keySequence(strip.list, sequence)
    assert len(strip.queue) == 2


def test_undo_shortcut_with_an_empty_stack_does_nothing(strip):
    strip.add_capture(frame())
    strip.list.setFocus()
    QTest.keySequence(
        strip.list, QKeySequence(QKeySequence.StandardKey.Undo)
    )
    assert len(strip.queue) == 1
    assert strip.recorder.status[-1] == "nothing to undo"


def test_undo_with_a_missing_trash_file_reports_and_drops(strip):
    strip.add_capture(frame())
    strip.list.setCurrentRow(0)
    strip.remove_selected()
    removed = strip._undo[-1]
    for path in removed.trash_dir.iterdir():
        path.unlink()

    strip.undo_remove()

    assert strip._undo == []
    assert len(strip.queue) == 0
    assert strip.list.count() == 0
    assert strip.recorder.status[-1].startswith("ERROR: could not restore")


def test_undo_stack_is_capped(strip):
    for value in range(11):
        strip.add_capture(frame(value))
    for _ in range(11):
        strip.list.setCurrentRow(0)
        strip.remove_selected()
    assert len(strip._undo) == 10
    assert len(list(strip.queue.trash_dir.iterdir())) == 10


def test_clear_resets_the_undo_stack(strip, monkeypatch):
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    strip.add_capture(frame())
    strip.add_capture(frame(30))
    strip.list.setCurrentRow(0)
    strip.remove_selected()
    assert strip._undo

    strip.clear()

    assert strip._undo == []
    assert not strip.undo_button.isEnabled()


def test_undo_is_not_offered_after_a_restart(qtbot, tmp_path):
    first = Filmstrip(CaptureQueue(tmp_path / "captures"))
    qtbot.addWidget(first)
    first.add_capture(frame())
    first.list.setCurrentRow(0)
    first.remove_selected()
    assert first.queue.trash_dir.is_dir()

    restarted = Filmstrip(CaptureQueue(tmp_path / "captures"))
    qtbot.addWidget(restarted)

    assert restarted._undo == []
    assert not restarted.undo_button.isEnabled()

