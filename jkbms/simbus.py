"""Simulated bus for development without the BMS: serves the captured dump,
jitters live values and accepts writes into memory."""
from __future__ import annotations

import json
import math
import random
import struct
import threading
import time
from pathlib import Path

from .codec import bytes_to_words, words_to_bytes
from .registers import AREAS

FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "dump.json"


class SimBus:
    port = "simulator"

    def __init__(self, fixture: Path = FIXTURE):
        data = json.loads(Path(fixture).read_text())
        self.mem = {k: bytearray(bytes.fromhex(v)) for k, v in data["areas"].items()}
        self.mem["commands"] = bytearray(AREAS["commands"].size)
        self.lock = threading.Lock()
        self.stats = {"reads": 0, "writes": 0, "errors": 0, "retries": 0,
                      "last_error": None, "last_error_ts": None, "last_ok_ts": None}
        self.t0 = time.time()

    def _area_of(self, address: int) -> str:
        for a in AREAS.values():
            if a.base <= address < a.base + a.size:
                return a.name
        raise ValueError(f"Illegal data address 0x{address:04X}")

    def _jitter(self) -> None:
        live = self.mem["live"]
        t = time.time() - self.t0
        cur = int(-20000 + 15000 * math.sin(t / 60))          # mA
        struct.pack_into(">i", live, 0x98, cur)
        volt = struct.unpack_from(">I", live, 0x90)[0]
        struct.pack_into(">I", live, 0x94, abs(volt * cur) // 1000)
        for i in range(8):
            base = 3262 + int(3 * math.sin(t / 30 + i)) + random.randint(-1, 1)
            struct.pack_into(">H", live, 2 * i, base)
        struct.pack_into(">h", live, 0x8A, 280 + random.randint(-3, 3))
        struct.pack_into(">I", live, 0xBC, int(30724965 + t))

    def read_words(self, address: int, count: int) -> list[int]:
        with self.lock:
            area = self._area_of(address)
            if not AREAS[area].readable:
                raise ValueError("Illegal data address")
            if area == "live":
                self._jitter()
            off = address - AREAS[area].base
            buf = bytes(self.mem[area][off:off + 2 * count]).ljust(2 * count, b"\0")
            self.stats["reads"] += 1
            self.stats["last_ok_ts"] = time.time()
            time.sleep(0.03)
            return bytes_to_words(buf)

    def write_words(self, address: int, words: list[int]) -> None:
        with self.lock:
            area = self._area_of(address)
            off = address - AREAS[area].base
            data = words_to_bytes(words)
            self.mem[area][off:off + len(data)] = data
            self.stats["writes"] += 1

    def read_area(self, area: str) -> bytes:
        return words_to_bytes(self.read_words(AREAS[area].base, AREAS[area].size // 2))[:AREAS[area].size]

    def read_bytes(self, area: str, offset: int, length: int) -> bytes:
        return words_to_bytes(self.read_words(AREAS[area].base + offset, length // 2))

    def write_bytes(self, area: str, offset: int, data: bytes) -> None:
        self.write_words(AREAS[area].base + offset, bytes_to_words(data))

    def close(self) -> None:
        pass
