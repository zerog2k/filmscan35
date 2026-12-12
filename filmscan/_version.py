"""Single source of truth for the application version.

The scheme is ``MAJOR.MINOR``: bump MINOR for features, MAJOR for breaking
changes.  ``pyproject.toml`` reads this value dynamically, and the UI, the CLI
(``--version``) and the embedded capture metadata all use it.
"""

__version__ = "0.1"
