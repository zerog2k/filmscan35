"""Widget tests for the Qt save dialog (offscreen)."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from fakes import frame  # noqa: E402
from filmscan.session import CaptureQueue  # noqa: E402
from filmscan.ui.savedialog import SaveDialog  # noqa: E402

import cv2  # noqa: E402
import numpy as np  # noqa: E402


@pytest.fixture
def queue(tmp_path):
    queue = CaptureQueue(tmp_path / "captures")
    queue.add(frame())
    queue.add(frame(30))
    return queue


@pytest.fixture
def dialog(qtbot, queue, tmp_path):
    saved = []
    dialog = SaveDialog(None, queue, on_saved=saved.append)
    dialog.folder_edit.setText(str(tmp_path / "out"))
    qtbot.addWidget(dialog)
    dialog.saved = saved
    return dialog


def test_valid_settings_enable_save(dialog):
    assert dialog.save_button.isEnabled()
    assert dialog.example_label.text().startswith("Example:")


def test_no_captures_disables_save(qtbot, tmp_path):
    empty = CaptureQueue(tmp_path / "empty")
    dialog = SaveDialog(None, empty)
    qtbot.addWidget(dialog)
    dialog.folder_edit.setText(str(tmp_path / "out"))
    assert not dialog.save_button.isEnabled()
    assert dialog.example_label.text().startswith("ERROR:")


def test_existing_file_as_folder_is_an_error(dialog, tmp_path):
    file_path = tmp_path / "a-file"
    file_path.write_bytes(b"x")
    dialog.folder_edit.setText(str(file_path))
    assert not dialog.save_button.isEnabled()
    assert "not a folder" in dialog.example_label.text()


def test_pattern_with_separator_is_an_error(dialog):
    dialog.pattern_edit.setText("bad/pattern")
    assert not dialog.save_button.isEnabled()


def test_quality_is_hidden_for_png_and_shown_for_jpeg(dialog):
    assert dialog.quality_slider.isHidden()
    dialog.format_combo.setCurrentText("jpg")
    assert not dialog.quality_slider.isHidden()


def test_save_writes_the_files(dialog, tmp_path):
    dialog.save_button.click()
    files = sorted((tmp_path / "out").iterdir())
    assert len(files) == 2
    assert all(path.suffix == ".png" for path in files)
    assert len(dialog.saved) == 1 and len(dialog.saved[0]) == 2


def test_a_capture_subset_saves_only_those_files(qtbot, queue, tmp_path):
    dialog = SaveDialog(None, queue, captures=[queue[1]])
    qtbot.addWidget(dialog)
    dialog.folder_edit.setText(str(tmp_path / "out"))
    dialog.pattern_edit.setText("keeper")
    assert dialog.windowTitle() == "Save capture"
    # Save one asks for a plain filename, not a pattern.
    assert dialog.example_label.text() == "Saves as: keeper.png"
    dialog.save_button.click()
    files = sorted((tmp_path / "out").iterdir())
    assert [path.name for path in files] == ["keeper.png"]
    saved = cv2.imdecode(
        np.frombuffer(files[0].read_bytes(), np.uint8), cv2.IMREAD_COLOR
    )
    assert int(saved.mean()) == 30  # the second queued capture


def test_save_one_never_overwrites(qtbot, queue, tmp_path):
    dialog = SaveDialog(None, queue, captures=[queue[0]])
    qtbot.addWidget(dialog)
    dialog.folder_edit.setText(str(tmp_path / "out"))
    dialog.pattern_edit.setText("keeper")
    dialog.save_button.click()

    again = SaveDialog(None, queue, captures=[queue[1]])
    qtbot.addWidget(again)
    again.folder_edit.setText(str(tmp_path / "out"))
    again.pattern_edit.setText("keeper")
    assert again.example_label.text() == "Saves as: keeper_1.png"
    again.save_button.click()
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [
        "keeper.png",
        "keeper_1.png",
    ]


def test_save_one_strips_a_typed_extension(qtbot, queue, tmp_path):
    dialog = SaveDialog(None, queue, captures=[queue[0]])
    qtbot.addWidget(dialog)
    dialog.folder_edit.setText(str(tmp_path / "out"))
    dialog.pattern_edit.setText("keeper.png")
    assert dialog.example_label.text() == "Saves as: keeper.png"


def test_save_one_rejects_path_separators(qtbot, queue):
    dialog = SaveDialog(None, queue, captures=[queue[0]])
    qtbot.addWidget(dialog)
    dialog.pattern_edit.setText("bad/name")
    assert not dialog.save_button.isEnabled()
    assert "separator" in dialog.example_label.text()


def test_save_as_jpeg(dialog, tmp_path):
    dialog.format_combo.setCurrentText("jpg")
    dialog.quality_slider.setValue(50)
    dialog.save_button.click()
    files = sorted((tmp_path / "out").iterdir())
    assert all(path.suffix == ".jpg" for path in files)


def test_settings_are_remembered(qtbot, queue, tmp_path):
    from filmscan.ui.savedialog import SaveSettings

    settings = SaveSettings(folder=str(tmp_path / "out"), pattern="frame_NNN")
    dialog = SaveDialog(None, queue, settings=settings)
    qtbot.addWidget(dialog)
    dialog.save_button.click()
    assert settings.folder == str(tmp_path / "out")
    assert settings.pattern == "frame_NNN"


def test_save_failure_shows_an_error(qtbot, queue, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    messages = []
    monkeypatch.setattr(
        QMessageBox,
        "critical",
        lambda *args, **kwargs: messages.append(args),
    )

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(queue, "save_images", fail)
    dialog = SaveDialog(None, queue)
    qtbot.addWidget(dialog)
    dialog.folder_edit.setText(str(tmp_path / "out"))
    dialog.save_button.click()
    assert messages and "disk full" in messages[0][2]


def test_on_saved_exception_is_swallowed(qtbot, queue, tmp_path):
    def boom(_paths):
        raise RuntimeError("callback failed")

    dialog = SaveDialog(None, queue, on_saved=boom)
    qtbot.addWidget(dialog)
    dialog.folder_edit.setText(str(tmp_path / "out"))
    dialog.save_button.click()
    assert dialog.result() == dialog.DialogCode.Accepted
