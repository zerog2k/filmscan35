# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the film scanner desktop app.

Build from the repository root with::

    pyinstaller packaging/filmscan-ui.spec --noconfirm

The result is an onedir, windowed application: ``dist/FilmScanner`` with
``FilmScanner.exe`` on Windows, ``dist/FilmScanner.app`` on macOS.  onefile is
deliberately not used - Qt would be unpacked to a temp folder on every launch.
"""
import ctypes
import ctypes.util
import sys

ROOT = os.path.dirname(SPECPATH)  # noqa: F821 - SPECPATH comes from PyInstaller
LAUNCH = os.path.join(SPECPATH, "launch.py")  # noqa: F821

binaries = []

# A macOS app has no vendor driver providing libusb, so ship our own copy.
# The backend and pyusb look for it in sys._MEIPASS
# (see filmscan/backends/libusb_backend.py).
if sys.platform == "darwin":
    _name = ctypes.util.find_library("usb-1.0")
    if not _name:
        raise SystemExit("libusb not found - install it (brew install libusb)")
    _library = ctypes.CDLL(_name)
    binaries.append((_library._name, "."))

a = Analysis(
    [LAUNCH],
    pathex=[ROOT],
    binaries=binaries,
    datas=[],
    hiddenimports=["usb.backend.libusb1"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "tkinter",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FilmScanner",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="FilmScanner",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="FilmScanner.app",
        bundle_identifier="dev.filmscan.ui",
        info_plist={"NSHighResolutionCapable": True},
    )
