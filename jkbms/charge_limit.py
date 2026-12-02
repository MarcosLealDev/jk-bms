"""SOC charge limit (hysteresis) that drives the BMS charge switch (BatChargeEN).

While enabled and the user's Charge switch is ON:
  * SOC >= stop_soc  -> charge switch OFF ("holding")
  * SOC <= start_soc -> charge switch ON  ("charging")
  * in between       -> keep the current phase
When the user's Charge switch is OFF, charging stays off.
When disabled, nothing is automated (the Charge switch is manual again).

Settings persist in data/charge_limit.json, so the limit survives restarts and
keeps working without a browser open.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

MIN_GAP = 5          # % between start and stop
RETRY_AFTER = 60     # s before retrying a failed switch write

CHARGING, HOLDING = "charging", "holding"


@dataclass
class LimitConfig:
    enabled: bool = False
    start_soc: int = 30      # start charging at or below this SOC
    stop_soc: int = 90       # stop charging at or above this SOC
    charge_on: bool = True   # the user's Charge switch while the limit is active
    phase: Optional[str] = None


def validate(start: int, stop: int) -> None:
    if not (0 <= start <= 100 and 0 <= stop <= 100):
        raise ValueError("Limits must be between 0 and 100 %")
    if stop - start < MIN_GAP:
        raise ValueError(f"Stop must be at least {MIN_GAP} % above start")


class ChargeLimit:
    def __init__(self, path: str):
        self.path = Path(path)
        self.cfg = self._load()
        self.last_attempt = 0.0
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------- storage
    def _load(self) -> LimitConfig:
        try:
            data = json.loads(self.path.read_text())
            return LimitConfig(**{k: v for k, v in data.items() if k in LimitConfig.__dataclass_fields__})
        except FileNotFoundError:
            return LimitConfig()
        except (ValueError, TypeError):
            return LimitConfig()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self.cfg)))
        os.replace(tmp, self.path)

    # --------------------------------------------------------------- logic
    def update(self, *, enabled: bool, start_soc: int, stop_soc: int, charge_on: bool,
               soc: Optional[float]) -> None:
        validate(start_soc, stop_soc)
        c = self.cfg
        restart = (not c.enabled and enabled) or (not c.charge_on and charge_on) \
            or start_soc != c.start_soc or stop_soc != c.stop_soc
        c.enabled, c.start_soc, c.stop_soc, c.charge_on = enabled, int(start_soc), int(stop_soc), charge_on
        if restart or c.phase is None:
            # on (re)start: charge up to the stop limit if below it
            c.phase = CHARGING if soc is not None and soc < c.stop_soc else HOLDING
        self.last_attempt = 0.0      # act on the next poll
        self.save()

    def target(self, soc: Optional[float]) -> tuple[Optional[int], Optional[str]]:
        """Desired BatChargeEN (1/0) and a reason, or (None, None) when not managing."""
        c = self.cfg
        if not c.enabled or soc is None:
            return None, None
        if not c.charge_on:
            return 0, "Charge switch is off"
        if c.phase is None:
            c.phase = CHARGING if soc < c.stop_soc else HOLDING
        new_phase = c.phase
        if soc >= c.stop_soc:
            new_phase = HOLDING
        elif soc <= c.start_soc:
            new_phase = CHARGING
        reason = None
        if new_phase != c.phase:
            reason = (f"SOC {soc:.0f}% reached stop limit {c.stop_soc}%" if new_phase == HOLDING
                      else f"SOC {soc:.0f}% fell to start limit {c.start_soc}%")
            c.phase = new_phase
            self.save()
        return (1 if c.phase == CHARGING else 0), reason

    def may_attempt(self) -> bool:
        return time.time() - self.last_attempt >= (RETRY_AFTER if self.last_error else 0)

    def status(self) -> dict:
        d = asdict(self.cfg)
        d["last_error"] = self.last_error
        return d
