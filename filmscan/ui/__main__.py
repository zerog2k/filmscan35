"""Allow ``python -m filmscan.ui`` to start the application."""
from __future__ import annotations

from filmscan.ui.app import main

if __name__ == "__main__":
    raise SystemExit(main())
