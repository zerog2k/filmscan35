"""Advanced controls: image quality, color processing, shading and registers."""
from __future__ import annotations

import math
from typing import Any, Callable, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from filmscan.bracketing import DEFAULT_EV_STEP, DEFAULT_SETTLE_FRAMES
from filmscan.processing import DEFAULT_MATRIX_SCALE
from filmscan.scanner import AEC_FRAME_PERIOD_LIMIT, agc_gain
from filmscan.ui.helpers import parse_hex_byte


def _number_text(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _mono_font():
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)


#: Buttons never stretch wider than this inside a tab.
BUTTON_MAX_WIDTH = 260
#: Sliders and small fields keep a generous but bounded width so a tab does
#: not turn into one full-width control per row.
SLIDER_MAX_WIDTH = 468
FIELD_MAX_WIDTH = 200


def _left_row(*widgets) -> QHBoxLayout:
    """A form row that keeps its widgets at natural size, left-justified."""
    row = QHBoxLayout()
    for widget in widgets:
        row.addWidget(widget)
    row.addStretch(1)
    return row


def _auto_note(text: str) -> QLabel:
    """An italic hint explaining that an automatic mode owns a control."""
    label = QLabel(text)
    font = label.font()
    font.setItalic(True)
    label.setFont(font)
    # Subdued but legible on both light and dark palettes.
    label.setStyleSheet("color: rgba(128, 128, 128, 200);")
    label.setWordWrap(False)
    label.hide()
    return label


def _form(parent=None) -> QFormLayout:
    """A form layout whose labels hug the left edge."""
    form = QFormLayout(parent) if parent is not None else QFormLayout()
    form.setLabelAlignment(
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    )
    return form


def _offsets_text(offsets) -> str:
    parts = ["0" if ev == 0 else "%+g" % ev for ev in offsets]
    return " / ".join(parts) + " EV"


