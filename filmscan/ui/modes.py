"""Film-mode labels shared by the Qt widgets."""
from __future__ import annotations

from filmscan.registers import FilmMode

#: Display order of the film types (the enum order differs).
MODE_ORDER = [FilmMode.NEGATIVE, FilmMode.BW, FilmMode.SLIDE]

MODE_LABELS = {
    FilmMode.NEGATIVE: "Negative (Color)",
    FilmMode.BW: "Negative (B&W)",
    FilmMode.SLIDE: "Slide",
}

#: Label per mode value (``"negative"`` -> ``"Negative (Color)"``).
MODE_DISPLAY = {mode.value: label for mode, label in MODE_LABELS.items()}


def capture_name(index: int, mode: str) -> str:
    """Row label for a queued capture (``#003  Negative (Color)``)."""
    mode = (mode or "").lower()
    return "#%03d  %s" % (index + 1, MODE_DISPLAY.get(mode, mode or "Capture"))
