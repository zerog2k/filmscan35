"""Qt bootstrap for the 35mm film scanner application."""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from PySide6.QtWidgets import QApplication

from filmscan.session import default_queue_dir
from filmscan.ui.mainwindow import MainWindow
from filmscan.ui.theme import apply_dark, dark_enabled

LOG_FORMAT = "%(levelname)s %(name)s: %(message)s"


def _configure_logging() -> None:
    """Log to stderr normally, to a rotating file in a windowed bundle.

    A ``--windowed`` PyInstaller build has no stderr, so field problems would
    otherwise vanish without a trace.
    """
    if not getattr(sys, "frozen", False):
        logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
        return
    try:
        log_dir = default_queue_dir().parent
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_dir / "filmscan-ui.log", maxBytes=1_000_000, backupCount=3
        )
    except OSError:
        return
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, handlers=[handler])


def _self_test(app: QApplication) -> int:
    """Smoke-test a frozen bundle: build the window, load libusb, close."""
    window = MainWindow()
    window.show()
    app.processEvents()
    window.close()
    if not window.worker.wait(5000):
        logging.error("self-test: the scanner worker did not stop")
        return 1
    try:
        import usb.core

        from filmscan.backends.libusb_backend import _usb_backend

        backend = _usb_backend()
        if backend is not None:
            devices = list(usb.core.find(find_all=True, backend=backend) or [])
            logging.info(
                "self-test: bundled libusb sees %d device(s)", len(devices)
            )
    except Exception:
        logging.exception("self-test: libusb check failed")
        return 1
    logging.info("self-test: OK")
    return 0


def main() -> int:
    """Start the Qt application."""
    _configure_logging()
    app = QApplication.instance() or QApplication(sys.argv)
    apply_dark(app, dark_enabled())
    if "--self-test" in sys.argv:
        return _self_test(app)
    window = MainWindow()
    window.closed.connect(app.quit)
    app.aboutToQuit.connect(window.shutdown_for_quit)
    window.show()
    return app.exec()
