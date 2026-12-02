"""Decode a real captured dump (JK_B1A8S10P, SW 15.41) and check known values."""
import json
from pathlib import Path

import pytest

from jkbms.codec import apply_raw, decode, raw_value, register_span, to_raw, write_address
from jkbms.registers import AREAS, BY_TAG, FIELDS, read_plan

FIX = json.loads((Path(__file__).parent / "fixtures" / "dump.json").read_text())
BUF = {k: bytes.fromhex(v) for k, v in FIX["areas"].items()}


def val(tag):
    f = BY_TAG[tag]
    return decode(f, BUF[f.area])


def test_area_sizes_and_plan():
    for name in ("settings", "live", "info"):
        assert len(BUF[name]) == AREAS[name].size
        plan = read_plan(name)
        assert all(a % 2 == 0 and n <= 100 for a, n in plan)
        assert sum(n for _, n in plan) * 2 >= AREAS[name].size


def test_unique_tags_and_alignment():
    tags = [f.tag for f in FIELDS]
    assert len(tags) == len(set(tags))
    for f in FIELDS:
        assert f.address % 2 == 0, f.tag
        assert f.address == AREAS[f.area].base + f.offset - (f.offset % 2), f.tag


def test_pack_values():
    assert val("BatVol") == pytest.approx(26.082)
    assert val("BatVol2") == pytest.approx(26.08)
    assert val("CellCount") == 8
    assert val("CapBatCell") == pytest.approx(304.0)
    assert val("SOCStateOfcharge") == 61
    assert val("SOCFullChargeCap") == pytest.approx(304.0)
    assert val("CellSta") == 0xFF


def test_cells():
    cells = [val(f"CellVol{i}") for i in range(8)]
    assert all(3.2 < c < 3.3 for c in cells)
    assert val("CellVol8") == 0
    assert val("CellWireRes1") == pytest.approx(0.054, abs=0.01)


def test_temperatures_signed():
    assert 15 < val("TempMos") < 45
    assert val("TempBat4") == pytest.approx(-200.0)   # sensor not fitted


def test_settings():
    assert val("VolCellOV") == pytest.approx(3.65)
    assert val("VolCellUV") == pytest.approx(2.58)
    assert val("TMPBatCOT") == pytest.approx(70.0)
    assert val("TIMSmartSleep") == 24
    assert val("LCDAlwaysOn") == 1
    assert val("HeatEN") == 0


def test_info_strings():
    assert val("ManufacturerDeviceID") == "JK_B1A8S10P"
    assert val("SoftwareVersion") == "15.41"
    assert val("HardwareVersion") == "15H"


def test_to_raw_limits():
    f = BY_TAG["VolCellOV"]
    assert to_raw(f, 3.65) == 3650
    with pytest.raises(ValueError):
        to_raw(f, 9.0)
    assert to_raw(BY_TAG["TMPBatCUT"], -5) == -50
    assert to_raw(BY_TAG["BatChargeEN"], "ON") == 1


def test_rmw_bit_preserves_neighbours():
    f = BY_TAG["SmartSleep"]
    start, length = register_span(f)
    cur = BUF["settings"][start:start + length]
    new = apply_raw(f, 1, cur)
    before = int.from_bytes(cur, "big")
    after = int.from_bytes(new, "big")
    assert after == before | (1 << 6)
    assert write_address(f) == 0x1114


def test_rmw_low_byte():
    f = BY_TAG["RFVTime"]          # low byte of 0x1504
    hi = BY_TAG["RCVTime"]
    start, length = register_span(f)
    assert (start, length) == (f.offset - 1, 2)
    cur = BUF["info"][start:start + length]
    new = apply_raw(f, 7, cur)
    assert new[1] == 7 and new[0] == cur[0]
    assert raw_value(hi, BUF["info"]) == cur[0]


def test_uint32_word_order():
    f = BY_TAG["CapBatCell"]
    start, length = register_span(f)
    assert apply_raw(f, 304000, b"\0" * 4) == bytes.fromhex("0004A380")
