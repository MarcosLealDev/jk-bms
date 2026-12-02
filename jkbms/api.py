"""HTTP API + WebSocket + static web UI."""
from __future__ import annotations

import asyncio
import csv
import io
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .auth import COOKIE
from .history import METRICS
from .poller import WriteError
from .registers import AREAS, FIELDS, MAX_READ_WORDS


class WriteBody(BaseModel):
    value: Any = None
    confirm: Optional[str] = None


class LoginBody(BaseModel):
    password: str


class ChargeLimitBody(BaseModel):
    enabled: bool
    start_soc: int
    stop_soc: int
    charge_on: bool = True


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


def build_router(app: FastAPI) -> APIRouter:
    r = APIRouter(prefix="/api")

    def poller():
        return app.state.poller

    def history():
        return app.state.history

    def auth():
        return app.state.auth

    def require_auth(request: Request) -> None:
        """Every write (settings, switches, commands) goes through this check."""
        if not auth().configured:
            raise HTTPException(503, "No password set on the Raspberry Pi. Run: ~/jk-bms/set-password.sh")
        if auth().token_expiry(request.cookies.get(COOKIE)) is None:
            raise HTTPException(401, "Log in to change settings")

    # ----------------------------------------------------------------- auth
    @r.get("/auth")
    async def auth_status(request: Request):
        exp = auth().token_expiry(request.cookies.get(COOKIE))
        return {"configured": auth().configured, "logged_in": exp is not None, "expires": exp}

    @r.post("/login")
    async def login(body: LoginBody, request: Request, response: Response):
        client = request.client.host if request.client else "?"
        wait = auth().retry_after(client)
        if wait:
            raise HTTPException(429, f"Too many failed attempts. Try again in {wait} s.")
        if not auth().configured:
            raise HTTPException(503, "No password set on the Raspberry Pi. Run: ~/jk-bms/set-password.sh")
        ok = await asyncio.to_thread(auth().login, client, body.password)
        if not ok:
            app.state.history.event("auth", None, f"Failed login from {client}")
            raise HTTPException(401, "Wrong password")
        token = auth().make_token()
        response.set_cookie(COOKIE, token, max_age=auth().ttl, httponly=True, samesite="strict", path="/",
                            secure=request.url.scheme == "https")
        app.state.history.event("auth", None, f"Login from {client}")
        return {"logged_in": True, "expires": auth().token_expiry(token)}

    @r.post("/logout")
    async def logout(response: Response):
        response.delete_cookie(COOKIE, path="/")
        return {"logged_in": False}

    @r.get("/snapshot")
    async def snapshot():
        return poller().snapshot or poller().build_snapshot()

    @r.get("/registers")
    async def registers():
        return {"areas": {k: {"base": a.base, "size": a.size, "readable": a.readable} for k, a in AREAS.items()},
                "fields": [f.to_dict() for f in FIELDS], "history_metrics": METRICS}

    async def _write(tag: str, body: WriteBody):
        try:
            return await poller().write(tag, body.value, body.confirm)
        except WriteError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None

    @r.put("/settings/{tag}", dependencies=[Depends(require_auth)])
    async def write_setting(tag: str, body: WriteBody):
        return await _write(tag, body)

    @r.post("/command/{tag}", dependencies=[Depends(require_auth)])
    async def command(tag: str, body: WriteBody):
        return await _write(tag, body)

    # --------------------------------------------------------- charge limit
    @r.get("/charge-limit")
    async def get_charge_limit():
        return poller().charge_limit.status()

    @r.put("/charge-limit", dependencies=[Depends(require_auth)])
    async def put_charge_limit(body: ChargeLimitBody):
        p = poller()
        cl = p.charge_limit
        was_enabled = cl.cfg.enabled
        try:
            cl.update(enabled=body.enabled, start_soc=body.start_soc, stop_soc=body.stop_soc,
                      charge_on=body.charge_on, soc=p.values().get("SOCStateOfcharge"))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        state = "enabled" if body.enabled else "disabled"
        p._event("charge_limit", None, f"Charge limit {state}: start {body.start_soc}% / stop {body.stop_soc}%, "
                                       f"charge {'ON' if body.charge_on else 'OFF'}")
        try:
            if body.enabled:
                await p.apply_charge_limit()
            elif was_enabled:
                # back to manual: leave the charge switch where the user wanted it
                await p.write("BatChargeEN", 1 if body.charge_on else 0)
        except WriteError as e:
            raise HTTPException(400, f"Saved, but switching charge failed: {e}") from None
        return cl.status()

    @r.post("/refresh")
    async def refresh():
        poller().refresh("live", "settings", "info")
        return {"ok": True}

    @r.get("/raw")
    async def raw(request: Request, address: int = Query(..., ge=0, le=0xFFFF),
                  count: int = Query(16, ge=1, le=MAX_READ_WORDS)):
        if address % 2:
            raise HTTPException(400, "JK-BMS requires an even start address")
        try:
            words = await asyncio.to_thread(poller().bus.read_words, address, count)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e)) from None
        masked = []
        if auth().token_expiry(request.cookies.get(COOKIE)) is None:
            words, masked = mask_secrets(address, words)
        return {"address": address, "words": words, "masked": masked}

    @r.get("/history")
    async def get_history(start: Optional[float] = None, end: Optional[float] = None,
                          metrics: str = "BatVol,BatCurrent,SOCStateOfcharge", cells: bool = False):
        end = end or time.time()
        start = start or end - 3600
        return await asyncio.to_thread(history().query, start, end, metrics.split(","), cells)

    @r.get("/history.csv")
    async def history_csv(start: Optional[float] = None, end: Optional[float] = None):
        end = end or time.time()
        start = start or end - 86400
        res = await asyncio.to_thread(history().query, start, end, METRICS, True, 100000)
        buf = io.StringIO()
        w = csv.writer(buf)
        ncells = len(res.get("cells", []))
        w.writerow(["time", *METRICS, *[f"cell{i + 1}" for i in range(ncells)]])
        for k, ts in enumerate(res["ts"]):
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                        *[res["series"][m][k] for m in METRICS],
                        *[res["cells"][i][k] for i in range(ncells)]])
        name = time.strftime("jkbms-%Y%m%d-%H%M.csv")
        return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @r.get("/logs")
    async def logs(limit: int = Query(200, ge=1, le=2000), level: Optional[str] = None):
        h = history()
        if not hasattr(h, "logs"):
            return []                          # SQLite backend: service log stays in the journal
        try:
            return await asyncio.to_thread(h.logs, limit, level)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(503, f"Log database unavailable: {e}") from None

    @r.get("/events")
    async def events(limit: int = 200, kind: Optional[str] = None):
        return await asyncio.to_thread(history().events, limit, kind)

    return r


def mount(app: FastAPI, web_dir) -> None:
    app.include_router(build_router(app))

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        p = app.state.poller
        q = p.subscribe()
        try:
            if p.snapshot:
                await sock.send_json(p.snapshot)
            while True:
                snap = await q.get()
                await sock.send_json(snap)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            p.unsubscribe(q)

    @app.get("/")
    async def index():
        return FileResponse(web_dir / "index.html", headers={"Cache-Control": "no-cache"})
