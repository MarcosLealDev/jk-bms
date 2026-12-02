"""Decode/encode JK-BMS fields from/to area byte buffers (big-endian)."""
from __future__ import annotations

import struct
from typing import Any

from .registers import AREAS, Field

INT_FMT = {"UINT8": ">B", "INT8": ">b", "UINT16": ">H", "INT16": ">h",
           "UINT32": ">I", "INT32": ">i", "FLOAT": ">f"}


def words_to_bytes(words: list[int]) -> bytes:
    return struct.pack(f">{len(words)}H", *words)


def bytes_to_words(data: bytes) -> list[int]:
    if len(data) % 2:
        raise ValueError("odd byte length")
    return list(struct.unpack(f">{len(data) // 2}H", data))


def container_type(f: Field) -> str:
    return {1: "UINT8", 2: "UINT16", 4: "UINT32"}[f.size]


def raw_value(f: Field, buf: bytes) -> Any:
    """Raw register value (no scaling) of field f from its area buffer."""
    chunk = buf[f.offset:f.offset + f.size]
    if len(chunk) < f.size:
        return None
    if f.type == "ASCII":
        return chunk.split(b"\x00", 1)[0].decode("ascii", "replace").strip()
    if f.type == "BYTES":
        return list(chunk)
    if f.type == "BIT":
        v = struct.unpack(INT_FMT[container_type(f)], chunk)[0]
        return (v >> f.bit) & 1
    return struct.unpack(INT_FMT[f.type], chunk)[0]


def scaled(f: Field, raw: Any) -> Any:
    if raw is None or not isinstance(raw, (int, float)) or f.type in ("BIT",):
        return raw
    if f.type == "FLOAT":
        return round(raw, 6)
    if f.scale == 1:
        return raw
    return round(raw * f.scale, max(f.decimals, 0) + 3)


def decode(f: Field, buf: bytes) -> Any:
    return scaled(f, raw_value(f, buf))


def to_raw(f: Field, value: Any) -> int:
    """Engineering value -> raw integer, validated against limits."""
    if f.type in ("ASCII", "BYTES", "FLOAT"):
        raise ValueError(f"{f.tag}: type {f.type} is not writable")
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, str):
        # allow enum labels
        for k, label in f.enum.items():
            if label.lower() == value.lower():
                value = int(k)
                break
        else:
            value = float(value)
    value = float(value)
    if f.min is not None and value < f.min - 1e-9:
        raise ValueError(f"{f.name}: {value} below minimum {f.min}")
    if f.max is not None and value > f.max + 1e-9:
        raise ValueError(f"{f.name}: {value} above maximum {f.max}")
    if f.type == "BIT":
        if value not in (0, 1):
            raise ValueError(f"{f.name}: must be 0 or 1")
        return int(value)
    raw = int(round(value / f.scale)) if f.scale != 1 else int(round(value))
    lo, hi = {"UINT8": (0, 0xFF), "INT8": (-0x80, 0x7F), "UINT16": (0, 0xFFFF), "INT16": (-0x8000, 0x7FFF),
              "UINT32": (0, 0xFFFFFFFF), "INT32": (-0x80000000, 0x7FFFFFFF)}[f.type]
    if not lo <= raw <= hi:
        raise ValueError(f"{f.name}: raw value {raw} out of range for {f.type}")
    return raw


def register_span(f: Field) -> tuple[int, int]:
    """(word-aligned byte offset, byte length) of the registers holding f."""
    start = f.offset - (f.offset % 2)
    end = f.offset + f.size
    end += end % 2
    return start, end - start


def apply_raw(f: Field, raw: int, current: bytes) -> bytes:
    """Return the register bytes (word aligned span) after setting f to raw.

    `current` must be the current bytes of register_span(f) so that
    neighbouring bytes / bits are preserved (read-modify-write).
    """
    start, length = register_span(f)
    buf = bytearray(current)
    if len(buf) != length:
        raise ValueError("current span length mismatch")
    rel = f.offset - start
    if f.type == "BIT":
        fmt = INT_FMT[container_type(f)]
        v = struct.unpack(fmt, bytes(buf[rel:rel + f.size]))[0]
        v = (v | (1 << f.bit)) if raw else (v & ~(1 << f.bit))
        buf[rel:rel + f.size] = struct.pack(fmt, v)
    else:
        buf[rel:rel + f.size] = struct.pack(INT_FMT[f.type], raw)
    return bytes(buf)


def write_address(f: Field) -> int:
    start, _ = register_span(f)
    return AREAS[f.area].base + start
