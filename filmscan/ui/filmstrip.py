"""Vertical thumbnail strip backed by the persistent capture queue (Qt)."""
from __future__ import annotations

import functools
import logging
from typing import Callable, List, Optional

import numpy as np
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from filmscan.session import Capture, CaptureQueue, RemovedCapture

from filmscan.processing import apply_orientation
from filmscan.ui.modes import capture_name
from filmscan.ui.preview import rgb_to_qimage
from filmscan.ui.savedialog import SaveDialog, SaveSettings

logger = logging.getLogger(__name__)

THUMB_WIDTH = 140
THUMB_HEIGHT = 92
#: Removals kept for undo during this session (LIFO).
MAX_UNDO = 10


class Filmstrip(QWidget):
    """Thumbnail list with Remove / Undo / Clear / Save one / Save all actions."""

    def __init__(
        self,
        queue: Optional[CaptureQueue] = None,
        *,
        on_select: Optional[Callable[[int, Capture], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        on_queue_changed: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.queue = queue if queue is not None else CaptureQueue()
        self._on_select = on_select
        self._on_status = on_status
        self._on_queue_changed = on_queue_changed
        self._refreshing = False
        self._last_emitted: Optional[int] = None
        self._undo: List[RemovedCapture] = []
        self._save_dialog: Optional[SaveDialog] = None
        # In-memory save options, kept for the whole application session.
        self._save_settings = SaveSettings.default()

        self.count_label = QLabel("")
        self._build()
        self.refresh()

    # -- layout -------------------------------------------------------------
    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        header.addWidget(QLabel("Captures"))
        header.addStretch(1)
        header.addWidget(self.count_label)
        layout.addLayout(header)

        self.list = QListWidget()
        self.list.setIconSize(QSize(THUMB_WIDTH, THUMB_HEIGHT))
        self.list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.list.setUniformItemSizes(True)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._on_context_menu)
        self.list.itemSelectionChanged.connect(self._on_selection_changed)
        self.list.setToolTip(
            "Captured frames: select one to view it, right-click for actions"
        )
        layout.addWidget(self.list, 1)

        buttons = QHBoxLayout()
        self.remove_button = QPushButton("Remove")
        self.remove_button.setToolTip(
            "Remove the selected capture from the queue (Delete)"
        )
        self.undo_button = QPushButton("Undo")
        self.undo_button.setToolTip(
            "Restore the last removed capture (Cmd+Z)"
        )
        self.clear_button = QPushButton("Clear")
        self.clear_button.setToolTip("Delete all queued captures")
        self.save_button = QPushButton("Save all")
        self.save_button.setToolTip("Save all queued captures to image files")
        buttons.addWidget(self.remove_button)
        buttons.addWidget(self.undo_button)
        buttons.addWidget(self.clear_button)
        buttons.addStretch(1)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)

        self.remove_button.clicked.connect(self.remove_selected)
        self.undo_button.clicked.connect(self.undo_remove)
        self.clear_button.clicked.connect(self.clear)
        self.save_button.clicked.connect(self.save_all)

        # Scoped to the list: a window-level shortcut would delete captures
        # while typing in a dialog or register entry.
        self.delete_shortcut = QShortcut(QKeySequence("Delete"), self.list)
        self.delete_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.delete_shortcut.activated.connect(self.remove_selected)
        self.backspace_shortcut = QShortcut(
            QKeySequence("Backspace"), self.list
        )
        self.backspace_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.backspace_shortcut.activated.connect(self.remove_selected)
        # List-scoped like Delete, so a text field keeps its own undo.
        self.undo_shortcut = QShortcut(
            QKeySequence.StandardKey.Undo, self.list
        )
        self.undo_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.undo_shortcut.activated.connect(self.undo_remove)

    # -- data ---------------------------------------------------------------
    def add_capture(
        self,
        image: np.ndarray,
        mode: str = "",
        label: str = "",
        metadata: Optional[dict] = None,
    ) -> Capture:
        """Append a capture to the queue and to the thumbnail list."""
        capture = self.queue.add(image, mode=mode, label=label, metadata=metadata)
        # Insert only the new row: rebuilding every thumbnail per capture is
        # quadratic over a session.
        self._insert_row(self.list.count(), capture)
        self.list.scrollToItem(self.list.item(self.list.count() - 1))
        self._update_count()
        self._update_buttons()
        return capture

    def refresh(self) -> None:
        """Rebuild the list from the queue, preserving the selection."""
        previous = self.selected_index()
        self._refreshing = True
        blocked = self.list.blockSignals(True)
        try:
            self.list.clear()
            for index, capture in enumerate(self.queue):
                self._insert_row(index, capture)
            if previous is not None and 0 <= previous < self.list.count():
                self._select_item(previous)
            else:
                self._last_emitted = None
        finally:
            self.list.blockSignals(blocked)
            self._refreshing = False
        self._update_count()
        self._update_buttons()

    def _insert_row(self, index: int, capture: Capture) -> None:
        self.list.addItem(
            QListWidgetItem(
                QIcon(self._make_thumbnail(capture)),
                capture_name(index, capture.mode),
            )
        )

    def _update_count(self) -> None:
        count = len(self.queue)
        self.count_label.setText(
            "%d capture%s" % (count, "" if count == 1 else "s")
        )

    def selected_index(self) -> Optional[int]:
        item = self.list.currentItem()
        if item is None or not item.isSelected():
            return None
        row = self.list.row(item)
        return row if row >= 0 else None

    def _select_item(self, index: int) -> None:
        item = self.list.item(index)
        if item is None:
            return
        self.list.setCurrentItem(item)
        self.list.scrollToItem(item)

    # -- thumbnails ---------------------------------------------------------
    @staticmethod
    def _make_thumbnail(capture: Capture) -> QPixmap:
        # The queue stores a small thumbnail; never decode the full frame just
        # to draw the strip.
        image = np.ascontiguousarray(capture.thumbnail)
        return QPixmap.fromImage(rgb_to_qimage(image)).scaled(
            THUMB_WIDTH,
            THUMB_HEIGHT,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

    # -- actions ------------------------------------------------------------
    def remove_selected(self) -> None:
        index = self.selected_index()
        if index is None:
            self._status("select a capture first")
            return
        removed_index = index
        try:
            removed = self.queue.detach(index)
        except (IndexError, OSError) as exc:
            self._status("ERROR: could not remove the capture: %s" % exc)
            self.refresh()
            return
        self._undo.append(removed)
        self._limit_undo()
        self._last_emitted = None
        self.refresh()
        if self.queue:
            index = min(removed_index, len(self.queue) - 1)
            self._select_item(index)
            self._emit_selection(index)
        else:
            self._notify_queue_changed()
        self._status(
            "removed capture %d - Undo available" % (removed_index + 1)
        )

    def transform_selected(self, operation: str) -> bool:
        """Apply one orientation operation to the selected capture, in place.

        Orientation is a host-side output transform, so a capture that is
        already in the queue is rewritten on disk (and its thumbnail
        refreshed) rather than only being shown rotated.
        """
        index = self.selected_index()
        if index is None:
            return False
        operations = {
            "mirror": lambda image: apply_orientation(image, mirror=True),
            "flip": lambda image: apply_orientation(image, flip=True),
            "rotate": lambda image: apply_orientation(image, rotation=90),
        }
        try:
            self.queue.transform(index, operations[operation])
        except (IndexError, OSError, ValueError) as exc:
            self._status("ERROR: could not transform the capture: %s" % exc)
            return False
        self.refresh()
        self._select_item(index)
        self._last_emitted = None
        self._emit_selection(index)
        self._status("%s applied to capture %d" % (operation, index + 1))
        return True

    def undo_remove(self) -> None:
        """Restore the most recently removed capture (LIFO)."""
        if not self._undo:
            self._status("nothing to undo")
            return
        removed = self._undo.pop()
        self._last_emitted = None
        try:
            self.queue.restore(removed)
        except (OSError, ValueError) as exc:
            self._status("ERROR: could not restore the capture: %s" % exc)
            self.refresh()
            return
        self.refresh()
        index = max(0, min(removed.index, len(self.queue) - 1))
        self._select_item(index)
        self._emit_selection(index)
        self._status("restored capture %d" % (index + 1))

    def _limit_undo(self) -> None:
        while len(self._undo) > MAX_UNDO:
            self.queue.discard(self._undo.pop(0))

    def clear(self) -> None:
        if not self.queue:
            return
        answer = QMessageBox.question(
            self,
            "Clear captures",
            "Remove all %d captures from the queue?\n\nThis cannot be undone."
            % len(self.queue),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.queue.clear()
        except OSError as exc:
            self._status("ERROR: could not clear the captures: %s" % exc)
            self.refresh()
            return
        self._undo.clear()
        self.refresh()
        self._notify_queue_changed()
        self._status("capture queue cleared")

    def save_one(self) -> None:
        """Save only the selected capture."""
        index = self.selected_index()
        if index is None:
            self._status("select a capture first")
            return
        self._open_save_dialog([self.queue[index]])

    def save_all(self) -> None:
        if not self.queue:
            self._status("there are no captures to save")
            return
        self._open_save_dialog(None)

    def _open_save_dialog(self, captures) -> None:
        """Open (or raise) the save dialog, scoped to *captures* or the queue."""
        if self._save_dialog is not None and self._save_dialog.isVisible():
            self._save_dialog.raise_()
            self._save_dialog.activateWindow()
            return
        dialog = SaveDialog(
            self.window(),
            self.queue,
            settings=self._save_settings,
            on_saved=self._saved,
            captures=captures,
        )
        # Delete the hidden dialog and forget exactly this instance - a newer
        # dialog may have replaced it by the time the signal arrives.
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(functools.partial(self._forget_save_dialog, dialog))
        self._save_dialog = dialog
        dialog.open()

    def _forget_save_dialog(self, dialog: SaveDialog, _result=None) -> None:
        if self._save_dialog is dialog:
            self._save_dialog = None

    def close_save_dialog(self) -> None:
        """Close the save dialog, if open (used when the app closes)."""
        dialog = self._save_dialog
        self._save_dialog = None
        if dialog is not None:
            try:
                dialog.reject()
            except RuntimeError:  # already deleted
                pass

    def _saved(self, paths: List) -> None:
        folder = paths[0].parent if paths else "the chosen folder"
        self._status(
            "saved %d capture%s to %s"
            % (len(paths), "" if len(paths) == 1 else "s", folder)
        )

    # -- callbacks ----------------------------------------------------------
    def _prepare_menu(self, menu: QMenu) -> None:
        """Fill *menu* with the capture actions and their enabled state."""
        has_selection = self.selected_index() is not None
        has_items = bool(self.queue)
        undo = menu.addAction("Undo remove")
        undo.setEnabled(bool(self._undo))
        undo.triggered.connect(self.undo_remove)
        remove = menu.addAction("Remove capture")
        remove.setEnabled(has_selection)
        remove.triggered.connect(self.remove_selected)
        menu.addSeparator()
        clear = menu.addAction("Clear all...")
        clear.setEnabled(has_items)
        clear.triggered.connect(self.clear)
        save_one = menu.addAction("Save one")
        save_one.setEnabled(has_selection)
        save_one.triggered.connect(self.save_one)
        save = menu.addAction("Save all")
        save.setEnabled(has_items)
        save.triggered.connect(self.save_all)

    def _on_context_menu(self, pos) -> None:
        item = self.list.itemAt(pos)
        if item is not None:
            self.list.setCurrentItem(item)
        menu = QMenu(self)
        self._prepare_menu(menu)
        menu.exec(self.list.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _on_selection_changed(self) -> None:
        if self._refreshing:
            return
        index = self.selected_index()
        self._update_buttons()
        if index is None:
            self._last_emitted = None
            return
        self._emit_selection(index)

    def _emit_selection(self, index: int) -> None:
        if index == self._last_emitted:
            return
        self._last_emitted = index
        if callable(self._on_select):
            self._on_select(index, self.queue[index])

    def clear_selection(self) -> None:
        """Drop the thumbnail highlight (e.g. when live preview starts)."""
        self._refreshing = True
        blocked = self.list.blockSignals(True)
        try:
            self.list.clearSelection()
            self.list.setCurrentItem(None)
        finally:
            self.list.blockSignals(blocked)
            self._refreshing = False
        self._last_emitted = None
        self._update_buttons()

    def _update_buttons(self) -> None:
        has_items = bool(self.queue)
        has_selection = self.selected_index() is not None
        self.remove_button.setEnabled(has_selection)
        self.undo_button.setEnabled(bool(self._undo))
        self.clear_button.setEnabled(has_items)
        self.save_button.setEnabled(has_items)

    def _notify_queue_changed(self) -> None:
        if callable(self._on_queue_changed):
            self._on_queue_changed()

    def _status(self, message: str) -> None:
        if callable(self._on_status):
            self._on_status(message)
        else:
            logger.info("%s", message)


