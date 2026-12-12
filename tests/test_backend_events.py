"""Offline tests for physical button polling (no hardware needed)."""
import unittest
from unittest import mock

from filmscan.backends.base import ScannerBackend
from filmscan.scanner import BUTTON_DEBOUNCE, Scanner

RELEASED = 0xFF
PRESSED = 0xFB  # bit 2 cleared; on hardware GPIO2 is the only pin that moves


class FakeBackend(ScannerBackend):
    name = "fake"

    def __init__(self, gpio=RELEASED, packets=()):
        self.gpio = gpio
        self.packets = list(packets)
        self.event_source = "button" if self._has_pipe else None

    _has_pipe = False

    def open(self):
        pass

    def close(self):
        pass

    def write_bridge_register(self, reg, value):
        pass

    def read_bridge_register(self, reg):
        return self.gpio if reg == 0x22 else 0

    def start_stream(self):
        pass

    def stop_stream(self):
        pass

    def grab_frame(self, timeout=5.0):
        raise NotImplementedError

    def read_event(self, timeout=0.0):
        return self.packets.pop(0) if self.packets else None


class EventPipeBackend(FakeBackend):
    _has_pipe = True


class PollButtonTests(unittest.TestCase):
    def setUp(self):
        self.scanner = Scanner(FakeBackend())

    def test_released_button_reports_nothing(self):
        self.assertFalse(self.scanner.poll_button())

    def test_press_edge_is_reported_once(self):
        backend = self.scanner.backend
        backend.gpio = 0xF9
        self.assertTrue(self.scanner.poll_button())
        # Still held: no repeat.
        self.assertFalse(self.scanner.poll_button())
        # Released, then pressed again after the debounce window.
        backend.gpio = RELEASED
        self.assertFalse(self.scanner.poll_button())
        with mock.patch("filmscan.scanner.BUTTON_DEBOUNCE", 0.0):
            backend.gpio = 0xF9
            self.assertTrue(self.scanner.poll_button())

    def test_short_press_release_press_is_debounced(self):
        clock = [0.0]
        backend = self.scanner.backend
        with mock.patch("filmscan.scanner.time.monotonic", side_effect=lambda: clock[0]), \
                mock.patch("filmscan.scanner.time.sleep"):
            self.assertFalse(self.scanner.poll_button())
            backend.gpio = 0xF9
            self.assertTrue(self.scanner.poll_button())
            backend.gpio = RELEASED
            self.assertFalse(self.scanner.poll_button())
            clock[0] = BUTTON_DEBOUNCE / 2
            backend.gpio = 0xF9
            self.assertFalse(self.scanner.poll_button())
            clock[0] = BUTTON_DEBOUNCE * 2
            backend.gpio = RELEASED
            self.assertFalse(self.scanner.poll_button())
            backend.gpio = 0xF9
            self.assertTrue(self.scanner.poll_button())

    def test_event_pipe_is_an_additional_trigger(self):
        scanner = Scanner(EventPipeBackend(packets=[b"\x82\x22\x05\x44"]))
        self.assertTrue(scanner.poll_button())

    def test_timeout_polls_until_deadline(self):
        clock = [0.0]
        with mock.patch("filmscan.scanner.time.monotonic", side_effect=lambda: clock[0]), \
                mock.patch("filmscan.scanner.time.sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertFalse(self.scanner.poll_button(timeout=0.05))
        self.assertGreaterEqual(clock[0], 0.05)

    def test_button_available_on_every_transport(self):
        self.assertTrue(Scanner(FakeBackend()).button_available)


class LibusbEventTests(unittest.TestCase):
    def setUp(self):
        try:
            from filmscan.backends.libusb_backend import LibusbBackend
        except ImportError as exc:  # pyusb not installed
            self.skipTest("pyusb not available: %s" % exc)
        self.backend = LibusbBackend()

    def test_read_event_without_device_returns_none(self):
        self.assertIsNone(self.backend.read_event())

    def test_read_event_returns_device_bytes(self):
        device = mock.MagicMock()
        device.read.return_value = bytearray(b"\x82\x22\x05\x44")
        self.backend._device = device
        self.backend._event_endpoint = object()
        self.assertEqual(self.backend.read_event(0.25), b"\x82\x22\x05\x44")
        self.assertEqual(device.read.call_args[0][:2], (0x83, 64))
        self.assertEqual(device.read.call_args[1]["timeout"], 250)

    def test_read_event_timeout_returns_none(self):
        import usb.core

        device = mock.MagicMock()
        device.read.side_effect = usb.core.USBTimeoutError(60, "Operation timed out")
        self.backend._device = device
        self.backend._event_endpoint = object()
        self.assertIsNone(self.backend.read_event(0.01))

    def test_read_event_never_passes_an_infinite_timeout(self):
        # libusb interprets timeout=0 as "wait forever"; a zero-second poll
        # must still use the shortest finite timeout.
        device = mock.MagicMock()
        device.read.return_value = bytearray(b"\x82\x22\x05\x44")
        self.backend._device = device
        self.backend._event_endpoint = object()
        self.backend.read_event(0.0)
        self.assertGreaterEqual(device.read.call_args[1]["timeout"], 1)


if __name__ == "__main__":
    unittest.main()
