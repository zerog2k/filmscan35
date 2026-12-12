"""Widget tests for the Qt advanced panel (offscreen)."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from fakes import FakeScanner  # noqa: E402
from PySide6.QtWidgets import QPushButton  # noqa: E402
from filmscan.ui.controls import AdvancedPanel, LabeledSlider  # noqa: E402


@pytest.fixture
def panel(qtbot):
    panel = AdvancedPanel()
    qtbot.addWidget(panel)
    panel.show()
    qtbot.wait(10)
    panel.set_connected(True)
    panel.sent = []
    panel.notified = []
    panel.command.connect(lambda name, args: panel.sent.append((name, args)))
    panel.notify.connect(panel.notified.append)
    return panel


def test_manual_editors_send_their_own_values(panel):
    # The automatic modes start on, so the editors are disabled first.
    panel.auto_exposure_check.setChecked(False)
    panel.auto_gain_check.setChecked(False)
    panel.sent.clear()
    panel.aec_slider.set_value(100)
    panel.gain_slider.set_value(7)
    panel.apply_exposure_button.click()
    panel.apply_gain_button.click()
    assert panel.sent == [("set_aec", (100,)), ("set_gain", (7,))]


def test_auto_switches_apply_immediately(panel):
    panel.sent.clear()
    panel.auto_gain_check.setChecked(False)
    assert panel.sent == [("set_picture_modes", (None, False, None))]
    panel.auto_wb_check.setChecked(False)
    assert panel.sent[-1] == ("set_picture_modes", (None, None, False))


def test_apply_targets_sends_the_luminance_window(panel):
    panel.aew_slider.set_value(0x90)
    panel.aeb_slider.set_value(0x40)
    panel.apply_targets_button.click()
    assert panel.sent[-1] == ("set_ae_targets", (0x90, 0x40, None))
    # The ceiling is a gain limit and is applied immediately, only while
    # automatic gain is on.
    panel.sent.clear()
    panel.ceiling_combo.setCurrentText("16x")
    assert panel.sent[-1] == ("set_ae_targets", (None, None, 16))
    panel.auto_gain_check.setChecked(False)
    panel.sent.clear()
    panel.ceiling_combo.setCurrentText("8x")
    assert panel.sent == []


def test_white_balance_and_denoise_commands(panel):
    panel.auto_wb_check.setChecked(False)
    panel.sent.clear()
    panel.wb_sliders["red"].set_value(0x70)
    panel.apply_wb_button.click()
    assert panel.sent[-1] == ("set_wb", (0x70, 0x80, 0x80))

    panel.denoise_check.setChecked(True)
    panel.denoise_threshold.set_value(9)
    panel.denoise_strength_combo.setCurrentText("x4")
    panel.apply_denoise_button.click()
    assert panel.sent[-1] == ("set_denoise", (True, 9, 4))


def test_shading_applies_on_change_and_release(panel):
    panel.shading_check.click()
    assert panel.sent[-1] == ("set_shading", (True, 1.0))
    panel.strength_slider.set_value(1.5)
    panel.strength_slider.slider.sliderReleased.emit()
    assert panel.sent[-1] == ("set_shading", (True, 1.5))


def test_shading_applies_on_keyboard_step(panel):
    from PySide6.QtWidgets import QAbstractSlider

    panel.shading_check.click()
    panel.sent.clear()
    panel.strength_slider.slider.triggerAction(
        QAbstractSlider.SliderAction.SliderSingleStepAdd
    )
    assert panel.sent[-1][0] == "set_shading"
    assert panel.sent[-1][1][1] == pytest.approx(
        panel.strength_slider.value()
    )


def test_register_read_and_write(panel):
    panel.register_edit.setText("0xF6")
    panel.read_button.click()
    assert panel.sent[-1] == ("register_read", ("bridge", 0xF6))

    panel.target_combo.setCurrentText("sensor")
    panel.register_edit.setText("0x0A")
    panel.value_edit.setText("55")
    panel.write_button.click()
    assert panel.sent[-1] == ("register_write", ("sensor", 0x0A, 0x55))


def test_invalid_register_notifies_and_sends_nothing(panel):
    panel.register_edit.setText("zz")
    panel.read_button.click()
    assert panel.sent == []
    assert panel.notified and panel.notified[0].startswith("ERROR:")


def test_worker_updates_do_not_echo_commands(panel):
    panel.set_image_controls(FakeScanner().read_picture_quality())
    assert panel.sent == []  # setValue/setChecked must not feed back
    assert panel.aec_slider.value() == 0x123
    assert "COM34" in panel.denoise_readout_label.text()


def test_shading_state_update_does_not_send(panel):
    panel.set_shading_state(True, 0.5)
    assert panel.shading_check.isChecked()
    assert panel.strength_slider.value() == pytest.approx(0.5)
    assert panel.sent == []


def test_set_connected_enables_device_widgets_only(panel):
    panel.set_connected(True)
    # The automatic modes are on by default, so the editors are overridden.
    assert not panel.aec_slider.isEnabled()
    panel.auto_exposure_check.setChecked(False)
    assert panel.aec_slider.isEnabled()
    assert panel.process_check.isEnabled()  # host-side stays usable
    assert panel.target_combo.isEnabled()  # register target is never disabled

    panel.set_connected(False)
    assert not panel.aec_slider.isEnabled()
    assert panel.process_check.isEnabled()
    assert panel.target_combo.isEnabled()


def test_auto_modes_disable_the_overridden_editors(panel):
    panel.set_connected(True)
    assert panel.auto_exposure_check.isChecked()
    assert not panel.aec_slider.isEnabled()
    assert panel.exposure_auto_note.isVisible()
    panel.auto_exposure_check.setChecked(False)
    assert panel.aec_slider.isEnabled()
    assert not panel.exposure_auto_note.isVisible()


def test_targets_follow_the_auto_loops(panel):
    panel.set_connected(True)
    panel.auto_exposure_check.setChecked(False)
    panel.auto_gain_check.setChecked(False)
    assert not panel.aew_slider.isEnabled()
    assert not panel.aeb_slider.isEnabled()
    assert not panel.ceiling_combo.isEnabled()
    assert panel.targets_note.isVisible()
    panel.auto_gain_check.setChecked(True)
    assert panel.aew_slider.isEnabled()
    assert panel.ceiling_combo.isEnabled()


def test_white_balance_editor_follows_awb(panel):
    panel.set_connected(True)
    assert not panel.wb_sliders["red"].isEnabled()
    assert not panel.wb_auto_note.isHidden()
    panel.auto_wb_check.setChecked(False)
    assert panel.wb_sliders["red"].isEnabled()
    assert panel.wb_auto_note.isHidden()


def test_readback_does_not_trigger_mode_commands(panel):
    panel.sent.clear()
    panel.set_image_controls(
        {
            "auto_exposure": False,
            "auto_gain": False,
            "auto_white_balance": False,
        }
    )
    assert panel.sent == []


def test_color_tab_sends_the_process_settings(panel):
    panel.process_check.click()  # on
    assert panel.sent[-1] == ("set_process", (True, 256.0))
    panel.matrix_edit.setText("128")
    panel.matrix_edit.editingFinished.emit()
    assert panel.sent[-1] == ("set_process", (True, 128.0))


def test_invalid_matrix_scale_notifies_and_sends_nothing(panel):
    panel.matrix_edit.setText("nope")
    panel.matrix_edit.editingFinished.emit()
    assert panel.notified and panel.notified[-1].startswith("ERROR:")
    assert panel.sent == []


def test_worker_setters_update_the_widgets(panel):
    panel.set_aec(512)
    assert panel.aec_slider.value() == 512
    panel.set_register_result("bridge 0xF6 = 0x12 (18)")
    assert panel.register_result_label.text() == "bridge 0xF6 = 0x12 (18)"
    panel.set_info("Backend: fake")
    assert panel.info_text.toPlainText() == "Backend: fake"


def test_flat_state_label_shows_loaded_calibration(panel):
    assert panel.flat_state_label.text() == "No flat field loaded"
    panel.set_flat_state(True, 2592, 1680)
    assert panel.flat_state_label.text() == "Flat field loaded (2592x1680)"
    panel.set_flat_state(False)
    assert panel.flat_state_label.text() == "No flat field loaded"


def test_buttons_do_not_stretch_across_a_tab(panel):
    for button in panel.findChildren(QPushButton):
        assert button.maximumWidth() <= 260


def test_gain_slider_shows_the_multiplier(panel):
    panel.gain_slider.set_value(16)
    assert panel.gain_slider.suffix_label.text() == "2x"
    panel.gain_slider.set_value(95)
    assert panel.gain_slider.suffix_label.text() == "7.75x"
    panel.gain_slider.spin.setValue(0)
    assert panel.gain_slider.suffix_label.text() == "1x"


def test_bracket_presets_produce_profiles_and_offsets(panel):
    panel.bracket_combo.setCurrentIndex(0)  # 3 frames, +/-1 EV
    assert panel.bracket_profile() == {
        "frames": 3,
        "ev_step": 1.0,
        "align": False,
        "settle_frames": 3,
        "method": "mertens",
        "average_ev_frames": 1,
        "highlight_base": False,
        "despeckle": False,
    }
    assert panel.bracket_offsets_label.text() == "-1 / 0 / +1 EV"
    assert not panel.bracket_range.isEnabled()

    panel.bracket_combo.setCurrentIndex(1)  # 3 frames, +/-0.5 EV
    assert panel.bracket_profile()["ev_step"] == 0.5
    assert panel.bracket_offsets_label.text() == "-0.5 / 0 / +0.5 EV"
    # The old 3-frame +/-2 EV preset was removed as too wide.
    assert panel.bracket_combo.findText("3 frames, \u00b12 EV") == -1
    # There is no "Off" entry: the mode is chosen by which capture button runs.
    assert all(
        panel.bracket_combo.itemData(index) is not None
        for index in range(panel.bracket_combo.count())
    )

    panel.bracket_combo.setCurrentIndex(2)  # 5 frames, +/-1 EV
    assert panel.bracket_profile()["frames"] == 5
    assert panel.bracket_profile()["ev_step"] == 0.5
    assert panel.bracket_offsets_label.text() == "-1 / -0.5 / 0 / +0.5 / +1 EV"

    panel.bracket_combo.setCurrentIndex(3)  # 5 frames, +/-2 EV
    assert panel.bracket_profile()["ev_step"] == 1.0
    assert panel.bracket_offsets_label.text() == "-2 / -1 / 0 / +1 / +2 EV"

    panel.bracket_combo.setCurrentIndex(4)  # asymmetric preset
    assert panel.bracket_profile()["offsets"] == [-1.0, 0.0, 1.5]
    assert panel.bracket_offsets_label.text() == "-1 / 0 / +1.5 EV"


def test_bracket_custom_frames_and_range(panel):
    panel.bracket_combo.setCurrentIndex(5)  # Custom
    assert panel.bracket_range.isEnabled()
    panel.bracket_frames.setCurrentIndex(1)  # 5 frames
    panel.bracket_range.setValue(1.5)
    profile = panel.bracket_profile()
    assert profile["frames"] == 5
    assert profile["ev_step"] == pytest.approx(0.75)
    assert panel.bracket_offsets_label.text() == "-1.5 / -0.75 / 0 / +0.75 / +1.5 EV"


def test_bracket_changed_signal(panel):
    changed = []
    panel.bracket_changed.connect(changed.append)
    panel.bracket_combo.setCurrentIndex(1)  # 3 frames, +/-0.5 EV
    assert changed[-1]["frames"] == 3
    panel.bracket_average.setCurrentIndex(1)  # 2 frames
    assert changed[-1]["average_ev_frames"] == 2
    panel.bracket_highlight.setChecked(True)
    assert changed[-1]["highlight_base"] is True
    panel.bracket_align.click()
    assert changed[-1]["align"] is True
    panel.bracket_combo.setCurrentIndex(5)  # Custom
    panel.bracket_frames.setCurrentIndex(1)  # 5 frames
    panel.bracket_range.setValue(1.0)
    assert changed[-1]["ev_step"] == pytest.approx(0.5)
    panel.bracket_combo.setCurrentIndex(0)
    assert changed[-1]["frames"] == 3


def test_bracket_controls_have_tooltips_and_follow_connection(panel):
    for widget in (
        panel.bracket_combo,
        panel.bracket_frames,
        panel.bracket_range,
        panel.bracket_average,
        panel.bracket_highlight,
        panel.bracket_align,
        panel.bracket_offsets_label,
    ):
        assert widget.toolTip()
    panel.set_connected(False)
    assert not panel.bracket_group.isEnabled()
    panel.set_connected(True)
    assert panel.bracket_group.isEnabled()


class TestLabeledSlider:
    def test_step_and_decimals(self, qtbot):
        slider = LabeledSlider(0.0, 2.0, 1.0, step=0.05, decimals=2)
        qtbot.addWidget(slider)
        values = []
        slider.valueChanged.connect(values.append)
        slider.slider.setValue(30)  # 30 * 0.05 = 1.5
        assert slider.value() == pytest.approx(1.5)
        assert values[-1] == pytest.approx(1.5)

    def test_set_value_is_silent(self, qtbot):
        slider = LabeledSlider(0, 255, 0x80)
        qtbot.addWidget(slider)
        values = []
        slider.valueChanged.connect(values.append)
        slider.set_value(10)
        assert values == []
        assert slider.value() == 10
