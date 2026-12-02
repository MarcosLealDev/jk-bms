"""Serial Modbus RTU access to the JK-BMS (minimalmodbus), area-oriented.

All bus traffic goes through one BmsBus instance, guarded by a lock, so reads
from the poller and writes from the web API never interleave on the wire.

The JK-BMS needs >= 20 ms of silence between frames (measured: with less,
about half of the requests are ignored), so a configurable gap is enforced.
"""
from __future__ import annotations

import logging
import threading
import time

import minimalmodbus
import serial

from .codec import bytes_to_words, words_to_bytes
from .registers import AREAS, read_plan

log = logging.getLogger(__name__)


class BusError(Exception):
    pass


class BmsBus:
    def __init__(self, port: str, baudrate: int = 115200, bytesize: int = 8, parity: str = "N",
                 stopbits: int = 1, unit: int = 1, timeout: float = 0.3, retries: int = 2,
                 frame_gap: float = 0.04):
        self.port = port
        self.params = dict(baudrate=baudrate, bytesize=bytesize, parity=parity, stopbits=stopbits, timeout=timeout)
        self.unit = unit
        self.retries = retries
        self.frame_gap = frame_gap
        self.inst: minimalmodbus.Instrument | None = None
        self.lock = threading.Lock()
        self._last = 0.0
        self.stats = {"reads": 0, "writes": 0, "errors": 0, "retries": 0,
                      "last_error": None, "last_error_ts": None, "last_ok_ts": None}

    # ------------------------------------------------------------------ port
    def _open(self) -> minimalmodbus.Instrument:
        if self.inst is not None:
            return self.inst
        try:
            inst = minimalmodbus.Instrument(self.port, self.unit, mode=minimalmodbus.MODE_RTU,
                                            close_port_after_each_call=False)
            # reopen exclusively so we never share the port with another program
            inst.serial.close()
            for k, v in self.params.items():
                setattr(inst.serial, k, v)
            inst.serial.exclusive = True
            inst.serial.open()
        except (serial.SerialException, OSError, ValueError) as e:
            raise BusError(f"Cannot open {self.port}: {e}") from None
        inst.clear_buffers_before_each_transaction = True
        self.inst = inst
        return inst

    def close(self) -> None:
        with self.lock:
            self._close()

    def _close(self) -> None:
        if self.inst is not None:
            try:
                self.inst.serial.close()
            except Exception:  # noqa: BLE001
                pass
            self.inst = None

    @property
    def is_open(self) -> bool:
        return self.inst is not None

    # ------------------------------------------------------------- transport
    def _call(self, what: str, fn):
        """Run fn(instrument) with frame gap, retries and error accounting."""
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            gap = self.frame_gap - (time.monotonic() - self._last)
            if gap > 0:
                time.sleep(gap)
            try:
                inst = self._open()
                result = fn(inst)
                self.stats["last_ok_ts"] = time.time()
                return result
            except minimalmodbus.SlaveReportedException as e:
                # the BMS answered with an exception: retrying will not help
                last = e
                break
            except (minimalmodbus.ModbusException, serial.SerialException, OSError, BusError) as e:
                last = e
                if isinstance(e, (serial.SerialException, OSError, BusError)):
                    self._close()
                if attempt < self.retries:
                    self.stats["retries"] += 1
                    time.sleep(self.frame_gap * 2)
            finally:
                self._last = time.monotonic()
        self.stats["errors"] += 1
        msg = f"{what}: {last}"
        self.stats["last_error"] = msg
        self.stats["last_error_ts"] = time.time()
        raise BusError(msg)

    def read_words(self, address: int, count: int) -> list[int]:
        with self.lock:
            words = self._call(f"read 0x{address:04X}x{count}",
                               lambda i: i.read_registers(address, count, functioncode=3))
            self.stats["reads"] += 1
            return words

    def write_words(self, address: int, words: list[int]) -> None:
        with self.lock:
            self._call(f"write 0x{address:04X}x{len(words)}",
                       lambda i: i.write_registers(address, list(words)))
            self.stats["writes"] += 1

    # ------------------------------------------------------------------ areas
    def read_area(self, area: str) -> bytes:
        """Read a whole area with as few block reads as possible."""
        out = bytearray()
        for addr, count in read_plan(area):
            out += words_to_bytes(self.read_words(addr, count))
        return bytes(out[:AREAS[area].size])

    def read_bytes(self, area: str, offset: int, length: int) -> bytes:
        if offset % 2 or length % 2:
            raise ValueError("offset/length must be even")
        return words_to_bytes(self.read_words(AREAS[area].base + offset, length // 2))

    def write_bytes(self, area: str, offset: int, data: bytes) -> None:
        if offset % 2:
            raise ValueError("offset must be even")
        self.write_words(AREAS[area].base + offset, bytes_to_words(data))
