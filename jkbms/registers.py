"""JK-BMS register map, built from JK-BMS_v0.2.csv.

Addressing model (verified on a JK_B1A8S10P, SW 15.41):

* The CSV "Register (hex)" column is the Modbus address to request
  (= area base + byte offset "Index").
* A block read starting at address R returns the area's bytes contiguously:
  word k of the answer holds byte offset (R - base) + 2k. Values are big-endian
  (32-bit values high word first).
* Start addresses must be even, and a read is limited to ~110 words.

So each area is read into a byte buffer and every field is decoded from its
byte offset.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

CSV_PATH = Path(__file__).resolve().parent.parent / "JK-BMS_v0.2.csv"


@dataclass(frozen=True)
class Area:
    name: str
    base: int
    size: int          # bytes
    readable: bool = True


AREAS = {
    "settings": Area("settings", 0x1000, 0x11A),
    "live": Area("live", 0x1200, 0x110),
    "info": Area("info", 0x1400, 0x108),
    "commands": Area("commands", 0x1600, 0x16, readable=False),
}

MAX_READ_WORDS = 100


# unit in CSV -> (scale to engineering unit, display unit, decimals)
UNITS = {
    "mV": (0.001, "V", 3),
    "mA": (0.001, "A", 3),
    "mW": (0.001, "W", 1),
    "mAH": (0.001, "Ah", 1),
    "0.1ºC": (0.1, "°C", 1),
    "0.01V": (0.01, "V", 2),
    "0.1S": (0.1, "s", 1),
    "0.1H": (0.1, "h", 1),
    "S": (1, "s", 0),
    "H": (1, "h", 0),
    "µs": (1, "µs", 0),
    "us": (1, "µs", 0),
    "µΩ": (1, "µΩ", 0),
    "uΩ": (1, "µΩ", 0),
    "mΩ": (0.001, "Ω", 3),
    "%": (1, "%", 0),
}


@dataclass
class Field:
    tag: str
    name: str
    area: str
    address: int            # Modbus address of the register holding this field
    offset: int             # byte offset inside the area
    type: str               # UINT8 UINT16 INT16 UINT32 INT32 FLOAT ASCII BITS BIT
    size: int               # bytes
    access: str             # R, RW, W
    bit: Optional[int] = None
    container: Optional[str] = None   # for BIT: tag of the flags field
    scale: float = 1
    unit: str = ""
    decimals: int = 0
    enum: dict = field(default_factory=dict)
    group: str = "other"
    note: str = ""
    min: Optional[float] = None
    max: Optional[float] = None
    danger: bool = False
    hidden: bool = False

    @property
    def writable(self) -> bool:
        return "W" in self.access

    def to_dict(self) -> dict:
        d = asdict(self)
        d["writable"] = self.writable
        d["enum"] = {str(k): v for k, v in self.enum.items()}
        return d


# ----------------------------------------------------------------------------
# Hand overrides: nicer names, groups, enums, limits (engineering units) and
# danger flags. Keys are the sanitized tags produced from the CSV.
# ----------------------------------------------------------------------------
OVERRIDES: dict[str, dict] = {
    "VolSmartSleep": dict(name="Smart sleep voltage", group="voltage", min=1.0, max=5.0),
    "VolCellUV": dict(name="Cell undervoltage protection", group="voltage", min=1.0, max=5.0),
    "VolCellUVPR": dict(name="Cell undervoltage recovery", group="voltage", min=1.0, max=5.0),
    "VolCellOV": dict(name="Cell overvoltage protection", group="voltage", min=1.0, max=5.0),
    "VolCellOVPR": dict(name="Cell overvoltage recovery", group="voltage", min=1.0, max=5.0),
    "VolBalanTrig": dict(name="Balance trigger delta", group="balance", min=0.001, max=1.0),
    "VolSOC100": dict(name="SOC 100% voltage", group="voltage", min=1.0, max=5.0),
    "VolSOC0": dict(name="SOC 0% voltage", group="voltage", min=1.0, max=5.0),
    "VolCellRCV": dict(name="Recommended charge voltage (RCV)", group="voltage", min=1.0, max=5.0),
    "VolCellRFV": dict(name="Float charge voltage (RFV)", group="voltage", min=1.0, max=5.0),
    "VolSysPwrOff": dict(name="Auto shutdown voltage", group="voltage", min=1.0, max=5.0),
    "VolStartBalan": dict(name="Balance start voltage", group="balance", min=1.0, max=5.0),
    "CurBatCOC": dict(name="Max continuous charge current", group="current", min=0, max=1000, decimals=1),
    "TIMBatCOCPDly": dict(name="Charge overcurrent delay", group="current", min=0, max=3600),
    "TIMBatCOCPRDly": dict(name="Charge overcurrent recovery time", group="current", min=0, max=3600),
    "CurBatDcOC": dict(name="Max continuous discharge current", group="current", min=0, max=1000, decimals=1),
    "TIMBatDcOCPDly": dict(name="Discharge overcurrent delay", group="current", min=0, max=3600),
    "TIMBatDcOCPRDly": dict(name="Discharge overcurrent recovery time", group="current", min=0, max=3600),
    "TIMBatSCPRDly": dict(name="Short circuit recovery time", group="current", min=0, max=3600),
    "SCPDelay": dict(name="Short circuit protection delay", group="current", min=0, max=100000),
    "CurBalanMax": dict(name="Max balance current", group="balance", min=0, max=10, decimals=1),
    "TMPBatCOT": dict(name="Charge overtemp protection", group="temperature", min=-40, max=120),
    "TMPBatCOTPR": dict(name="Charge overtemp recovery", group="temperature", min=-40, max=120),
    "TMPBatDcOT": dict(name="Discharge overtemp protection", group="temperature", min=-40, max=120),
    "TMPBatDcOTPR": dict(name="Discharge overtemp recovery", group="temperature", min=-40, max=120),
    "TMPBatCUT": dict(name="Charge low-temp protection", group="temperature", min=-40, max=120),
    "TMPBatCUTPR": dict(name="Charge low-temp recovery", group="temperature", min=-40, max=120),
    "TMPMosOT": dict(name="MOS overtemp protection", group="temperature", min=-40, max=120),
    "TMPMosOTPR": dict(name="MOS overtemp recovery", group="temperature", min=-40, max=120),
    "CellCount": dict(name="Cell count", group="battery", min=1, max=32, danger=True, note=""),
    "BatChargeEN": dict(name="Charge switch", group="switches"),
    "BatDisChargeEN": dict(name="Discharge switch", group="switches"),
    "BalanEN": dict(name="Balance switch", group="switches"),
    "CapBatCell": dict(name="Battery design capacity", group="battery", min=1, max=10000, decimals=0),
    "DevAddr": dict(name="Device address", group="system", unit="", min=0, max=15, danger=True),
    "TIMProdischarge": dict(name="Discharge precharge time", group="current", min=0, max=600),
    "SysFlags": dict(name="System flags", group="system", hidden=True),
    "HeatEN": dict(name="Heating", group="switches"),
    "DisableTempSensor": dict(name="Temperature sensor shielding", group="switches"),
    "GPSHeartbeat": dict(name="GPS heartbeat detection", group="switches"),
    "PortSwitch": dict(name="Multiplex port function", group="switches", enum={1: "RS485", 0: "CAN"}),
    "LCDAlwaysOn": dict(name="Display always on", group="switches"),
    "SpecialCharger": dict(name="Dedicated charger identification", group="switches"),
    "SmartSleep": dict(name="Smart sleep", group="switches"),
    "DisablePCLModule": dict(name="Disable parallel current limiting", group="switches"),
    "TimedStoredData": dict(name="Timed data storage", group="switches"),
    "ChargingFloatMode": dict(name="Charging float mode", group="switches"),
    "TIMSmartSleep": dict(name="Smart sleep time", group="system", min=0, max=255),
    "DataFieldEnable0": dict(group="system", hidden=True),
    # ---- live
    "CellSta": dict(name="Cells present bitmask", group="cells"),
    "CellVolAve": dict(name="Average cell voltage", group="cells"),
    "CellVdifMax": dict(name="Cell voltage difference", group="cells"),
    "MaxVolCellNbr": dict(name="Max voltage cell", group="cells"),
    "MinVolCellNbr": dict(name="Min voltage cell", group="cells"),
    "CellWireRes0": dict(name="Cell wire resistance 0", group="wire"),
    "TempMos": dict(name="MOS temperature", group="temperature"),
    "CellWireResSta": dict(name="Balance wire alarm bitmask", group="wire"),
    "BatVol": dict(name="Battery voltage", group="pack"),
    "BatWatt": dict(name="Battery power", group="pack"),
    "BatCurrent": dict(name="Battery current", group="pack"),
    "TempBat1": dict(name="Battery temperature 1", group="temperature"),
    "TempBat2": dict(name="Battery temperature 2", group="temperature"),
    "TempBat3": dict(name="Battery temperature 3", group="temperature"),
    "TempBat4": dict(name="Battery temperature 4", group="temperature"),
    "TempBat5": dict(name="Battery temperature 5", group="temperature"),
    "Alarms": dict(name="Alarm bits", group="alarms", hidden=True),
    "BalanCurrent": dict(name="Balance current", group="balance"),
    "BalanSta": dict(name="Balance status", group="balance", unit="", scale=1, decimals=0,
                     enum={0: "Off", 1: "Charging", 2: "Discharging"}),
    "SOCStateOfcharge": dict(name="State of charge", group="pack", unit="%"),
    "SOCCapRemain": dict(name="Remaining capacity", group="pack"),
    "SOCFullChargeCap": dict(name="Full charge capacity", group="pack"),
    "SOCCycleCount": dict(name="Cycle count", group="pack"),
    "SOCCycleCap": dict(name="Cycle capacity", group="pack"),
    "SOCSOH": dict(name="State of health", group="pack"),
    "Precharge": dict(name="Precharge", group="status"),
    "UserAlarm": dict(name="User alarm", group="alarms"),
    "RunTime": dict(name="Run time", group="status"),
    "Charge": dict(name="Charge MOS", group="status"),
    "Discharge": dict(name="Discharge MOS", group="status"),
    "UserAlarm2": dict(name="User alarm 2", group="alarms"),
    "SensorFlags": dict(name="Temperature sensors", group="temperature", hidden=True),
    "MOSTempSensorAbsent": dict(name="MOS temperature sensor", enum={1: "Normal", 0: "Missing"}),
    "Heating": dict(name="Heating", group="status"),
    "Reserved": dict(hidden=True),
    "TimeEmergency": dict(name="Emergency time", group="status"),
    "BatDisCurCorrect": dict(name="Discharge current correction factor", group="calibration"),
    "VolChargCur": dict(name="Charge current sensor voltage", group="calibration"),
    "VolDischargCur": dict(name="Discharge current sensor voltage", group="calibration"),
    "BatVolCorrect": dict(name="Battery voltage correction factor", group="calibration", decimals=4),
    "BatVol2": dict(name="Battery voltage (0.01 V)", group="pack", hidden=True),
    "HeatCurrent": dict(name="Heating current", group="status"),
    "ChargerPlugged": dict(name="Charger plugged", group="status"),
    "SysRunTicks": dict(name="System ticks", group="status"),
    "RTCTicks": dict(name="RTC (s since 2020-01-01)", group="status"),
    "TimeEnterSleep": dict(name="Time to enter sleep", group="status"),
    "PCLModuleSta": dict(name="Parallel current limiter", group="status"),
    # ---- info / io
    "ManufacturerDeviceID": dict(name="Model", group="info"),
    "HardwareVersion": dict(name="Hardware version", group="info"),
    "SoftwareVersion": dict(name="Software version", group="info"),
    "ODDRunTime": dict(name="Total runtime", group="info"),
    "PWROnTimes": dict(name="Power-on count", group="info"),
    "UART1MPRTOLNbr": dict(name="UART1 protocol", group="io", min=0, max=255),
    "CANMPRTOLNbr": dict(name="CAN protocol", group="io", min=0, max=255),
    "UART1MPRTOLEnable": dict(name="UART1 protocol control", group="io", hidden=True),
    "UART2MPRTOLNbr": dict(name="UART2 protocol", group="io", min=0, max=255),
    "UART2MPRTOLEnable0": dict(name="UART2 protocol control", group="io", hidden=True),
    "LCDBuzzerTrigger": dict(name="LCD buzzer trigger source", group="io", min=0, max=255),
    "DRY1Trigger": dict(name="Dry contact 1 trigger source", group="io", min=0, max=255, access="RW"),
    "DRY2Trigger": dict(name="Dry contact 2 trigger source", group="io", min=0, max=255),
    "UARTMPTLVer": dict(name="UART protocol library version", group="info"),
    "LCDBuzzerTriggerVal": dict(name="LCD buzzer trigger value", group="io"),
    "LCDBuzzerReleaseVal": dict(name="LCD buzzer release value", group="io"),
    "DRY1TriggerVal": dict(name="Dry contact 1 trigger value", group="io"),
    "DRY1ReleaseVal": dict(name="Dry contact 1 release value", group="io"),
    "DRY2TriggerVal": dict(name="Dry contact 2 trigger value", group="io"),
    "DRY2ReleaseVal": dict(name="Dry contact 2 release value", group="io"),
    "DataStoredPeriod": dict(name="Data storage period", group="io"),
    "RCVTime": dict(name="RCV (absorption) time", group="battery", min=0, max=25.5, access="RW"),
    "RFVTime": dict(name="RFV (float) time", group="battery", min=0, max=25.5, access="RW"),
    "CANMPTLVer": dict(name="CAN protocol library version", group="info"),
    # ---- commands (write only)
    "VoltageCalibration": dict(name="Voltage calibration", group="commands", danger=True, type="UINT32"),
    "Shutdown": dict(name="Protection shutdown", group="commands", danger=True),
    "CurrentCalibration": dict(name="Current calibration", group="commands", danger=True, type="UINT32"),
    "LIION": dict(name="One-key NMC (Li-ion) defaults", group="commands", danger=True),
    "LIFEPO4": dict(name="One-key LiFePO4 defaults", group="commands", danger=True),
    "LTO": dict(name="One-key LTO defaults", group="commands", danger=True),
    "Emergency": dict(name="Emergency start", group="commands", danger=True),
    "Timecalibration": dict(name="Time calibration (s since 2020-01-01)", group="commands"),
}

TAG_RENAMES = {
    "0CellWireRes0": "CellWireRes0",
    "VolSOC100%": "VolSOC100",
    "VolSOC0%": "VolSOC0",
    "LI-ION": "LIION",
    "Modify PWD. In time": "AlarmModifyPWD",
    "Battery Over Temp Alarm": "AlarmBatOTP",
    "Temperature sensor anomaly": "AlarmTempSensor",
    "PLCModule anomaly": "AlarmPCLModule",
    "GPSDisconneted": "AlarmGPSDisconnected",
    "Discharge On Failed": "AlarmDischargeOnFailed",
    "MOS TempSensorAbsent": "MOSTempSensorAbsent",
    "UART2MPRTOLEnable[0]": "UART2MPRTOLEnable0",
}

# Containers for bit rows (CSV rows carrying a BIT number)
BIT_CONTAINERS = {
    0x1114: ("SysFlags", "System flags", "UINT16"),
    0x12A0: ("Alarms", "Alarm bits", "UINT32"),
    0x12D0: ("SensorFlags", "Temperature sensor flags", "UINT8"),
}

TYPE_SIZES = {"UINT8": 1, "INT8": 1, "UINT16": 2, "INT16": 2, "UINT32": 4, "INT32": 4, "FLOAT": 4}


def _sanitize(tag: str, desc: str) -> str:
    tag = (tag or "").strip()
    if tag in TAG_RENAMES:
        return TAG_RENAMES[tag]
    if not tag:
        tag = desc
    # "Disable temp sensor" -> DisableTempSensor ; "TempBat 1" -> TempBat1
    parts = re.split(r"[^0-9A-Za-z]+", tag)
    if len(parts) > 1:
        tag = "".join(p[:1].upper() + p[1:] for p in parts if p)
    return tag.replace("µ", "u")


def _parse_enum(note: str) -> dict:
    out = {}
    for m in re.finditer(r"(\d+)\s*:\s*([A-Za-z][A-Za-z ]*?)\s*(?=;|\d+\s*:|$)", note or ""):
        out[int(m.group(1))] = m.group(2).strip()
    return out


def _area_for(addr: int) -> str:
    for a in AREAS.values():
        if a.base <= addr < a.base + 0x200:
            return a.name
    raise ValueError(f"No area for 0x{addr:04X}")


def _group_default(area: str, tag: str) -> str:
    if area == "commands":
        return "commands"
    if tag.startswith("CellVol"):
        return "cells"
    if tag.startswith("CellWireRes") or tag.startswith("CellConWireRes"):
        return "wire"
    if tag.startswith("Alarm"):
        return "alarms"
    if tag.startswith("Time"):
        return "protection_timers"
    if tag.startswith("BATTempSensor"):
        return "temperature"
    return {"settings": "system", "live": "status", "info": "info"}[area]


def load_fields(csv_path: Path = CSV_PATH) -> list[Field]:
    fields: list[Field] = []
    seen: dict[str, int] = {}
    base = None
    last: Optional[dict] = None   # last register row: {addr, type, size, used_hi}

    def add(f: Field):
        t = f.tag
        if t in seen:
            seen[t] += 1
            f.tag = f"{t}{seen[t]}"
        else:
            seen[t] = 1
        fields.append(f)

    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.reader(fh))
    for row in rows[1:]:
        row = (row + [""] * 12)[:12]
        afield, index, _rhex, _rdec, bit, typ, length, access, desc, tag, unit, note = [c.strip() for c in row]
        if not any([afield, index, bit, typ, desc, tag]):
            continue
        if afield:
            base = int(afield, 16)
        stag = _sanitize(tag, desc)

        if index:  # a new register
            addr = base + int(index, 16)
            size = int(length) if length else TYPE_SIZES.get(typ, 2)
            last = {"addr": addr, "type": typ, "size": size}
            if bit != "":
                # first bit of a flags register: create the container, then the bit
                ctag, cname, ctype = BIT_CONTAINERS[addr]
                csize = TYPE_SIZES[ctype]
                add(Field(ctag, cname, _area_for(addr), addr, addr - AREAS[_area_for(addr)].base,
                          ctype, csize, access or "R", group="system"))
                last["container"] = ctag
                last["ctype"] = ctype
                _add_bit(add, stag, desc, addr, int(bit), access or "R", note, ctag, ctype)
                last["used_hi"] = True
                continue
            if typ == "UINT8" and size == 2:
                size = 1  # high byte; the next continuation row is the low byte
                last["used_hi"] = True
            ftype = "ASCII" if typ == "ASCII" else typ
            if typ == "UINT8" and int(length or 1) > 2:  # byte arrays (protocol control)
                ftype, size = "BYTES", int(length)
            if typ == "UINT16" and size == 4:
                ftype = "UINT32"
            area = _area_for(addr)
            add(_make(stag, desc, area, addr, addr - AREAS[area].base, ftype, size, access or "R", unit, note))
            continue

        # continuation row
        if last is None:
            continue
        if bit != "":
            ctag = last.get("container")
            if ctag:
                _add_bit(add, stag, desc, last["addr"], int(bit), access or "R", note, ctag, last["ctype"])
            continue
        # low byte of a packed pair
        if stag in ("RVD", "Reverse"):
            continue
        if not tag and desc.startswith("Data Field Enable"):
            stag = "DataFieldEnable0"
        addr = last["addr"]
        area = _area_for(addr)
        acc = access or ("R" if area != "settings" else "RW")
        add(_make(stag, desc, area, addr, addr - AREAS[area].base + 1, "UINT8", 1, acc, unit, note))

    for f in fields:
        _apply_override(f)
    return fields


def _make(tag, desc, area, addr, offset, ftype, size, access, unit, note) -> Field:
    scale, dunit, dec = UNITS.get(unit, (1, unit, 0))
    f = Field(tag=tag, name=desc, area=area, address=addr, offset=offset, type=ftype, size=size,
              access=access, scale=scale, unit=dunit, decimals=dec, note=note,
              group=_group_default(area, tag))
    enum = _parse_enum(note)
    if enum and not unit:
        f.enum = enum
    return f


def _add_bit(add, tag, desc, addr, bit, access, note, ctag, ctype):
    area = _area_for(addr)
    enum = _parse_enum(note) or {1: "Fault", 0: "Normal"}
    if tag.startswith("Alarm") is False and ctag == "Alarms":
        tag = "Alarm" + tag
    f = Field(tag=tag, name=desc, area=area, address=addr, offset=addr - AREAS[area].base, type="BIT",
              size=TYPE_SIZES[ctype], access=access, bit=bit, container=ctag, enum=enum, note=note,
              group={"Alarms": "alarms", "SensorFlags": "temperature", "SysFlags": "switches"}[ctag])
    add(f)


def _apply_override(f: Field) -> None:
    o = OVERRIDES.get(f.tag)
    if not o:
        return
    for k, v in o.items():
        if k == "type":
            f.type = v
        else:
            setattr(f, k, v)


FIELDS: list[Field] = load_fields()
BY_TAG: dict[str, Field] = {f.tag: f for f in FIELDS}


def fields_in(area: str) -> list[Field]:
    return [f for f in FIELDS if f.area == area]


def read_plan(area: str, max_words: int = MAX_READ_WORDS) -> list[tuple[int, int]]:
    """Block reads (address, word count) that cover an area's bytes."""
    a = AREAS[area]
    blocks = []
    off = 0
    while off < a.size:
        words = min(max_words, (a.size - off + 1) // 2)
        blocks.append((a.base + off, words))
        off += 2 * words
    return blocks
