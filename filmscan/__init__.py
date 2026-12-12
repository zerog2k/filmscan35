"""35mm film scanner (OV550/OV5620) control library.

The public entry point is :class:`Scanner`, which owns the device-independent
logic (register sequences, film modes) and delegates transport to a backend
such as :class:`filmscan.backends.ks_directshow.KsDirectShowBackend` on Windows.
"""
from filmscan.scanner import Scanner
from filmscan.registers import FilmMode
from filmscan._version import __version__

__all__ = ["Scanner", "FilmMode", "__version__"]
