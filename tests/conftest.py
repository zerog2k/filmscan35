"""Shared pytest configuration for the film scanner test suite."""
from __future__ import annotations

import os

import pytest

# Qt needs a platform plugin even for widget tests.  This must be set before
# the first Qt import, so it happens at module import time here.  CI also sets
# it job-wide; setdefault keeps a developer's own choice intact.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def keep_app_alive(qapp):
    """Closing a test window must not quit the shared test application."""
    qapp.setQuitOnLastWindowClosed(False)
    return qapp
