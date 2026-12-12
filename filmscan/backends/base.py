"""Backend interface for the OV550/OV5620 film scanner.

A backend is responsible for the transport to the device:

* bridge register read/write (the OV550 system register bus)
* starting/stopping the image stream
* grabbing a frame as an RGB numpy array

Sensor (OV5620 SCCB) access is implemented on top of bridge register access
in this base class, because it is the same protocol on every transport:
F2 = register address, F3 = data, F5 = command, F6 = status.
"""
from __future__ import annotations

import abc
import time
from typing import Optional

import numpy as np

# OV550 SCCB master registers (OV550 datasheet Table 15)
MS_SP = 0xF0
MS_ID = 0xF1
MS_ADDRESS = 0xF2
MS_DO = 0xF3
MS_DI = 0xF4
MS_CTRL = 0xF5
MS_STATUS = 0xF6

# MS_CTRL command values (OV550 datasheet Table 15 + wire captures)
SCCB_CMD_WRITE = 0x37
SCCB_CMD_READ_ADDR = 0x33
SCCB_CMD_READ_DATA = 0xF9

# MS_STATUS bits
SCCB_STATUS_BUSY = 0x01
SCCB_STATUS_NAK = 0x02
SCCB_STATUS_SLAVE = 0x04

#: The OV550 SCCB master sporadically reports a NAK/slave error for a
#: transaction that actually succeeded (the vendor driver never checks these
#: bits), so sensor accesses are retried before giving up.
SCCB_ATTEMPTS = 3
SCCB_RETRY_DELAY = 0.002

SENSOR_WRITE_ID = 0x60
SENSOR_READ_ID = 0x61


class ScannerError(RuntimeError):
    pass


class SccbNakError(ScannerError):
    """Transient SCCB failure (NAK/slave status); the operation is retried."""


class ScannerBackend(abc.ABC):
    """Transport interface. All register numbers are OV550 bridge registers."""

    name = "abstract"

    #: Describes the transport's event source: ``"button"`` when the scanner's
    #: physical button can be polled through :meth:`read_event`, else ``None``
    #: (the Windows KS/DirectShow transport does not expose the event pipe).
    event_source: Optional[str] = None

    #: True when the transport's driver configures the OV5620 when the stream
    #: is opened (the Windows KS driver does).  Raw transports (libusb) leave
    #: this False: the application must call ``Scanner.initialize_sensor()``
    #: after ``start_stream()`` or the sensor never starts delivering video.
    sensor_configured_by_driver = False

    # -- lifecycle ---------------------------------------------------------
    @abc.abstractmethod
    def open(self) -> None:
        """Open the device / capture filter."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release everything opened by :meth:`open`."""

    # -- bridge register access -------------------------------------------
    @abc.abstractmethod
    def write_bridge_register(self, reg: int, value: int) -> None:
        """Write one byte to an OV550 register (vendor request wIndex=reg)."""

    @abc.abstractmethod
    def read_bridge_register(self, reg: int) -> int:
        """Read one byte from an OV550 register."""

    # -- streaming ---------------------------------------------------------
    @abc.abstractmethod
    def start_stream(self) -> None:
        """Start delivering frames."""

    @abc.abstractmethod
    def stop_stream(self) -> None:
        """Stop delivering frames."""

    @abc.abstractmethod
    def grab_frame(self, timeout: float = 5.0) -> np.ndarray:
        """Return one frame as HxWx3 RGB uint8."""

    # -- event pipe (button) -----------------------------------------------
    def read_event(self, timeout: float = 0.0) -> Optional[bytes]:
        """Return one event packet from the device, or None on timeout.

        The OV550 reports button/still events as 4-byte interrupt packets on
        endpoint 0x83.  Transports without an event pipe return None.
        """
        return None

    # -- sensor SCCB helpers ----------------------------------------------
    def _ensure_sccb_master(self) -> None:
        """Latch the SCCB master ID (``F1=0x60``) once per backend instance.

        The vendor Windows driver programs MS_ID during its initialization;
        raw transports (libusb) must do it themselves or the sensor never
        acknowledges.  The ID is a bridge register, so it survives sensor
        soft resets and is only written once.
        """
        if getattr(self, "_sccb_master_id_set", False):
            return
        self.write_bridge_register(MS_ID, SENSOR_WRITE_ID)
        self._sccb_master_id_set = True

    def _wait_sccb(self, timeout: float = 0.5) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.read_bridge_register(MS_STATUS)
            if not (status & SCCB_STATUS_BUSY):
                if status & (SCCB_STATUS_NAK | SCCB_STATUS_SLAVE):
                    raise SccbNakError(
                        "SCCB transfer failed (NAK), status=0x%02X" % status
                    )
                return
        raise ScannerError("SCCB transfer timed out")

    def _sccb_transaction(self, operation) -> int:
        """Run an SCCB operation, retrying transient NAK statuses.

        The status bits are occasionally stale or spurious even though the
        transfer succeeded on the wire, so the whole operation is retried a
        few times before the error is reported.
        """
        for attempt in range(1, SCCB_ATTEMPTS + 1):
            try:
                return operation()
            except SccbNakError:
                if attempt == SCCB_ATTEMPTS:
                    raise
                time.sleep(SCCB_RETRY_DELAY)

    def write_sensor_register(self, addr: int, value: int) -> None:
        """Write one OV5620 register through the OV550 SCCB master."""
        self._ensure_sccb_master()

        def operation() -> int:
            self.write_bridge_register(MS_ADDRESS, addr & 0xFF)
            self.write_bridge_register(MS_DO, value & 0xFF)
            self.write_bridge_register(MS_CTRL, SCCB_CMD_WRITE)
            return self._wait_sccb()

        self._sccb_transaction(operation)

    def read_sensor_register(self, addr: int) -> int:
        """Read one OV5620 register through the OV550 SCCB master."""
        self._ensure_sccb_master()

        def operation() -> int:
            self.write_bridge_register(MS_ADDRESS, addr & 0xFF)
            self.write_bridge_register(MS_CTRL, SCCB_CMD_READ_ADDR)
            self._wait_sccb()
            self.write_bridge_register(MS_CTRL, SCCB_CMD_READ_DATA)
            self._wait_sccb()
            return self.read_bridge_register(MS_DI)

        return self._sccb_transaction(operation)
