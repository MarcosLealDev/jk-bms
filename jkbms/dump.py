"""CLI: read all areas in block reads and print decoded values.

    python -m jkbms.dump [--port /dev/ttyUSB0] [--save fixture.json] [--area live]
"""
from __future__ import annotations

import argparse
import json
import time

from .bus import BmsBus
from .codec import decode
from .config import load_config
from .registers import fields_in


def main() -> None:
    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=cfg["serial"]["port"])
    ap.add_argument("--save", help="save raw area bytes as JSON (hex)")
    ap.add_argument("--area", action="append", help="settings/live/info (default all)")
    args = ap.parse_args()
    s = cfg["serial"]
    bus = BmsBus(args.port, s["baudrate"], s["bytesize"], s["parity"], s["stopbits"], s["unit"],
                 s["timeout"], s["retries"], s["frame_gap"])
    areas = args.area or ["settings", "live", "info"]
    raw = {}
    for area in areas:
        t0 = time.monotonic()
        buf = bus.read_area(area)
        raw[area] = buf.hex()
        print(f"== {area}  ({len(buf)} bytes in {time.monotonic() - t0:.3f}s)")
        for f in fields_in(area):
            v = decode(f, buf)
            if f.enum and v is not None and not isinstance(v, list):
                v = f"{v} ({f.enum.get(int(v), '?')})"
            print(f"  0x{f.address:04X} @{f.offset:<4} {f.tag:<24} {v!s:<22} {f.unit:<4} {f.name}")
    if args.save:
        with open(args.save, "w") as fh:
            json.dump({"captured": time.strftime("%Y-%m-%d %H:%M:%S"), "areas": raw}, fh, indent=1)
        print("saved", args.save)
    print("stats", bus.stats)
    bus.close()


if __name__ == "__main__":
    main()
