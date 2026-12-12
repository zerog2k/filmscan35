"""Save dialog for the persistent capture queue (Qt)."""
from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import Callable, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from filmscan.naming import (
    DEFAULT_PATTERN,
    expand_pattern,
    normalize_extension,
    plan_save,
)
from filmscan.session import CaptureQueue
from filmscan.ui.helpers import plan_example_names

logger = logging.getLogger(__name__)


def _inline_row(primary, *buttons) -> QHBoxLayout:
    """A field row whose primary widget expands and buttons keep their size."""
    row = QHBoxLayout()
    row.addWidget(primary, 1)
    for button in buttons:
        row.addWidget(button)
    return row


@dataclasses.dataclass
class SaveSettings:
    """The save dialog's in-memory state, kept for the whole app session."""

    folder: str = ""
    pattern: str = DEFAULT_PATTERN
    format: str = "png"
    quality: int = 85
    #: Last accepted filename of a Save one (without extension).
    last_name: str = ""

    @classmethod
    def default(cls) -> "SaveSettings":
        pictures = Path.home() / "Pictures"
        folder = pictures if pictures.is_dir() else Path.home()
        return cls(folder=str(folder))


class SaveDialog(QDialog):
    """Ask where to write the captures.

    With several captures it asks for a filename pattern; for a single capture
    (Save one) it asks for one filename with a browse button.
    """

    def __init__(
        self,
        parent: Optional[QWidget],
        queue: CaptureQueue,
        settings: Optional[SaveSettings] = None,
        on_saved: Optional[Callable[[List[Path]], None]] = None,
        captures: Optional[List] = None,
    ) -> None:
        super().__init__(parent)
        self.queue = queue
        #: The captures this dialog saves: the whole queue by default, or a
        #: subset such as the one selected in the filmstrip.
        self.captures = list(queue if captures is None else captures)
        self.settings = settings if settings is not None else SaveSettings.default()
        self._on_saved = on_saved
        self._single = len(self.captures) == 1
        self.setWindowTitle("Save capture" if self._single else "Save captures")
        self.setModal(True)
        self.setMinimumWidth(560)

        self._build()
        self._update_quality_state()
        self._validate()
        self.pattern_edit.setFocus()
        self.pattern_edit.selectAll()

    # -- layout -------------------------------------------------------------
    def _build(self) -> None:
        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.folder_edit = QLineEdit(self.settings.folder)
        self.folder_edit.setToolTip("Folder the image is written to")
        self.browse_button = QPushButton("Browse...")
        self.browse_button.setToolTip("Choose the output folder")
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(self.browse_button)
        form.addRow("Folder", folder_row)

        self.pattern_edit = QLineEdit(self.settings.pattern)
        if self._single:
            self.pattern_edit.setText(self.settings.last_name or "")
            self.pattern_edit.setToolTip(
                "File name without extension; existing files are never overwritten"
            )
            form.addRow("Filename", _inline_row(self.pattern_edit, self._file_browse_button()))
        else:
            self.pattern_edit.setToolTip(
                "Filename pattern: NNN or {n:03d} is the counter run"
            )
            form.addRow("Filename pattern", self.pattern_edit)

        self.format_combo = QComboBox()
        self.format_combo.addItems(["png", "jpg"])
        self.format_combo.setCurrentText(self.settings.format)
        self.format_combo.setToolTip(
            "Output format: PNG is lossless, JPEG is smaller"
        )
        form.addRow("Format", self.format_combo)

        self.quality_label = QLabel("JPEG quality")
        self.quality_slider = QSlider(Qt.Orientation.Horizontal)
        self.quality_slider.setRange(1, 100)
        self.quality_slider.setValue(self.settings.quality)
        self.quality_slider.setToolTip(
            "JPEG quality (1-100); PNG is lossless and ignores it"
        )
        self.quality_value = QLabel(str(self.settings.quality))
        self.quality_slider.valueChanged.connect(self._on_quality_changed)
        quality_row = QHBoxLayout()
        quality_row.addWidget(self.quality_slider, 1)
        quality_row.addWidget(self.quality_value)
        form.addRow(self.quality_label, quality_row)

        layout.addLayout(form)

        self.example_label = QLabel("")
        self.example_label.setWordWrap(True)
        self.example_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.example_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.save_button = self.button_box.button(
            QDialogButtonBox.StandardButton.Save
        )
        self.save_button.setToolTip(
            "Write the %d queued capture%s now"
            % (len(self.captures), "" if len(self.captures) == 1 else "s")
        )
        self.button_box.button(
            QDialogButtonBox.StandardButton.Cancel
        ).setToolTip("Close without saving")
        layout.addWidget(self.button_box)

        self.browse_button.clicked.connect(self._browse)
        self.button_box.accepted.connect(self._save)
        self.button_box.rejected.connect(self.reject)
        self.folder_edit.textChanged.connect(self._on_field_changed)
        self.pattern_edit.textChanged.connect(self._on_field_changed)
        self.format_combo.currentTextChanged.connect(self._on_format_changed)

    def _file_browse_button(self) -> QPushButton:
        self.file_browse_button = QPushButton("File...")
        self.file_browse_button.setToolTip("Choose the output file")
        self.file_browse_button.clicked.connect(self._browse_file)
        return self.file_browse_button

    # -- validation ---------------------------------------------------------
    def _on_field_changed(self, *_args) -> None:
        self._validate()

    def _on_format_changed(self, *_args) -> None:
        self._update_quality_state()
        self._validate()

    def _on_quality_changed(self, value: int) -> None:
        self.quality_value.setText(str(int(value)))

    def _update_quality_state(self) -> None:
        # JPEG quality has no meaning for PNG (it is lossless), so the control
        # is hidden rather than disabled for PNG.
        is_jpeg = self._extension() in (".jpg", ".jpeg")
        self.quality_label.setVisible(is_jpeg)
        self.quality_slider.setVisible(is_jpeg)
        self.quality_value.setVisible(is_jpeg)

    def _extension(self) -> str:
        try:
            return normalize_extension(self.format_combo.currentText())
        except ValueError:
            return ""

    def _validate(self) -> bool:
        """Update the example label and the Save button; return validity."""
        try:
            folder_text = self.folder_edit.text().strip()
            if not folder_text:
                raise ValueError("choose an output folder")
            folder = Path(folder_text).expanduser()
            if folder.exists() and not folder.is_dir():
                raise ValueError("%s is not a folder" % folder)

            extension = self._extension()
            if not extension:
                raise ValueError("choose an output format (png or jpg)")

            count = len(self.captures)
            if count == 0:
                raise ValueError("there are no captures to save")

            if self._single:
                target = self._single_target(folder, extension)
                self.example_label.setText("Saves as: %s" % target.name)
                self.example_label.setStyleSheet("color: #206020;")
                self.save_button.setEnabled(True)
                return True

            pattern = self.pattern_edit.text()
            # expand_pattern is the single source of truth for token syntax.
            stem = expand_pattern(pattern, 1)
            if "/" in stem or "\\" in stem:
                raise ValueError(
                    "filename pattern must not contain path separators"
                )

            examples = plan_example_names(folder, pattern, extension, count)
            names = ", ".join(path.name for path in examples)
            if count > len(examples):
                names += ", ..."
            self.example_label.setText("Example: %s" % names)
            self.example_label.setStyleSheet("color: #206020;")
            self.save_button.setEnabled(True)
            return True
        except (ValueError, OSError) as exc:
            self.example_label.setText("ERROR: %s" % exc)
            self.example_label.setStyleSheet("color: #b00020;")
            self.save_button.setEnabled(False)
            return False

    def _single_target(self, folder: Path, extension: str) -> Path:
        """The chosen file for Save one, numbered up if it already exists."""
        text = self.pattern_edit.text().strip()
        if not text:
            raise ValueError("enter a filename")
        if "/" in text or "\\" in text:
            raise ValueError("the filename must not contain path separators")
        if Path(text).suffix.lower() in (".png", ".jpg", ".jpeg"):
            text = text[: -len(Path(text).suffix)]
        candidate = folder / (text + extension)
        index = 1
        while candidate.exists():
            candidate = folder / ("%s_%d%s" % (text, index, extension))
            index += 1
        return candidate

    # -- actions ------------------------------------------------------------
    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "Choose the output folder",
            self.folder_edit.text() or str(Path.home()),
        )
        if folder:
            self.folder_edit.setText(folder)

    def _browse_file(self) -> None:
        chosen, _filter = QFileDialog.getSaveFileName(
            self,
            "Choose the output file",
            str(
                Path(self.folder_edit.text() or Path.home())
                / (self.pattern_edit.text().strip() or "scan")
            ),
            "Images (*.png *.jpg *.jpeg)",
        )
        if not chosen:
            return
        path = Path(chosen)
        self.folder_edit.setText(str(path.parent))
        self.pattern_edit.setText(path.stem)
        if path.suffix.lower() in (".png", ".jpg", ".jpeg"):
            self.format_combo.setCurrentText(path.suffix.lower().lstrip(".").replace("jpeg", "jpg"))

    def _save(self) -> None:
        if not self._validate():
            return
        folder = Path(self.folder_edit.text().strip()).expanduser()
        pattern = self.pattern_edit.text()
        extension = self._extension()
        quality = (
            int(self.quality_slider.value())
            if extension in (".jpg", ".jpeg")
            else 85
        )
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if self._single:
                # Re-plan at save time: the file may have appeared since
                # validation, and an existing file is never overwritten.
                names = [self._single_target(folder, extension)]
            else:
                # Re-plan at save time: files may have appeared since validation.
                names = plan_save(folder, pattern, extension, len(self.captures))
            written = self.queue.save_images(
                folder,
                names,
                extension=extension,
                quality=quality,
                captures=self.captures,
            )
        except Exception as exc:  # show the exact reason to the user
            logger.exception("saving captures failed")
            QMessageBox.critical(
                self,
                "Save failed",
                "Could not save the captures:\n\n%s" % exc,
            )
            return

        # Remember the accepted values for the rest of the session.
        self.settings.folder = str(folder)
        self.settings.pattern = pattern
        if self._single:
            self.settings.last_name = Path(names[0]).stem
        self.settings.format = self.format_combo.currentText()
        self.settings.quality = int(self.quality_slider.value())

        if self._on_saved is not None:
            try:
                self._on_saved(written)
            except Exception:
                logger.exception("save completion callback failed")
        self.accept()