def _bracket_offsets_text(frames: int, step: float) -> str:
    return _offsets_text([(index - frames // 2) * step for index in range(frames)])


class LabeledSlider(QWidget):
    """Horizontal slider paired with a spin box, kept in sync.

    ``step`` is the value per slider tick (0.05 for the shading strength);
    programmatic updates never emit :attr:`valueChanged`.
    """

    valueChanged = Signal(float)

    def __init__(
        self,
        minimum: float,
        maximum: float,
        value: float,
        *,
        step: float = 1.0,
        decimals: int = 0,
        suffix: Optional[Callable[[float], str]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setMaximumWidth(SLIDER_MAX_WIDTH)
        self._minimum = float(minimum)
        self._step = float(step)
        self._decimals = int(decimals)
        self._suffix = suffix
        self._syncing = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, int(round((maximum - minimum) / self._step)))
        self.slider.setValue(int(round((value - minimum) / self._step)))
        if self._decimals:
            self.spin: Any = QDoubleSpinBox()
            self.spin.setDecimals(self._decimals)
            self.spin.setRange(minimum, maximum)
        else:
            self.spin = QSpinBox()
            self.spin.setRange(int(minimum), int(maximum))
        self.spin.setSingleStep(self._step)
        self.spin.setValue(value if self._decimals else int(round(value)))
        self.spin.setFixedWidth(56)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.spin)
        # Optional short readout (e.g. the gain multiplier) right of the box.
        self.suffix_label = QLabel("")
        self.suffix_label.setVisible(suffix is not None)
        layout.addWidget(self.suffix_label)
        self._update_suffix()

        self.slider.valueChanged.connect(self._on_slider)
        self.spin.valueChanged.connect(self._on_spin)

    def setToolTip(self, text: str) -> None:  # noqa: N802 - Qt naming
        super().setToolTip(text)
        self.slider.setToolTip(text)
        self.spin.setToolTip(text)
        self.suffix_label.setToolTip(text)

    def _update_suffix(self) -> None:
        if self._suffix is not None:
            self.suffix_label.setText(self._suffix(self.value()))

    def _from_slider(self, raw: int) -> float:
        return self._minimum + raw * self._step

    def _on_slider(self, raw: int) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            value = self._from_slider(raw)
            self.spin.setValue(value if self._decimals else int(round(value)))
        finally:
            self._syncing = False
        self._update_suffix()
        self.valueChanged.emit(self.value())

    def _on_spin(self, value: float) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            self.slider.setValue(
                int(round((float(value) - self._minimum) / self._step))
            )
        finally:
            self._syncing = False
        self._update_suffix()
        self.valueChanged.emit(self.value())

    def value(self) -> float:
        return float(self.spin.value())

    def set_value(self, value: float) -> None:
        """Show *value* without emitting :attr:`valueChanged`."""
        self._syncing = True
        try:
            self.spin.setValue(
                value if self._decimals else int(round(float(value)))
            )
            self.slider.setValue(
                int(round((float(value) - self._minimum) / self._step))
            )
        finally:
            self._syncing = False
        self._update_suffix()


class AdvancedPanel(QTabWidget):
    """Notebook with the less frequently used scanner controls.

    The application keeps the panel hidden until the user enables
    *Advanced* in the toolbar.
    """

    #: ``(command name, arguments)`` to forward to the worker.
    command = Signal(str, object)
    #: User-facing validation/status message.
    notify = Signal(str)
    #: The multi-exposure profile changed; carries a dict or None (off).
    bracket_changed = Signal(object)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._device_widgets: List[QWidget] = []
        self._shading_widgets: List[QWidget] = []
        self._bracket_syncing = False
        self._connected = False

        self._build_image_tab()
        self._build_white_balance_tab()
        self._build_denoise_tab()
        self._build_color_tab()
        self._build_shading_tab()
        self._build_registers_tab()
        self.set_connected(False)
        # Keep buttons from stretching across a whole tab; the layouts are
        # left-justified, so a generous cap is all that is needed.
        for button in self.findChildren(QPushButton):
            button.setMaximumWidth(BUTTON_MAX_WIDTH)

    def _send(self, name: str, *args: Any) -> None:
        self.command.emit(name, args)

    def _readout(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setFont(_mono_font())
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        return label

    # -- image quality (AEC / AGC / AWB) ------------------------------------
    def _build_image_tab(self) -> None:
        tab = QWidget()
        self.addTab(tab, "Image")
        layout = QVBoxLayout(tab)

        # -- exposure, gain and their automatic switches, side by side
        columns = QHBoxLayout()

        exposure = QGroupBox("Exposure")
        exposure_form = _form(exposure)
        self.auto_exposure_check = QCheckBox("Automatic exposure")
        self.auto_exposure_check.setChecked(True)
        self.auto_exposure_check.setToolTip(
            "Let the sensor's continuous AEC set the exposure automatically"
        )
        self.auto_exposure_check.toggled.connect(
            lambda on: self._apply_auto_mode(exposure=on)
        )
        self.exposure_auto_note = _auto_note("(the sensor sets this)")
        exposure_form.addRow(_left_row(self.auto_exposure_check,
                                       self.exposure_auto_note))
        self.aec_slider = LabeledSlider(1, AEC_FRAME_PERIOD_LIMIT, 32)
        self.aec_slider.setToolTip(
            "Manual exposure (AEC register, 1-%d): the sensor clamps at the "
            "frame period above this, and bright slides clip well before it"
            % AEC_FRAME_PERIOD_LIMIT
        )
        self.apply_exposure_button = QPushButton("Apply exposure")
        self.apply_exposure_button.setToolTip("Write the manual exposure value")
        self.apply_exposure_button.clicked.connect(self._apply_exposure)
        exposure_form.addRow("Exposure", self.aec_slider)
        exposure_form.addRow(_left_row(self.apply_exposure_button))
        columns.addWidget(exposure, 1)

        gain = QGroupBox("Gain")
        gain_form = _form(gain)
        self.auto_gain_check = QCheckBox("Automatic gain")
        self.auto_gain_check.setChecked(True)
        self.auto_gain_check.setToolTip(
            "Let the sensor set the analog gain automatically"
        )
        self.auto_gain_check.toggled.connect(
            lambda on: self._apply_auto_mode(gain=on)
        )
        self.gain_auto_note = _auto_note("(the sensor sets this)")
        gain_form.addRow(_left_row(self.auto_gain_check, self.gain_auto_note))
        self.gain_slider = LabeledSlider(
            0, 127, 0,
            suffix=lambda raw: "%sx" % _number_text(agc_gain(int(raw))),
        )
        self.gain_slider.setToolTip(
            "Manual analog gain (0-127); the multiplier uses the datasheet "
            "formula"
        )
        self.apply_gain_button = QPushButton("Apply gain")
        self.apply_gain_button.setToolTip("Write the manual analog gain")
        self.apply_gain_button.clicked.connect(self._apply_gain)
        gain_form.addRow("Gain", self.gain_slider)
        gain_form.addRow(_left_row(self.apply_gain_button))

        self.ceiling_combo = QComboBox()
        self.ceiling_combo.addItems(["2x", "4x", "8x", "16x"])
        self.ceiling_combo.setCurrentText("8x")
        self.ceiling_combo.setMaximumWidth(120)
        self.ceiling_combo.setToolTip(
            "Maximum analog gain the sensor's AGC may use (applied "
            "immediately; used only by automatic gain)"
        )
        self.ceiling_combo.currentTextChanged.connect(self._apply_ceiling)
        gain_form.addRow("AGC ceiling", self.ceiling_combo)

        columns.addWidget(gain, 1)

        targets = QGroupBox("Auto-exposure targets")
        targets_form = _form(targets)
        self.aew_slider = LabeledSlider(0, 255, 0x78)
        self.aew_slider.setToolTip(
            "Auto-exposure target: upper luminance bound (AEW)"
        )
        targets_form.addRow("AEW (high)", self.aew_slider)
        self.aeb_slider = LabeledSlider(0, 255, 0x68)
        self.aeb_slider.setToolTip(
            "Auto-exposure target: lower luminance bound (AEB)"
        )
        targets_form.addRow("AEB (low)", self.aeb_slider)

        self.apply_targets_button = QPushButton("Apply targets")
        self.apply_targets_button.setToolTip(
            "Write the AEW/AEB luminance targets"
        )
        self.apply_targets_button.clicked.connect(self._apply_targets)
        targets_form.addRow(_left_row(self.apply_targets_button))
        self.targets_note = _auto_note("")
        targets_form.addRow(self.targets_note)
        columns.addWidget(targets, 1)
        layout.addLayout(columns)

        self._device_widgets.extend(
            [
                self.auto_exposure_check,
                self.auto_gain_check,
                self.aec_slider,
                self.apply_exposure_button,
                self.gain_slider,
                self.apply_gain_button,
                self.aew_slider,
                self.aeb_slider,
                self.ceiling_combo,
                self.apply_targets_button,
            ]
        )

        # -- multi-exposure bracket
        self.bracket_group = QGroupBox("Multi-exposure")
        bracket_row = QHBoxLayout(self.bracket_group)
        self.bracket_combo = QComboBox()
        self.bracket_combo.addItem("3 frames, \u00b11 EV", (3, 1.0))
        self.bracket_combo.addItem("3 frames, \u00b10.5 EV", (3, 0.5))
        self.bracket_combo.addItem("5 frames, \u00b11 EV", (5, 1.0))
        self.bracket_combo.addItem("5 frames, \u00b12 EV", (5, 2.0))
        self.bracket_combo.addItem(
            "3 frames, -1 / 0 / +1.5 EV", ("offsets", (-1.0, 0.0, 1.5))
        )
        self.bracket_combo.addItem("Custom", "custom")
        self.bracket_combo.setToolTip(
            "Capture several exposures and fuse them into one image "
            "(off = a normal single capture). The EV value is the outermost "
            "offset: \u00b12 EV is the widest range."
        )
        bracket_row.addWidget(self.bracket_combo)

        bracket_row.addWidget(QLabel("Frames"))
        self.bracket_frames = QComboBox()
        self.bracket_frames.addItem("3 frames", 3)
        self.bracket_frames.addItem("5 frames", 5)
        self.bracket_frames.setToolTip(
            "Number of frames in a custom bracket (3 or 5)"
        )
        bracket_row.addWidget(self.bracket_frames)

        bracket_row.addWidget(QLabel("Range"))
        self.bracket_range = QDoubleSpinBox()
        self.bracket_range.setRange(0.5, 2.0)
        self.bracket_range.setSingleStep(0.5)
        self.bracket_range.setDecimals(1)
        self.bracket_range.setValue(1.0)
        self.bracket_range.setSuffix(" EV")
        self.bracket_range.setToolTip(
            "Maximum exposure offset from the base frame (the bracket "
            "half-width); custom brackets only"
        )
        bracket_row.addWidget(self.bracket_range)

        bracket_row.addWidget(QLabel("Average +EV"))
        self.bracket_average = QComboBox()
        for count in (1, 2, 3, 4):
            self.bracket_average.addItem(
                "%d frame%s" % (count, "" if count == 1 else "s"), count
            )
        self.bracket_average.setToolTip(
            "Average this many frames at each +EV step to cut shadow noise "
            "(slower; 1 = off)"
        )
        bracket_row.addWidget(self.bracket_average)

        self.bracket_highlight = QCheckBox("Protect highlights")
        self.bracket_highlight.setChecked(False)
        self.bracket_highlight.setToolTip(
            "Calibrate the base frame so the brightest highlights are not "
            "clipped (99.5th percentile instead of the mean); only applies "
            "when the sensor's automatic exposure is running"
        )
        bracket_row.addWidget(self.bracket_highlight)

        self.bracket_align = QCheckBox("Align frames")
        self.bracket_align.setToolTip(
            "Align the frames to the middle exposure with ECC translation "
            "before merging; unnecessary on a static scanner and it costs "
            "capture time"
        )
        bracket_row.addWidget(self.bracket_align)

        self.bracket_despeckle = QCheckBox("Despeckle")
        self.bracket_despeckle.setToolTip(
            "Median-filter the color channels of the fused image to remove "
            "isolated colored sprites at sharp edges (luminance detail is "
            "kept)"
        )
        bracket_row.addWidget(self.bracket_despeckle)

        bracket_row.addStretch(1)
        self.bracket_offsets_label = QLabel("Off")
        self.bracket_offsets_label.setToolTip(
            "Planned exposure offsets around the current exposure"
        )
        bracket_row.addWidget(self.bracket_offsets_label)
        layout.addWidget(self.bracket_group)
        self._device_widgets.append(self.bracket_group)

        self.bracket_combo.currentIndexChanged.connect(self._on_bracket_changed)
        self.bracket_frames.currentIndexChanged.connect(self._on_bracket_changed)
        self.bracket_range.valueChanged.connect(self._on_bracket_changed)
        self.bracket_average.currentIndexChanged.connect(self._on_bracket_changed)
        self.bracket_highlight.toggled.connect(self._on_bracket_changed)
        self.bracket_align.toggled.connect(self._on_bracket_changed)
        self.bracket_despeckle.toggled.connect(self._on_bracket_changed)
        self._update_bracket_controls()

        self.image_readout_label = self._readout("No sensor data yet")
        readout_row = QHBoxLayout()
        readout_row.addWidget(self.image_readout_label, 1)
        self.read_controls_button = QPushButton("Read")
        self.read_controls_button.setToolTip(
            "Read the current sensor image controls"
        )
        self.read_controls_button.clicked.connect(self._read_controls)
        readout_row.addWidget(self.read_controls_button)
        self._device_widgets.append(self.read_controls_button)
        layout.addLayout(readout_row)
        layout.addStretch(1)

    def _apply_auto_mode(self, exposure=None, gain=None,
                         white_balance=None) -> None:
        """Write one automatic switch immediately (None leaves a mode alone)."""
        self._send("set_picture_modes", exposure, gain, white_balance)
        self._apply_mode_state()

    def _apply_exposure(self) -> None:
        self._send("set_aec", int(self.aec_slider.value()))

    def _apply_gain(self) -> None:
        self._send("set_gain", int(self.gain_slider.value()))

    def _apply_targets(self) -> None:
        self._send(
            "set_ae_targets",
            int(self.aew_slider.value()),
            int(self.aeb_slider.value()),
            None,
        )

    def _apply_ceiling(self, text: str) -> None:
        """Write the AGC ceiling immediately (it is a gain limit)."""
        if not self.auto_gain_check.isChecked():
            return
        self._send("set_ae_targets", None, None, int(text.rstrip("x")))

    def _apply_mode_state(self) -> None:
        """Enable each editor only while the sensor is not overriding it.

        Values keep updating from readbacks even when a control is disabled -
        the widget is greyed out, not blanked - and a note explains why.
        """
        connected = self._connected
        auto_exposure = self.auto_exposure_check.isChecked()
        auto_gain = self.auto_gain_check.isChecked()
        auto_wb = self.auto_wb_check.isChecked()

        for widget in (self.aec_slider, self.apply_exposure_button):
            widget.setEnabled(connected and not auto_exposure)
        for widget in (self.gain_slider, self.apply_gain_button):
            widget.setEnabled(connected and not auto_gain)

        targets_active = auto_exposure or auto_gain
        for widget in (
            self.aew_slider,
            self.aeb_slider,
            self.apply_targets_button,
        ):
            widget.setEnabled(connected and targets_active)
        self.ceiling_combo.setEnabled(connected and auto_gain)

        for slider in self.wb_sliders.values():
            slider.setEnabled(connected and not auto_wb)
        self.apply_wb_button.setEnabled(connected and not auto_wb)

        self.exposure_auto_note.setVisible(auto_exposure)
        self.gain_auto_note.setVisible(auto_gain)
        self.wb_auto_note.setVisible(auto_wb)
        if not targets_active:
            self.targets_note.setText(
                "(used only by automatic exposure/gain)"
            )
            self.targets_note.setVisible(True)
        else:
            self.targets_note.setVisible(False)

    def _read_controls(self) -> None:
        self._send("read_image_controls")

    # -- multi-exposure -----------------------------------------------------
    def bracket_profile(self) -> Optional[dict]:
        """The active profile as the worker protocol dict, or None when off."""
        data = self.bracket_combo.currentData()
        if data is None:
            return None
        offsets = None
        if data == "custom":
            frames = int(self.bracket_frames.currentData())
            ev_range = float(self.bracket_range.value())
        elif isinstance(data, tuple) and data and data[0] == "offsets":
            offsets = list(data[1])
            frames = len(offsets)
        else:
            frames, ev_range = data
        # The range is the outermost offset; the per-frame step is smaller
        # for 5-frame brackets (-range, ..., +range).
        step = (
            DEFAULT_EV_STEP
            if offsets is not None
            else ev_range / max(1, frames // 2)
        )
        profile = {
            "frames": frames,
            "ev_step": step,
            "align": self.bracket_align.isChecked(),
            "settle_frames": DEFAULT_SETTLE_FRAMES,
            "method": "mertens",
            "average_ev_frames": int(self.bracket_average.currentData()),
            "highlight_base": self.bracket_highlight.isChecked(),
            "despeckle": self.bracket_despeckle.isChecked(),
        }
        if offsets is not None:
            profile["offsets"] = offsets
        return profile

    def _on_bracket_changed(self, *_args) -> None:
        if self._bracket_syncing:
            return
        self._update_bracket_controls()
        self.bracket_changed.emit(self.bracket_profile())

    def _update_bracket_controls(self) -> None:
        data = self.bracket_combo.currentData()
        custom = data == "custom"
        self._bracket_syncing = True
        try:
            if data is None:
                self.bracket_frames.setEnabled(False)
                self.bracket_range.setEnabled(False)
                self.bracket_average.setEnabled(False)
                self.bracket_highlight.setEnabled(False)
                self.bracket_align.setEnabled(False)
                self.bracket_despeckle.setEnabled(False)
                self.bracket_offsets_label.setText("Off")
                return
            if custom:
                frames = int(self.bracket_frames.currentData())
                ev_range = float(self.bracket_range.value())
                self.bracket_frames.setEnabled(True)
                self.bracket_range.setEnabled(True)
                label = _bracket_offsets_text(
                    frames, ev_range / max(1, frames // 2)
                )
            elif isinstance(data, tuple) and data and data[0] == "offsets":
                self.bracket_frames.setEnabled(False)
                self.bracket_range.setEnabled(False)
                label = _offsets_text(data[1])
            else:
                frames, ev_range = data
                self.bracket_frames.setCurrentIndex(0 if int(frames) == 3 else 1)
                self.bracket_range.setValue(float(ev_range))
                self.bracket_frames.setEnabled(False)
                self.bracket_range.setEnabled(False)
                label = _bracket_offsets_text(
                    frames, ev_range / max(1, frames // 2)
                )
            self.bracket_average.setEnabled(True)
            self.bracket_highlight.setEnabled(True)
            self.bracket_align.setEnabled(True)
            self.bracket_despeckle.setEnabled(True)
            self.bracket_offsets_label.setText(label)
        finally:
            self._bracket_syncing = False

    # -- white balance ------------------------------------------------------
    def _build_white_balance_tab(self) -> None:
        tab = QWidget()
        self.addTab(tab, "White balance")
        layout = QVBoxLayout(tab)

        self.auto_wb_check = QCheckBox("Automatic white balance")
        self.auto_wb_check.setChecked(True)
        self.auto_wb_check.setToolTip(
            "Let the sensor balance the white point automatically"
        )
        self.auto_wb_check.toggled.connect(
            lambda on: self._apply_auto_mode(white_balance=on)
        )
        self._device_widgets.append(self.auto_wb_check)

        self.wb_auto_note = _auto_note("(the sensor sets this)")
        wb_row = QHBoxLayout()
        wb_row.addWidget(self.auto_wb_check)
        wb_row.addWidget(self.wb_auto_note)
        wb_row.addStretch(1)
        layout.addLayout(wb_row)

        self.wb_sliders = {}
        for name, key in (("Red", "red"), ("Green", "green"), ("Blue", "blue")):
            slider = LabeledSlider(0, 255, 0x80)
            slider.setToolTip(
                "Manual white-balance gain for the %s channel" % name.lower()
            )
            layout.addWidget(QLabel(name))
            layout.addWidget(slider)
            self.wb_sliders[key] = slider
            self._device_widgets.append(slider)

        self.wb_readout_label = self._readout("No sensor data yet")
        layout.addWidget(self.wb_readout_label)

        buttons = QHBoxLayout()
        self.apply_wb_button = QPushButton("Apply white balance")
        self.apply_wb_button.setToolTip("Write the manual white-balance gains")
        self.apply_wb_button.clicked.connect(self._apply_wb)
        self.read_wb_button = QPushButton("Read")
        self.read_wb_button.setToolTip("Read the current white-balance gains")
        self.read_wb_button.clicked.connect(self._read_controls)
        buttons.addWidget(self.apply_wb_button)
        buttons.addWidget(self.read_wb_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self._device_widgets.extend(
            [self.apply_wb_button, self.read_wb_button]
        )

    def _apply_wb(self) -> None:
        self._send(
            "set_wb",
            int(self.wb_sliders["red"].value()),
            int(self.wb_sliders["green"].value()),
            int(self.wb_sliders["blue"].value()),
        )

    # -- de-noise -----------------------------------------------------------
    def _build_denoise_tab(self) -> None:
        tab = QWidget()
        self.addTab(tab, "De-Noise")
        layout = QVBoxLayout(tab)

        self.denoise_check = QCheckBox("Enable de-noise")
        self.denoise_check.setToolTip(
            "Turn the sensor's de-noise filter on or off"
        )
        self.denoise_check.setChecked(False)
        layout.addWidget(self.denoise_check)

        self.denoise_threshold = LabeledSlider(0, 31, 4)
        self.denoise_threshold.setToolTip(
            "De-noise threshold (0-31): higher removes more noise "
            "but can smear detail"
        )
        layout.addWidget(QLabel("Threshold"))
        layout.addWidget(self.denoise_threshold)
        self.denoise_strength_combo = QComboBox()
        self.denoise_strength_combo.addItems(["x1", "x4"])
        self.denoise_strength_combo.setMaximumWidth(160)
        self.denoise_strength_combo.setToolTip(
            "Filter strength: x1 (light) or x4 (strong)"
        )
        layout.addWidget(QLabel("Strength"))
        layout.addWidget(self.denoise_strength_combo)

        self.denoise_readout_label = self._readout("No sensor data yet")
        layout.addWidget(self.denoise_readout_label)

        buttons = QHBoxLayout()
        self.apply_denoise_button = QPushButton("Apply")
        self.apply_denoise_button.setToolTip(
            "Write the de-noise settings to the sensor"
        )
        self.apply_denoise_button.clicked.connect(self._apply_denoise)
        self.read_denoise_button = QPushButton("Read")
        self.read_denoise_button.setToolTip(
            "Read the current de-noise settings"
        )
        self.read_denoise_button.clicked.connect(self._read_controls)
        buttons.addWidget(self.apply_denoise_button)
        buttons.addWidget(self.read_denoise_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self._device_widgets.extend(
            [
                self.denoise_check,
                self.denoise_threshold,
                self.denoise_strength_combo,
                self.apply_denoise_button,
                self.read_denoise_button,
            ]
        )

    def _apply_denoise(self) -> None:
        self._send(
            "set_denoise",
            self.denoise_check.isChecked(),
            int(self.denoise_threshold.value()),
            int(self.denoise_strength_combo.currentText().lstrip("x")),
        )

    # -- color --------------------------------------------------------------
    def _build_color_tab(self) -> None:
        tab = QWidget()
        self.addTab(tab, "Color")
        layout = QVBoxLayout(tab)

        self.process_check = QCheckBox("Color process")
        self.process_check.setToolTip(
            "Apply the color matrix and auto level to processed frames"
        )
        self.process_check.clicked.connect(self._apply_color)
        layout.addWidget(self.process_check)

        self.matrix_edit = QLineEdit(_number_text(DEFAULT_MATRIX_SCALE))
        self.matrix_edit.setMaximumWidth(180)
        self.matrix_edit.setToolTip(
            "Color matrix scale factor (256 = Q8 fixed point)"
        )
        # editingFinished covers both Return and focus-out; connecting
        # returnPressed too would send the command twice on Return.
        self.matrix_edit.editingFinished.connect(self._apply_color)
        layout.addWidget(QLabel("Matrix scale"))
        layout.addWidget(self.matrix_edit)

        layout.addWidget(
            QLabel("256 = Q8 fixed point (tune against reference captures)")
        )
        layout.addStretch(1)

    def _apply_color(self) -> None:
        try:
            scale = float(self.matrix_edit.text())
            if not math.isfinite(scale) or scale <= 0.0:
                raise ValueError("matrix scale must be positive")
        except ValueError as exc:
            self.notify.emit("ERROR: %s" % exc)
            return
        self._send("set_process", self.process_check.isChecked(), scale)

    # -- shading ------------------------------------------------------------
    def _build_shading_tab(self) -> None:
        tab = QWidget()
        self.addTab(tab, "Shading")
        layout = QVBoxLayout(tab)

        instructions = QLabel(
            "Point the scanner at an empty, backlit film gate,\n"
            "then calibrate. Shading correction is enabled automatically."
        )
        layout.addWidget(instructions)

        self.calibrate_button = QPushButton("Calibrate flat field")
        self.calibrate_button.setToolTip(
            "Capture a flat field from an empty, backlit gate to correct "
            "lens shading"
        )
        self.calibrate_button.clicked.connect(self._calibrate)
        layout.addWidget(self.calibrate_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.flat_state_label = QLabel("No flat field loaded")
        self.flat_state_label.setToolTip(
            "A flat field is captured from the empty gate and kept for this "
            "application session only"
        )
        layout.addWidget(self.flat_state_label)

        self.shading_check = QCheckBox("Enable shading correction")
        self.shading_check.setToolTip(
            "Apply the calibrated flat field during processing"
        )
        self.shading_check.clicked.connect(self._apply_shading)
        layout.addWidget(self.shading_check)

        self.strength_slider = LabeledSlider(
            0.0, 2.0, 1.0, step=0.05, decimals=2
        )
        self.strength_slider.setToolTip(
            "Shading correction strength (0 = off, 1 = normal, 2 = double)"
        )
        # Apply on commit, not on every tick while dragging.
        self.strength_slider.slider.sliderReleased.connect(self._apply_shading)
        self.strength_slider.valueChanged.connect(self._on_strength_changed)
        self.strength_slider.spin.editingFinished.connect(self._apply_shading)
        layout.addWidget(QLabel("Strength"))
        layout.addWidget(self.strength_slider)
        layout.addStretch(1)

        self._shading_widgets.extend(
            [self.calibrate_button, self.shading_check, self.strength_slider]
        )

    def _calibrate(self) -> None:
        self._send("calibrate_flat")

    def set_flat_state(self, loaded: bool, width: int = 0, height: int = 0) -> None:
        """Show whether a flat-field calibration is loaded in this session."""
        if loaded:
            text = "Flat field loaded"
            if width and height:
                text += " (%dx%d)" % (width, height)
            self.flat_state_label.setText(text)
        else:
            self.flat_state_label.setText("No flat field loaded")

    def _apply_shading(self) -> None:
        self._send(
            "set_shading",
            self.shading_check.isChecked(),
            float(self.strength_slider.value()),
        )

    def _on_strength_changed(self, _value: float) -> None:
        # Dragging applies on release; keyboard, wheel and spin edits apply
        # immediately.
        if self.strength_slider.slider.isSliderDown():
            return
        self._apply_shading()

    # -- registers ----------------------------------------------------------
    def _build_registers_tab(self) -> None:
        tab = QWidget()
        self.addTab(tab, "Registers")
        layout = QVBoxLayout(tab)

        layout.addWidget(QLabel("Target"))
        self.target_combo = QComboBox()
        self.target_combo.addItems(["bridge", "sensor"])
        self.target_combo.setMaximumWidth(160)
        self.target_combo.setToolTip(
            "Which device to talk to: the USB bridge or the image sensor"
        )
        layout.addWidget(self.target_combo)

        layout.addWidget(QLabel("Register (hex)"))
        self.register_edit = QLineEdit("0x00")
        self.register_edit.setMaximumWidth(FIELD_MAX_WIDTH)
        self.register_edit.setToolTip(
            "Register address in hex (8 bit, e.g. 0x63)"
        )
        layout.addWidget(self.register_edit)
        layout.addWidget(QLabel("Value (hex)"))
        self.value_edit = QLineEdit("0x00")
        self.value_edit.setMaximumWidth(FIELD_MAX_WIDTH)
        self.value_edit.setToolTip("Value to write in hex (8 bit)")
        layout.addWidget(self.value_edit)

        buttons = QHBoxLayout()
        self.read_button = QPushButton("Read")
        self.read_button.setToolTip("Read the register and show its value")
        self.read_button.clicked.connect(self._read_register)
        self.write_button = QPushButton("Write")
        self.write_button.setToolTip(
            "Write the value to the register - use with care"
        )
        self.write_button.clicked.connect(self._write_register)
        buttons.addWidget(self.read_button)
        buttons.addWidget(self.write_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self._device_widgets.extend([self.read_button, self.write_button])

        self.register_result_label = QLabel("No register access yet")
        layout.addWidget(self.register_result_label)

        layout.addWidget(QLabel("Backend / device"))
        self.info_text = QPlainTextEdit()
        self.info_text.setReadOnly(True)
        self.info_text.setMaximumHeight(110)
        layout.addWidget(self.info_text)
        layout.addStretch(1)

    def _register_args(self) -> Optional[tuple]:
        try:
            register = parse_hex_byte(self.register_edit.text())
        except ValueError as exc:
            self.notify.emit("ERROR: register: %s" % exc)
            return None
        return self.target_combo.currentText(), register

    def _read_register(self) -> None:
        args = self._register_args()
        if args is not None:
            self._send("register_read", *args)

    def _write_register(self) -> None:
        args = self._register_args()
        if args is None:
            return
        try:
            value = parse_hex_byte(self.value_edit.text())
        except ValueError as exc:
            self.notify.emit("ERROR: value: %s" % exc)
            return
        target, register = args
        self._send("register_write", target, register, value)

    # -- updates from the worker -------------------------------------------
    def set_connected(self, connected: bool) -> None:
        self._connected = bool(connected)
        for widget in self._device_widgets + self._shading_widgets:
            widget.setEnabled(self._connected)
        self._apply_mode_state()

    def set_aec(self, aec: int) -> None:
        self.aec_slider.set_value(int(aec))

    def set_shading_state(
        self, enabled: bool, strength: Optional[float] = None
    ) -> None:
        blocked = self.shading_check.blockSignals(True)
        try:
            self.shading_check.setChecked(bool(enabled))
        finally:
            self.shading_check.blockSignals(blocked)
        if strength is not None:
            self.strength_slider.set_value(float(strength))

    def set_register_result(self, text: str) -> None:
        self.register_result_label.setText(text)

    def set_info(self, text: str) -> None:
        self.info_text.setPlainText(text)

    def set_image_controls(self, state: dict) -> None:
        """Show the sensor's current AEC/AGC/AWB values and modes."""
        for check, value in (
            (self.auto_exposure_check, state.get("auto_exposure")),
            (self.auto_gain_check, state.get("auto_gain")),
            (self.auto_wb_check, state.get("auto_white_balance")),
        ):
            blocked = check.blockSignals(True)
            try:
                check.setChecked(bool(value))
            finally:
                check.blockSignals(blocked)
        aec = int(state.get("aec", 0))
        gain = int(state.get("gain", 0))
        ceiling = state.get("agc_ceiling")
        self.aec_slider.set_value(min(max(aec, 1), AEC_FRAME_PERIOD_LIMIT))
        self.gain_slider.set_value(gain & 0x7F)
        self.aew_slider.set_value(int(state.get("aew", 0)))
        self.aeb_slider.set_value(int(state.get("aeb", 0)))
        if ceiling:
            text = "%dx" % ceiling
            blocked = self.ceiling_combo.blockSignals(True)
            try:
                if self.ceiling_combo.findText(text) < 0:
                    self.ceiling_combo.addItem(text)
                self.ceiling_combo.setCurrentText(text)
            finally:
                self.ceiling_combo.blockSignals(blocked)
        self.image_readout_label.setText(
            "AEC   %d (0x%05X)\n"
            "Gain  %d (0x%02X) = %.2fx   AGC high bits %d\n"
            "AEW/AEB %d / %d   AGC ceiling %s   Digital gain %sx   YAVG %d (0x%02X)"
            % (
                aec,
                aec,
                gain,
                gain,
                float(state.get("gain_multiplier", 0.0)),
                int(state.get("agc_high", 0)),
                int(state.get("aew", 0)),
                int(state.get("aeb", 0)),
                ("%dx" % ceiling) if ceiling else "?",
                state.get("digital_gain", 1),
                int(state.get("yavg", 0)),
                int(state.get("yavg", 0)),
            )
        )
        self.wb_readout_label.setText(
            "R %d   G %d   B %d   (AWB gain enable: %s)"
            % (
                int(state.get("red", 0)),
                int(state.get("green", 0)),
                int(state.get("blue", 0)),
                "on" if state.get("awb_gain_enable") else "off",
            )
        )
        for key in ("red", "green", "blue"):
            if key in state and key in self.wb_sliders:
                self.wb_sliders[key].set_value(int(state[key]))

        denoise_enabled = bool(state.get("denoise_enabled"))
        denoise_threshold = int(state.get("denoise_threshold", 0))
        denoise_strength = int(state.get("denoise_strength", 1))
        self.denoise_check.setChecked(denoise_enabled)
        self.denoise_threshold.set_value(denoise_threshold)
        self.denoise_strength_combo.setCurrentText("x%d" % denoise_strength)
        raw = (
            (0x40 if denoise_enabled else 0)
            | (0x20 if denoise_strength == 4 else 0)
            | denoise_threshold
        )
        self.denoise_readout_label.setText(
            "COM34 0x63 = 0x%02X  (de-noise %s, threshold %d, strength x%d)"
            % (
                raw,
                "on" if denoise_enabled else "off",
                denoise_threshold,
                denoise_strength,
            )
        )
        self._apply_mode_state()
