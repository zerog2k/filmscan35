"""PySide6 user interface package for the 35mm film scanner.

The console entry point is :func:`filmscan.ui.app.main`; the window class is
:class:`filmscan.ui.mainwindow.MainWindow`.
"""
from __future__ import annotations


def main() -> int:
    """Start the Qt application (compatibility wrapper around app.main)."""
    from filmscan.ui.app import main as _main

    return _main()


__all__ = ["main"]
