"""Docker HEALTHCHECK: exit 0 when the API answers /api/health with 200.

The collector has no HTTP server; it is healthy while its process runs
(its state is visible on the web side as the age of the live snapshot).
"""
from __future__ import annotations

import sys
import urllib.request

from .config import load_config


def main() -> int:
    cfg = load_config()
    if cfg["mode"] == "collector":
        return 0
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg['http']['port']}/api/health", timeout=4) as r:
            return 0 if r.status == 200 else 1
    except Exception as e:  # noqa: BLE001
        print(f"unhealthy: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
