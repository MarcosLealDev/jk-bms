"""Background poller: owns the bus, keeps decoded state, performs writes."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from .charge_limit import ChargeLimit
from .codec import apply_raw, decode, register_span, to_raw
from .history import History
from .registers import AREAS, BY_TAG, FIELDS, Field

log = logging.getLogger(__name__)

# The BMS RTC counts seconds since 2020-01-01 00:00 in *local wall-clock time*
# (verified: it matched the Pi's local time, not UTC).
RTC_EPOCH = datetime(2020, 1, 1)


def rtc_now() -> int:
    """Local wall-clock time as JK RTC seconds."""
    return int((datetime.now() - RTC_EPOCH).total_seconds())
TEMP_ABSENT = -100.0   # JK reports -200.0 °C for a sensor that is not fitted


# Device-info bytes that hold the BMS serial number and passcodes (Bluetooth
# device / setup passcodes). Hidden from /api/raw unless logged in.
# Absolute Modbus addresses, end exclusive.
SECRET_RANGES = ((0x1428, 0x1438),   # serial number (device name slot)
                 (0x1438, 0x1448),   # device passcode
                 (0x1450, 0x145C),   # serial number
                 (0x145C, 0x1460),   # passcode (after the serial number)
                 (0x1470, 0x1480))   # setup passcode


def mask_secrets(address: int, words: list) -> tuple:
    """Replace words that overlap a passcode with None; return (words, masked indexes)."""
    out, masked = list(words), []
    for k in range(len(out)):
        a = address + 2 * k                       # word k covers bytes a, a+1
        if any(lo <= a + 1 and a < hi for lo, hi in SECRET_RANGES):
            out[k] = None
            masked.append(k)
    return out, masked


class WriteError(Exception):
    """A BMS operation failed; `status` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Poller:
    def __init__(self, bus, cfg: dict, history: Optional[History] = None):
        self.bus = bus
        self.cfg = cfg
        self.history = history
        self.buffers: dict[str, bytes] = {}
        self.area_ts: dict[str, float] = {}
        self.connected = False
        self.error: Optional[str] = None
        self.snapshot: dict[str, Any] = {}
        self._subscribers: set[asyncio.Queue] = set()
        self._task: Optional[asyncio.Task] = None
        self._prev_alarms: Optional[dict[str, int]] = None
        self._force: set[str] = set()
        self.charge_limit: Optional[ChargeLimit] = None
        self.listeners: list = []          # callables(snapshot), e.g. the database live link

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="jkbms-poller")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await asyncio.to_thread(self.bus.close)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def refresh(self, *areas: str) -> None:
        """Ask the loop to re-read these areas on its next cycle."""
        self._force.update(areas)

    # ----------------------------------------------------------------- loop
    async def _run(self) -> None:
        p = self.cfg["poll"]
        intervals = {"live": p["live_interval"], "settings": p["settings_interval"], "info": p["info_interval"]}
        backoff = 0.0
        while True:
            started = time.monotonic()
            try:
                now = time.time()
                for area in ("live", "settings", "info"):
                    due = now - self.area_ts.get(area, 0) >= intervals[area]
                    if due or area in self._force or area not in self.buffers:
                        self._force.discard(area)
                        buf = await asyncio.to_thread(self.bus.read_area, area)
                        self.buffers[area] = buf
                        self.area_ts[area] = time.time()
                if not self.connected:
                    self._event("comms", None, "Communication with BMS established")
                self.connected, self.error, backoff = True, None, 0.0
                self._publish()
                await self.apply_charge_limit()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if self.connected or self.error is None:
                    self._event("comms", None, f"Communication lost: {e}")
                self.connected, self.error = False, str(e)
                log.warning("poll failed: %s", e)
                backoff = min(max(backoff * 2, 1.0), p["backoff_max"])
                self._publish()
                await asyncio.sleep(backoff)
                continue
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.05, intervals["live"] - elapsed))

    # ------------------------------------------------------------- snapshot
    def values(self) -> dict[str, Any]:
        out = {}
        for f in FIELDS:
            buf = self.buffers.get(f.area)
            if buf is not None:
                out[f.tag] = decode(f, buf)
        return out

    def _derived(self, v: dict[str, Any]) -> dict[str, Any]:
        d: dict[str, Any] = {}
        mask = v.get("CellSta") or 0
        count = v.get("CellCount") or 0
        cells = []
        for i in range(32):
            present = bool(mask >> i & 1) if mask else i < count
            if present:
                cells.append({"n": i + 1, "v": v.get(f"CellVol{i}"), "r": v.get(f"CellWireRes{i}"),
                              "wire_alarm": bool((v.get("CellWireResSta") or 0) >> i & 1)})
        d["cells"] = cells
        valid = [c for c in cells if c["v"]]
        if valid:
            lo = min(valid, key=lambda c: c["v"])
            hi = max(valid, key=lambda c: c["v"])
            d.update(cell_min=lo["v"], cell_min_n=lo["n"], cell_max=hi["v"], cell_max_n=hi["n"],
                     cell_sum=round(sum(c["v"] for c in valid), 3))
        temps = {}
        for tag, label in (("TempMos", "MOS"), ("TempBat1", "T1"), ("TempBat2", "T2"), ("TempBat3", "T3"),
                           ("TempBat4", "T4"), ("TempBat5", "T5")):
            t = v.get(tag)
            temps[label] = None if t is None or t <= TEMP_ABSENT else t
        d["temps"] = temps
        d["alarms"] = [f.tag for f in FIELDS if f.container == "Alarms" and v.get(f.tag)]
        rtc = v.get("RTCTicks")
        if rtc:
            d["bms_time"] = (RTC_EPOCH + timedelta(seconds=rtc)).isoformat()   # naive local time
            d["bms_clock_offset"] = rtc - rtc_now()
        cur = v.get("BatCurrent")
        d["state"] = "idle" if not cur or abs(cur) < 0.05 else ("charging" if cur > 0 else "discharging")
        return d

    def build_snapshot(self) -> dict[str, Any]:
        v = self.values()
        return {
            "ts": time.time(),
            "comms": {"ok": self.connected, "error": self.error, "port": getattr(self.bus, "port", "?"),
                      "area_ts": self.area_ts, "stats": dict(self.bus.stats)},
            "values": v,
            "derived": self._derived(v) if "live" in self.buffers else {},
            "charge_limit": self.charge_limit.status() if self.charge_limit else None,
            "history": self.history.status() if hasattr(self.history, "status") else None,
        }

    def _publish(self, record: bool = True) -> None:
        self.snapshot = self.build_snapshot()
        if record and self.connected and self.history:
            self.history.add(self.snapshot)
            self._check_alarms(self.snapshot["values"])
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(self.snapshot)
        for fn in self.listeners:
            try:
                fn(self.snapshot)
            except Exception as e:  # noqa: BLE001 - a listener must never stop polling
                log.warning("snapshot listener failed: %s", e)

    def _check_alarms(self, v: dict[str, Any]) -> None:
        cur = {f.tag: int(v.get(f.tag) or 0) for f in FIELDS if f.container == "Alarms"}
        if self._prev_alarms is not None:
            for tag, on in cur.items():
                if on != self._prev_alarms.get(tag):
                    self._event("alarm_on" if on else "alarm_off", tag, BY_TAG[tag].name)
        self._prev_alarms = cur

    def _event(self, kind: str, tag: Optional[str], message: str) -> None:
        log.debug("event %s %s %s", kind, tag or "", message)   # stored in the events table
        if self.history:
            self.history.event(kind, tag, message)

    # ---------------------------------------------------------- charge limit
    def charge_limit_status(self) -> Optional[dict]:
        return self.charge_limit.status() if self.charge_limit else None

    async def set_charge_limit(self, enabled: bool, start_soc: int, stop_soc: int,
                               charge_on: bool = True) -> dict:
        """Save new charge-limit settings and act on them right away."""
        cl = self.charge_limit
        if cl is None:
            raise WriteError("Charge limit is not available")
        was_enabled = cl.cfg.enabled
        try:
            cl.update(enabled=enabled, start_soc=start_soc, stop_soc=stop_soc,
                      charge_on=charge_on, soc=self.values().get("SOCStateOfcharge"))
        except ValueError as e:
            raise WriteError(str(e)) from None
        state = "enabled" if enabled else "disabled"
        self._event("charge_limit", None, f"Charge limit {state}: start {start_soc}% / stop {stop_soc}%, "
                                          f"charge {'ON' if charge_on else 'OFF'}")
        try:
            if enabled:
                await self.apply_charge_limit()
            elif was_enabled:
                # back to manual: leave the charge switch where the user wanted it
                await self.write("BatChargeEN", 1 if charge_on else 0)
        except WriteError as e:
            raise WriteError(f"Saved, but switching charge failed: {e}") from None
        self._publish(record=False)
        return cl.status()

    async def read_raw(self, address: int, count: int, unmask: bool = False) -> dict:
        """Read registers directly; passcode words are masked unless `unmask` (logged in)."""
        try:
            words = await asyncio.to_thread(self.bus.read_words, address, count)
        except Exception as e:  # noqa: BLE001
            raise WriteError(str(e), status=502) from None
        masked: list = []
        if not unmask:
            words, masked = mask_secrets(address, words)
        return {"address": address, "words": words, "masked": masked}

    async def apply_charge_limit(self) -> None:
        """Drive BatChargeEN from SOC according to the charge limit (if enabled)."""
        cl = self.charge_limit
        if cl is None or not self.connected or "settings" not in self.buffers:
            return
        v = self.values()
        soc, current = v.get("SOCStateOfcharge"), v.get("BatChargeEN")
        want, reason = cl.target(soc)
        if reason:
            self._event("charge_limit", "BatChargeEN", reason)
        if want is None or current is None:
            return
        if int(current) == want:
            cl.last_error = None
            return
        if not cl.may_attempt():
            return
        cl.last_attempt = time.time()
        c = cl.cfg
        try:
            await self.write("BatChargeEN", want)
            cl.last_error = None
            self._event("charge_limit", "BatChargeEN",
                        f"Charge switch {'ON' if want else 'OFF'} by charge limit "
                        f"(start {c.start_soc}% / stop {c.stop_soc}%, SOC {soc}%)")
        except WriteError as e:
            if cl.last_error != str(e):
                self._event("write_error", "BatChargeEN", f"Charge limit could not switch charging: {e}")
            cl.last_error = str(e)

    # ---------------------------------------------------------------- writes
    async def write(self, tag: str, value: Any, confirm: Optional[str] = None) -> dict[str, Any]:
        f = BY_TAG.get(tag)
        if f is None:
            raise WriteError(f"Unknown register {tag}")
        if not f.writable or f.hidden:
            raise WriteError(f"{f.name} is read-only")
        if f.danger and confirm != tag:
            raise WriteError(f"{f.name} is a protected action: confirmation required")
        if f.area == "commands" and f.tag == "Timecalibration" and value in (None, "", "now"):
            value = rtc_now()
        if value is None:
            value = 1 if f.area == "commands" else None
        try:
            raw = to_raw(f, value)
        except ValueError as e:
            raise WriteError(str(e)) from None
        old = self.values().get(tag)
        try:
            result = await asyncio.to_thread(self._write_sync, f, raw)
        except WriteError as e:
            self._event("write_error", tag, f"{f.name}: {old} -> {value} failed: {e}")
            raise
        except Exception as e:  # noqa: BLE001
            self._event("write_error", tag, f"{f.name}: {old} -> {value} failed: {e}")
            raise WriteError(str(e)) from None
        self._event("write", tag, f"{f.name}: {old} -> {result['value']}")
        self._publish(record=False)      # show the read-back value right away
        self.refresh("settings", "info", "live")
        return {"tag": tag, "old": old, **result}

    def _write_sync(self, f: Field, raw: int) -> dict[str, Any]:
        start, length = register_span(f)
        area = AREAS[f.area]
        if not area.readable:
            # command registers: write the raw value, nothing to read back
            new = apply_raw(f, raw, b"\0" * length)
            self.bus.write_bytes(f.area, start, new)
            return {"value": decode(f, _place(new, start, area.size)), "verified": False}
        current = self.bus.read_bytes(f.area, start, length)   # fresh read for read-modify-write
        new = apply_raw(f, raw, current)
        self.bus.write_bytes(f.area, start, new)
        back = self.bus.read_bytes(f.area, start, length)
        buf = bytearray(self.buffers.get(f.area, b"\0" * area.size))
        buf[start:start + length] = back
        self.buffers[f.area] = bytes(buf)
        got = decode(f, self.buffers[f.area])
        want = decode(f, _place(new, start, area.size))
        if back != new:
            raise WriteError(f"BMS did not accept the value (read back {got}, expected {want})")
        return {"value": got, "verified": True}


def _place(chunk: bytes, start: int, size: int) -> bytes:
    buf = bytearray(size)
    buf[start:start + len(chunk)] = chunk
    return bytes(buf)
