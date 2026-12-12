"""Qt port of the scanner worker tests (pytest-qt, no hardware).

The worker is driven with the shared fake backend/scanner.  Signals are
collected by a recorder QObject that lives on the test thread, exactly like
the GUI receives them - a plain function connected to a worker signal could
run on the worker thread.
"""
from __future__ import annotations

import logging
import queue
import time
from unittest import mock

import numpy as np
import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, QThread, Slot  # noqa: E402

from fakes import BlockingScanner, FakeBackend, FakeScanner, frame  # noqa: E402
from filmscan.processing import apply_orientation, process_frame  # noqa: E402
from filmscan.registers import FilmMode  # noqa: E402
from filmscan.ui.worker import FramePayload, ScannerThread  # noqa: E402

_MISSING = object()


class Recorder(QObject):
    """Collect the worker's signals on the thread that created this object."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list = []
        self.captures: list = []
        self.frames: list = []
        self._worker: ScannerThread | None = None

    def attach(self, worker: ScannerThread) -> None:
        self._worker = worker
        worker.event.connect(self._on_event)
        worker.capture_done.connect(self._on_capture)
        worker.frame_ready.connect(self._on_frame)

    def _assert_gui_thread(self) -> None:
        # A lambda (or any slot without a QObject receiver) could run on the
        # worker thread; every real slot must stay on the GUI thread.
        assert QThread.currentThread() is self.thread()

    @Slot(str, object)
    def _on_event(self, kind, payload):
        self._assert_gui_thread()
        self.events.append((kind, payload))

    @Slot(object)
    def _on_capture(self, payload):
        self._assert_gui_thread()
        self.captures.append(payload)

    @Slot()
    def _on_frame(self):
        self._assert_gui_thread()
        # Same handshake as the GUI: take the newest frame and clear the
        # pending notification, even when the frame is not used.
        payload = self._worker.take_frame()
        if payload is not None:
            self.frames.append(payload)


class Harness:
    """Start a ScannerThread per test and consume its signals."""

    def __init__(self, qtbot) -> None:
        self.qtbot = qtbot
        self.commands: "queue.Queue" = queue.Queue()
        self.worker: ScannerThread | None = None
        self.recorder = Recorder()
        self.seen: list = []

    def start(self, *, backend=None, scanner=None) -> None:
        backend_factory = (lambda: backend) if backend is not None else None
        scanner_factory = (lambda _backend: scanner) if scanner is not None else None
        self.worker = ScannerThread(
            self.commands,
            backend_factory=backend_factory,
            scanner_factory=scanner_factory,
        )
        self.recorder.attach(self.worker)
        self.worker.start()

    def stop(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            self.worker.request_stop()
            if not self.worker.wait(3000):
                pytest.fail("worker did not stop", pytrace=False)

    def command(self, name: str, *args) -> None:
        self.commands.put((name, args))

    def _take_event(self, kind: str, contains=None):
        # Consume in FIFO order, like the old queue helper: waiting for an
        # event also proves everything before it was emitted first.
        while self.recorder.events:
            event_kind, payload = self.recorder.events.pop(0)
            self.seen.append((event_kind, payload))
            if event_kind == kind and (
                contains is None or contains in str(payload)
            ):
                return payload
        return _MISSING

    def wait_event(self, kind: str, timeout: float = 2.0, contains=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            payload = self._take_event(kind, contains)
            if payload is not _MISSING:
                return payload
            self.qtbot.wait(10)
        pytest.fail(
            "no %r event%s within %.1fs; saw %r"
            % (
                kind,
                " containing %r" % contains if contains else "",
                timeout,
                self.recorder.events,
            )
        )

    def wait_frame(self, timeout: float = 2.0) -> FramePayload:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.recorder.frames:
                return self.recorder.frames.pop(0)
            self.qtbot.wait(10)
        pytest.fail("no frame within %.1fs" % timeout)

    def wait_capture(self, timeout: float = 2.0) -> FramePayload:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.recorder.captures:
                return self.recorder.captures.pop(0)
            self.qtbot.wait(10)
        pytest.fail("no capture within %.1fs" % timeout)

    def drain_frames(self) -> None:
        self.recorder.frames.clear()

    def connect_device(self) -> None:
        self.command("connect")
        assert self.wait_event("device") is True


@pytest.fixture
def harness(qtbot):
    helper = Harness(qtbot)
    yield helper
    helper.stop()


class TestWorkerConnection:
    def test_connect_opens_streams_initializes_sensor_and_applies_mode(
        self, harness
    ):
        backend = FakeBackend()
        harness.start(backend=backend)
        harness.connect_device()

        assert backend.opened == 1
        assert backend.streaming
        # STREAM_USB_SETTING is only written by Scanner.initialize_sensor().
        assert backend.bridge.get(0x88) == 0x20
        # SENSOR_INIT writes the soft reset value to 0x12.
        assert 0x12 in backend.sensor
        # The current film mode is applied after the sensor setup.
        assert backend.sensor.get(0x02) == 0x90  # negative mode table
        assert ("device", True) in harness.seen

        harness.command("disconnect")
        assert harness.wait_event("device") is False
        assert not backend.streaming
        assert backend.stopped == 1
        assert backend.closed == 1

    def test_driver_configured_backend_skips_sensor_initialization(self, harness):
        class DriverBackend(FakeBackend):
            sensor_configured_by_driver = True

        backend = DriverBackend()
        harness.start(backend=backend)
        harness.connect_device()

        assert 0x88 not in backend.bridge  # no STREAM_USB_SETTING
        assert 0x12 not in backend.sensor  # no SENSOR_INIT
        assert backend.sensor.get(0x02) == 0x90  # mode still applied

    def test_commands_requiring_a_device_report_an_error(self, harness):
        harness.start(backend=FakeBackend())
        harness.command("capture")
        message = harness.wait_event("error")
        assert "not connected" in message


class TestWorkerPipeline:
    def test_capture_posts_a_processed_frame(self, harness):
        harness.start(backend=FakeBackend(image=frame(20)))
        harness.connect_device()

        harness.command("capture")
        payload = harness.wait_capture()
        assert isinstance(payload, FramePayload)
        assert (payload.width, payload.height) == (12, 8)
        assert payload.mode == "negative"
        assert payload.mean == pytest.approx(20.0)
        assert payload.timestamp > 0.0
        # Negative film is inverted by apply_film_output().
        np.testing.assert_array_equal(payload.image, frame(235))

    def test_film_mode_changes_output_and_reprocesses_the_cached_frame(
        self, harness
    ):
        backend = FakeBackend(image=frame(40))
        harness.start(backend=backend)
        harness.connect_device()

        harness.command("capture")
        harness.wait_capture()
        harness.drain_frames()

        harness.command("apply_mode", "slide")
        harness.wait_event("status", contains="film mode: slide")
        # Sensor table for slide was applied ...
        assert backend.sensor.get(0x02) == 0x75
        # ... and the cached raw frame is immediately reprocessed.
        payload = harness.wait_frame()
        assert payload.mode == "slide"
        np.testing.assert_array_equal(payload.image, frame(40))

    def test_set_process_uses_the_color_pipeline(self, harness):
        harness.start(backend=FakeBackend(image=frame(20)))
        harness.connect_device()

        harness.command("set_process", True, 256.0)
        harness.wait_event("status", contains="processing on")
        harness.drain_frames()

        harness.command("capture")
        payload = harness.wait_capture()
        expected = process_frame(frame(20), FilmMode.NEGATIVE, 256.0)
        np.testing.assert_array_equal(payload.image, expected)

    def test_payload_reports_clipped_percent(self, harness):
        harness.start(backend=FakeBackend(image=frame(255)))
        harness.connect_device()
        harness.command("capture")
        payload = harness.wait_capture()
        assert payload.clipped == pytest.approx(100.0)

    def test_capture_metadata_includes_the_sensor_snapshot(self, harness):
        harness.start(backend=FakeBackend())
        harness.connect_device()
        harness.command("capture")
        payload = harness.wait_capture()
        assert "aec" in payload.metadata["sensor"]
        assert "gain" in payload.metadata["sensor"]
        assert payload.metadata["context"]["mode"] == "negative"
        assert payload.metadata["context"]["orientation"] == {
            "mirror": False,
            "flip": False,
            "rotation": 0,
        }

    def test_exposure_command_reaches_the_scanner(self, harness):
        backend = FakeBackend()
        harness.start(backend=backend)
        harness.connect_device()

        harness.command("set_exposure", 16, 3)
        harness.wait_event("status", contains="exposure applied")
        # AEC is 17-bit: 0x10 = AEC[10:3], 0x04[2:0] = AEC[2:0],
        # 0x45[5:0] = AEC[16:11].
        assert backend.sensor.get(0x10) == 16 >> 3
        assert backend.sensor.get(0x04) & 0x07 == 16 & 0x07
        assert backend.sensor.get(0x45) & 0x3F == 0
        assert backend.sensor.get(0x00) == 3
        assert backend.sensor.get(0x13) & 0x05 == 0  # manual AEC and AGC

    def test_aec_and_gain_commands_write_their_own_values(self, harness):
        backend = FakeBackend()
        harness.start(backend=backend)
        harness.connect_device()
        backend.sensor[0x13] = 0x07  # both automatic modes on

        harness.command("set_aec", 0x120)
        harness.wait_event("status", contains="AEC=288")
        assert backend.sensor.get(0x13) == 0x06  # AEC manual, AGC still auto

        backend.sensor[0x13] = 0x07
        harness.command("set_gain", 0x20)
        harness.wait_event("status", contains="gain applied: 32")
        assert backend.sensor.get(0x13) == 0x03  # AGC manual, AEC still auto
        assert backend.sensor.get(0x00) == 0x20

    def test_register_read_and_write(self, harness):
        backend = FakeBackend()
        harness.start(backend=backend)
        harness.connect_device()
        backend.bridge[0xF6] = 0x12

        harness.command("register_read", "bridge", 0xF6)
        result = harness.wait_event("register")
        assert result["operation"] == "read"
        assert result["value"] == 0x12

        harness.command("register_write", "sensor", 0x0A, 0x55)
        written = harness.wait_event("register")
        assert written["operation"] == "write"
        assert backend.sensor.get(0x0A) == 0x55

    def test_calibrate_flat_stores_the_field_and_enables_shading(self, harness):
        harness.start(backend=FakeBackend(image=frame(200)))
        harness.connect_device()

        harness.command("calibrate_flat")
        flat = harness.wait_event("flat")
        assert (flat["width"], flat["height"]) == (12, 8)
        state = harness.wait_event("shading")
        assert state["enabled"]

    def test_textured_flat_field_is_rejected(self, harness):
        scanner = FakeScanner()
        pattern = np.tile(np.array([20, 220], dtype=np.uint8), (8, 6))
        scanner.flat_image = np.repeat(pattern[:, :12, None], 3, axis=2)
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()

        harness.command("calibrate_flat")
        message = harness.wait_event("error")
        assert "empty film gate" in message
        assert harness.worker._flat is None
        assert not harness.worker._shading_enabled

    def test_auto_exposure_and_calibration_light_the_lamp_outside_preview(
        self, harness
    ):
        scanner = FakeScanner()
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()
        assert scanner.lamp_calls == [False]

        harness.command("auto_exposure")
        harness.wait_event("aec")
        assert scanner.lamp_calls == [False, True, False]

        harness.command("calibrate_flat")
        harness.wait_event("flat")
        assert scanner.lamp_calls == [False, True, False, True, False]

    def test_mismatched_flat_field_disables_shading(self, harness):
        harness.start(backend=FakeBackend(), scanner=FakeScanner(image=frame(10)))
        harness.connect_device()
        harness.worker._flat = np.zeros((4, 4, 3), dtype=np.uint8)
        harness.worker._shading_enabled = True

        harness.command("capture")
        message = harness.wait_event("error")
        assert "flat field" in message
        assert not harness.worker._shading_enabled

    def test_orientation_is_applied_and_reprocesses_the_cached_frame(
        self, harness
    ):
        harness.start(backend=FakeBackend(image=frame(40)))
        harness.connect_device()

        harness.command("capture")
        payload = harness.wait_capture()
        harness.drain_frames()

        harness.command("set_orientation", True, False, 90)
        harness.wait_event("status", contains="orientation")
        reprocessed = harness.wait_frame()
        expected = apply_orientation(payload.image, mirror=True, rotation=90)
        np.testing.assert_array_equal(reprocessed.image, expected)

    def test_orientation_survives_color_processing(self, harness):
        source = frame(40)
        harness.start(backend=FakeBackend(image=source))
        harness.connect_device()
        harness.command("set_process", True, 256.0)
        harness.wait_event("status", contains="processing")
        harness.command("set_orientation", False, False, 90)
        harness.wait_event("status", contains="orientation")

        harness.command("capture")
        payload = harness.wait_capture()
        expected = apply_orientation(
            process_frame(source, FilmMode.NEGATIVE, 256.0), rotation=90
        )
        np.testing.assert_array_equal(payload.image, expected)


class TestWorkerPreview:
    def test_backlight_follows_preview(self, harness):
        scanner = FakeScanner()
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()
        # The stream is open after connect, but the lamp stays off until the
        # user starts the preview.
        assert scanner.lamp_calls == [False]

        harness.command("start_preview")
        harness.wait_event("preview")
        harness.wait_frame()
        assert scanner.lamp_calls == [False, True]

        harness.command("stop_preview")
        assert harness.wait_event("preview") is False
        assert scanner.lamp_calls == [False, True, False]

    def test_capture_without_preview_lights_the_lamp_only_for_the_grab(
        self, harness
    ):
        scanner = FakeScanner()
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()
        harness.command("capture")
        harness.wait_capture()
        assert scanner.lamp_calls == [False, True, False]

    def test_button_press_performs_a_capture(self, harness):
        # The physical button is polled whenever the scanner is connected,
        # even when the preview is paused.
        scanner = FakeScanner(image=frame(30))
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()

        scanner.poll_results = [True]
        payload = harness.wait_capture()
        assert scanner.poll_calls >= 1
        np.testing.assert_array_equal(payload.image, frame(225))

    def test_button_press_during_preview_performs_a_capture(self, harness):
        scanner = FakeScanner(image=frame(30))
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()

        harness.command("start_preview")
        harness.wait_event("preview")
        scanner.poll_results = [True]
        payload = harness.wait_capture()
        assert scanner.poll_calls >= 1
        np.testing.assert_array_equal(payload.image, frame(225))
        # The lamp stays on for the preview; the capture does not toggle it.
        assert scanner.lamp_calls == [False, True]

        harness.command("stop_preview")
        assert harness.wait_event("preview") is False

    def test_preview_degrades_gracefully_without_poll_button(self, harness):
        scanner = FakeScanner(image=frame(10))
        scanner.poll_button = None  # type: ignore[assignment]
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()

        harness.command("start_preview")
        harness.wait_event("preview")
        harness.wait_frame()  # a live frame arrived
        harness.command("stop_preview")
        assert harness.wait_event("preview") is False
        assert "error" not in [kind for kind, _ in harness.seen]
        assert "error" not in [kind for kind, _ in harness.recorder.events]


class TestWorkerBracket:
    PROFILE = {
        "frames": 3,
        "ev_step": 2.0,
        "align": False,
        "settle_frames": 2,
        "method": "mertens",
    }

    def start_with_profile(self, harness, scanner=None, **overrides):
        scanner = scanner if scanner is not None else FakeScanner()
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()
        profile = dict(self.PROFILE)
        profile.update(overrides)
        harness.command("set_bracket_profile", profile)
        harness.wait_event("status", contains="multi-exposure")
        return scanner

    def test_bracket_capture_emits_progress_and_one_payload(self, harness):
        scanner = self.start_with_profile(harness)
        harness.command("capture_bracket")
        payload = harness.wait_capture()
        harness.wait_event("status", contains="bracket captured")

        progress = [data for kind, data in harness.seen if kind == "bracket"]
        assert [item["index"] for item in progress] == [1, 2, 3]
        assert {item["total"] for item in progress} == {3}
        assert [item["ev"] for item in progress] == [-2.0, 0.0, 2.0]

        bracket = payload.metadata["bracket"]
        assert bracket["frames"] == 3
        assert bracket["base_aec"] == 128
        assert bracket["base_gain"] == 0
        assert [step["aec"] for step in bracket["steps"]] == [32, 128, 512]
        assert bracket["settle_frames"] == 2
        assert bracket["aligned"] is False
        assert bracket["gain_fallback"] is False
        assert bracket["aec_clipped"] is False
        assert bracket["duration_s"] >= 0.0
        # The sensor snapshot and the processing context ride with it.
        assert payload.metadata["sensor"]["aec"] == 0x123
        assert payload.metadata["context"]["mode"] == "negative"
        assert payload.metadata["app"]["name"] == "filmscan"
        # One burst, one payload: no second capture sneaks in.
        harness.qtbot.wait(50)
        assert harness.recorder.captures == []
        assert scanner.bracket_steps == [(32, 0), (128, 0), (512, 0)]
        assert scanner.bracket_settle == 2

    def test_profile_options_reach_the_burst(self, harness):
        scanner = self.start_with_profile(
            harness, average_ev_frames=2, highlight_base=False
        )
        harness.command("capture_bracket")
        payload = harness.wait_capture()
        harness.wait_event("status", contains="bracket captured")
        # Only the +EV step is averaged.
        assert scanner.bracket_averages == [1, 1, 2]
        assert scanner.bracket_highlight is False
        bracket = payload.metadata["bracket"]
        assert bracket["average_ev_frames"] == 2
        assert bracket["highlight_base"] is False

    def test_despeckle_option_reaches_the_merge(self, harness, monkeypatch):
        calls = []

        def fake_despeckle(image):
            calls.append(image.shape)
            return image

        monkeypatch.setattr("filmscan.ui.worker.despeckle_chroma", fake_despeckle)
        self.start_with_profile(harness, despeckle=True)
        harness.command("capture_bracket")
        payload = harness.wait_capture()
        harness.wait_event("status", contains="bracket captured")
        assert calls
        assert payload.metadata["bracket"]["despeckle"] is True

    def test_despeckle_is_off_by_default(self, harness, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "filmscan.ui.worker.despeckle_chroma",
            lambda image: calls.append(1) or image,
        )
        self.start_with_profile(harness)
        harness.command("capture_bracket")
        harness.wait_capture()
        assert not calls

    def test_aec_clipped_is_reported_when_frames_do_not_get_brighter(
        self, harness, caplog
    ):
        scanner = FakeScanner()
        scanner.bracket_frames = [frame(100), frame(100), frame(100)]
        self.start_with_profile(harness, scanner=scanner)
        with caplog.at_level(logging.WARNING, logger="filmscan.ui.worker"):
            harness.command("capture_bracket")
            payload = harness.wait_capture()
            harness.wait_event("status", contains="bracket captured")
        assert payload.metadata["bracket"]["aec_clipped"] is True
        assert "not brighter" in caplog.text

    def test_aec_clipped_is_false_when_frames_get_brighter(self, harness):
        scanner = FakeScanner()
        scanner.bracket_frames = [frame(10), frame(20), frame(40)]
        self.start_with_profile(harness, scanner=scanner)
        harness.command("capture_bracket")
        payload = harness.wait_capture()
        harness.wait_event("status", contains="bracket captured")
        assert payload.metadata["bracket"]["aec_clipped"] is False

    def test_bracket_lights_the_lamp_outside_preview(self, harness):
        scanner = self.start_with_profile(harness)
        harness.command("capture_bracket")
        harness.wait_capture()
        assert scanner.lamp_calls == [False, True, False]

    def test_bracket_cancel_stops_after_the_current_frame(self, harness):
        scanner = self.start_with_profile(harness)
        scanner.bracket_block = True
        harness.command("capture_bracket")
        assert scanner.bracket_entered.wait(2.0)
        harness.wait_event("bracket")  # the first frame was captured
        harness.worker.request_bracket_cancel()
        scanner.bracket_release.set()

        harness.wait_event("status", contains="bracket cancelled")
        assert not any(kind == "error" for kind, _ in harness.seen)
        harness.qtbot.wait(50)
        assert harness.recorder.captures == []
        assert scanner.debounce_resets == 1
        # The Image tab was refreshed from the (fake) restored sensor state.
        assert scanner.calls.count("read_picture_quality") >= 2

    def test_not_connected_reports_an_error(self, harness):
        harness.start(backend=FakeBackend())
        harness.command("set_bracket_profile", self.PROFILE)
        harness.wait_event("status", contains="multi-exposure")
        harness.command("capture")
        message = harness.wait_event("error")
        assert "not connected" in message

    def test_physical_button_performs_a_single_capture(self, harness):
        # The device button cannot know which toolbar action was meant, so it
        # always takes a single frame; brackets are explicit.
        scanner = self.start_with_profile(harness)
        scanner.poll_results = [True]
        payload = harness.wait_capture()
        assert "bracket" not in payload.metadata
        assert not any(
            isinstance(call, tuple) and call[0] == "capture_bracket"
            for call in scanner.calls
        )
        assert "capture" in scanner.calls

    def test_backend_error_mid_burst_restores_and_reports(self, harness):
        scanner = self.start_with_profile(harness)
        scanner.bracket_error = RuntimeError("boom")
        scanner.bracket_error_at = 1
        harness.command("capture_bracket")
        message = harness.wait_event("error")
        assert "boom" in message
        harness.qtbot.wait(50)
        assert harness.recorder.captures == []
        assert scanner.debounce_resets == 1
        assert scanner.calls.count("read_picture_quality") >= 2

    def test_stop_during_a_burst_finishes_promptly(self, harness):
        scanner = self.start_with_profile(harness)
        scanner.bracket_block = True
        harness.command("capture_bracket")
        assert scanner.bracket_entered.wait(2.0)
        harness.worker.request_stop()
        scanner.bracket_release.set()
        assert harness.worker.wait(3000)
        assert harness.recorder.captures == []

    def test_fused_frame_becomes_the_cached_raw_frame(self, harness):
        self.start_with_profile(harness)
        harness.command("capture_bracket")
        payload = harness.wait_capture()
        harness.wait_event("status", contains="bracket captured")
        harness.drain_frames()

        harness.command("set_orientation", True, False, 90)
        harness.wait_event("status", contains="orientation")
        reprocessed = harness.wait_frame()
        expected = apply_orientation(payload.image, mirror=True, rotation=90)
        np.testing.assert_array_equal(reprocessed.image, expected)

    def test_turning_the_profile_off_restores_single_capture(self, harness):
        scanner = self.start_with_profile(harness)
        harness.command("set_bracket_profile", None)
        harness.wait_event("status", contains="multi-exposure: off")
        harness.command("capture")
        harness.wait_capture()
        assert "capture" in scanner.calls
        assert not any(
            isinstance(call, tuple) and call[0] == "capture_bracket"
            for call in scanner.calls
        )

    def test_invalid_profile_is_reported(self, harness):
        harness.start(backend=FakeBackend())
        harness.connect_device()
        harness.command("set_bracket_profile", {"frames": 6})
        message = harness.wait_event("error")
        assert "set bracket profile" in message

    def test_real_scanner_burst_end_to_end(self, harness):
        backend = FakeBackend(image=frame(20, shape=(16, 16, 3)))
        harness.start(backend=backend)  # default factory: the real Scanner
        harness.connect_device()
        harness.command("set_exposure", 128, 0)
        harness.wait_event("status", contains="exposure applied")
        harness.command("set_bracket_profile", self.PROFILE)
        harness.wait_event("status", contains="multi-exposure")
        before = {
            reg: backend.sensor.get(reg)
            for reg in (0x10, 0x04, 0x45, 0x00, 0x13, 0x02, 0x16, 0x01)
        }

        harness.command("capture_bracket")
        payload = harness.wait_capture()
        harness.wait_event("status", contains="bracket captured")
        steps = payload.metadata["bracket"]["steps"]
        assert [step["aec"] for step in steps] == [32, 128, 512]
        assert payload.metadata["bracket"]["base_aec"] == 128
        # Three steps, two discarded frames each, all accepting blanks.  The
        # fake returns one frozen frame, so a step never "settles": each step
        # runs into the content-aware cap instead of exactly three grabs.
        # Three warmup grabs follow the stream start.
        assert len(backend.grabs) <= 3 + 3 * ((2 + 1) * 3 + 2)
        assert all(grab["allow_blank"] for grab in backend.grabs)
        # The fake returns the same frame for every grab, so the sanity check
        # reports that the higher-EV steps did not get brighter.
        assert payload.metadata["bracket"]["aec_clipped"] is True
        # The exposure and mode registers were restored after the burst.
        assert backend.sensor[0x10] == 128 >> 3
        # ... and the whole picture state is exactly what it was before.
        assert {
            reg: backend.sensor.get(reg) for reg in before
        } == before


class TestWorkerImageControls:
    def connect_and_read(self, harness) -> FakeScanner:
        scanner = FakeScanner()
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.command("connect")
        # connect posts the picture-quality state before the device event
        harness.wait_event("image_controls")
        harness.wait_event("device")
        return scanner

    def test_connect_posts_the_picture_quality_state(self, harness):
        self.connect_and_read(harness)
        state = next(
            payload for kind, payload in harness.seen if kind == "image_controls"
        )
        assert state["aec"] == 0x123
        assert state["red"] == 0x80

    def test_white_balance_reaches_the_scanner_and_is_read_back(self, harness):
        scanner = self.connect_and_read(harness)
        harness.command("set_wb", 0x70, 0x60, 0x50)
        harness.wait_event("image_controls")
        assert ("set_white_balance", 0x70, 0x60, 0x50) in scanner.calls

    def test_picture_modes_reach_the_scanner(self, harness):
        scanner = self.connect_and_read(harness)
        harness.command("set_picture_modes", True, False, True)
        harness.wait_event("image_controls")
        assert ("set_picture_modes", True, False, True) in scanner.calls

    def test_targets_and_digital_gain_reach_the_scanner(self, harness):
        scanner = self.connect_and_read(harness)
        harness.command("set_ae_targets", 0x90, 0x40, 16)
        harness.wait_event("image_controls")
        assert ("set_ae_targets", 0x90, 0x40, 16) in scanner.calls
        harness.command("set_digital_gain", 2)
        harness.wait_event("image_controls")
        assert ("set_digital_gain", 2) in scanner.calls

    def test_denoise_reaches_the_scanner(self, harness):
        scanner = self.connect_and_read(harness)
        harness.command("set_denoise", False, 9, 4)
        harness.wait_event("image_controls")
        assert ("set_denoise", False, 9, 4) in scanner.calls

    def test_preview_is_rate_limited(self, harness):
        with mock.patch("filmscan.ui.worker.PREVIEW_INTERVAL", 0.2):
            harness.start(backend=FakeBackend(), scanner=FakeScanner())
            harness.connect_device()
            harness.command("start_preview")
            harness.wait_event("preview")
            harness.wait_frame()  # the first frame is shown immediately
            start = time.monotonic()
            harness.wait_frame(timeout=2.0)
            assert time.monotonic() - start >= 0.1
            harness.command("stop_preview")
            harness.wait_event("preview")


class TestWorkerErrors:
    def test_capture_exception_posts_an_error_and_keeps_the_worker_alive(
        self, harness, caplog
    ):
        scanner = FakeScanner()
        scanner.capture_error = RuntimeError("boom")
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()

        with caplog.at_level(logging.ERROR, logger="filmscan.ui.worker"):
            harness.command("capture")
            message = harness.wait_event("error")
        assert "boom" in message
        assert any(
            record.levelno >= logging.ERROR and record.exc_info
            for record in caplog.records
        )
        assert harness.worker.isRunning()

    def test_preview_failure_reconnects_once_and_leaves_preview_off(self, harness):
        scanner = FakeScanner()
        scanner.capture_error = RuntimeError("usb gone")
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()

        harness.command("start_preview")
        assert harness.wait_event("preview") is True
        harness.wait_event("error", contains="capture failed")
        assert harness.wait_event("preview") is False
        # Exactly one clean reconnect: the device goes off, then on again.
        assert harness.wait_event("device") is False
        assert harness.wait_event("device") is True
        harness.wait_event("status", contains="reconnected")

        # No rapid reconnect loop: the preview stays off.
        assert harness.worker._preview is False
        assert scanner.closed >= 1


class TestWorkerShutdown:
    def test_request_stop_is_cooperative_while_a_capture_blocks(self, harness):
        scanner = BlockingScanner()
        harness.start(backend=FakeBackend(), scanner=scanner)
        harness.connect_device()

        harness.command("capture")
        assert scanner.entered.wait(2.0)
        harness.worker.request_stop()
        # The thread cannot finish while the capture is still blocked ...
        assert not harness.worker.wait(200)
        # ... and exits cleanly (COM released, device closed) once it returns.
        scanner.release.set()
        assert harness.worker.wait(3000)


class TestFrameSlot:
    def test_keeps_the_newest_frame_and_coalesces_notifications(self, qapp):
        worker = ScannerThread(queue.Queue())
        notifications = []

        class Sink(QObject):
            @Slot()
            def on_frame(self):
                notifications.append(1)

        sink = Sink()
        worker.frame_ready.connect(sink.on_frame)
        first = FramePayload(np.zeros((2, 2, 3), np.uint8), 0.0, 0.0, 2, 2, 0.0)
        second = FramePayload(np.ones((2, 2, 3), np.uint8), 0.0, 0.0, 2, 2, 0.0)

        worker._put_latest_frame(first)
        worker._put_latest_frame(second)
        qapp.processEvents()
        assert len(notifications) == 1  # one pending notification only
        assert worker.take_frame() is second  # newest frame wins

        worker._put_latest_frame(first)
        qapp.processEvents()
        assert len(notifications) == 2  # slot cleared, delivery resumes

    def test_discarding_a_pending_frame_clears_the_slot(self, qapp):
        worker = ScannerThread(queue.Queue())
        payload = FramePayload(np.zeros((2, 2, 3), np.uint8), 0.0, 0.0, 2, 2, 0.0)
        worker._put_latest_frame(payload)
        # A capture supersedes a preview frame that is still pending.
        worker._discard_pending_frame()
        assert worker.take_frame() is None
