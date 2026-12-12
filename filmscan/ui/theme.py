"""Appearance: a forced dark palette with the choice remembered.

The app uses the platform style by default, so on macOS it follows the system
appearance.  The toolbar *Dark* toggle overrides that with the Fusion style and
a dark palette; switching it off restores the platform style and palette
captured at startup.
"""
from __future__ import annotations

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

#: QSettings identity (kept explicit so no application-wide setup is needed).
SETTINGS_ORG = "filmscan"
SETTINGS_APP = "filmscan-ui"
DARK_KEY = "appearance/dark"

_original: dict = {}


def dark_enabled() -> bool:
    """Whether forced dark mode was chosen last time."""
    return bool(QSettings(SETTINGS_ORG, SETTINGS_APP).value(DARK_KEY, False, type=bool))


def set_dark_enabled(enabled: bool) -> None:
    QSettings(SETTINGS_ORG, SETTINGS_APP).setValue(DARK_KEY, bool(enabled))


def dark_palette() -> QPalette:
    """A readable dark palette for the Fusion style."""
    palette = QPalette()
    window = QColor(53, 53, 53)
    base = QColor(35, 35, 35)
    text = QColor(230, 230, 230)
    disabled = QColor(127, 127, 127)
    palette.setColor(QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, base)
    palette.setColor(QPalette.ColorRole.AlternateBase, window)
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(25, 25, 25))
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, window)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 80, 80))
    palette.setColor(QPalette.ColorRole.Link, QColor(90, 160, 240))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(42, 130, 218))
    palette.setColor(QPalette.ColorRole.HighlightedText, Qt.GlobalColor.black)
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(150, 150, 150))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    return palette


def apply_dark(app: QApplication, enabled: bool) -> None:
    """Force the dark palette, or restore the platform default."""
    if "style" not in _original:
        _original["style"] = app.style().objectName()
        _original["palette"] = QPalette(app.palette())
    if enabled:
        app.setStyle("Fusion")
        app.setPalette(dark_palette())
    else:
        app.setStyle(_original["style"])
        app.setPalette(_original["palette"])
