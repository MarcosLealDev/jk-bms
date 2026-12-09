"""HTTP API + WebSocket + static web UI."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .auth import COOKIE
from .history import METRICS
from .poller import WriteError, mask_secrets  # noqa: F401 (mask_secrets re-exported)
from .registers import AREAS, FIELDS, MAX_READ_WORDS


NO_PASSWORD = "No password set yet: open the web page to create one"


class WriteBody(BaseModel):
    value: Any = None
    confirm: Optional[str] = None


class LoginBody(BaseModel):
    password: str


class PasswordBody(BaseModel):
    current: str
    new: str


class BackupBody(BaseModel):
    name: str


class ChargeLimitBody(BaseModel):
    enabled: bool
    start_soc: int
    stop_soc: int
    charge_on: bool = True


def build_router(app: FastAPI) -> APIRouter:
    r = APIRouter(prefix="/api")

    def bms():
        """The BMS: a local Poller, or RemoteBms when this server is in "web" mode."""
        return app.state.bms

    def history():
        return app.state.history

    def auth():
        return app.state.auth

    def require_auth(request: Request) -> None:
        """Every write (settings, switches, commands) goes through this check."""
        if not auth().configured:
            raise HTTPException(503, NO_PASSWORD)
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
            raise HTTPException(503, NO_PASSWORD)
        ok = await asyncio.to_thread(auth().login, client, body.password)
        if not ok:
            app.state.history.event("auth", None, f"Failed login from {client}")
            raise HTTPException(401, "Wrong password")
        app.state.history.event("auth", None, f"Login from {client}")
        return _session(request, response)

    def _session(request: Request, response: Response) -> dict:
        """Log this browser in: set a fresh session cookie."""
        token = auth().make_token()
        response.set_cookie(COOKIE, token, max_age=auth().ttl, httponly=True, samesite="strict", path="/",
                            secure=request.url.scheme == "https")
        return {"configured": True, "logged_in": True, "expires": auth().token_expiry(token)}

    @r.post("/setup")
    async def setup(body: LoginBody, request: Request, response: Response):
        """First run: create the password while none exists (whoever opens the page first)."""
        client = request.client.host if request.client else "?"
        try:
            created = await asyncio.to_thread(auth().setup, body.password, f"web setup from {client}")
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        except Exception as e:  # noqa: BLE001
            raise HTTPException(503, f"Password store unavailable: {e}") from None
        if not created:
            raise HTTPException(409, "A password is already set. Log in instead.")
        app.state.history.event("auth", None, f"Password created from {client}")
        return _session(request, response)

    @r.post("/password", dependencies=[Depends(require_auth)])
    async def change_password(body: PasswordBody, request: Request, response: Response):
        """Change the password; every other session (on every backend) is logged out."""
        client = request.client.host if request.client else "?"
        wait = auth().retry_after(client)
        if wait:
            raise HTTPException(429, f"Too many failed attempts. Try again in {wait} s.")
        if not await asyncio.to_thread(auth().login, client, body.current):
            app.state.history.event("auth", None, f"Failed password change from {client} (wrong current password)")
            raise HTTPException(401, "Current password is wrong")
        try:
            await asyncio.to_thread(auth().set_password, body.new, f"web from {client}")
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        except Exception as e:  # noqa: BLE001
            raise HTTPException(503, f"Password store unavailable: {e}") from None
        app.state.history.event("auth", None, f"Password changed from {client}")
        return _session(request, response)

    @r.post("/logout")
    async def logout(response: Response):
        response.delete_cookie(COOKIE, path="/")
        return {"logged_in": False}

    @r.get("/snapshot")
    async def snapshot():
        return bms().snapshot or bms().build_snapshot()

    @r.get("/health")
    async def health(response: Response):
        """For Docker/monitoring: 200 when the history database is usable, else 503."""
        h = history()
        db = h.status() if hasattr(h, "status") else {"backend": "sqlite", "ok": True}
        snap = bms().snapshot or {}
        comms = snap.get("comms") or {}
        out = {"ok": bool(db.get("ok")), "version": app.version, "mode": app.state.cfg.get("mode", "all"),
               "database": db,
               "bms": {"ok": bool(comms.get("ok")), "linked": comms.get("linked", bool(snap)),
                       "error": comms.get("error"),
                       "age": round(time.time() - snap["ts"], 1) if snap.get("ts") else None}}
        if not out["ok"]:
            response.status_code = 503
        return out

    @r.get("/registers")
    async def registers():
        return {"areas": {k: {"base": a.base, "size": a.size, "readable": a.readable} for k, a in AREAS.items()},
                "fields": [f.to_dict() for f in FIELDS], "history_metrics": METRICS}

    async def _write(tag: str, body: WriteBody):
        try:
            return await bms().write(tag, body.value, body.confirm)
        except WriteError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from None

    @r.put("/settings/{tag}", dependencies=[Depends(require_auth)])
    async def write_setting(tag: str, body: WriteBody):
        return await _write(tag, body)

    @r.post("/command/{tag}", dependencies=[Depends(require_auth)])
    async def command(tag: str, body: WriteBody):
        return await _write(tag, body)

    # ------------------------------------------------------ settings backups
    def backups():
        return app.state.backups

    async def _backup_call(fn, *args):
        from .backups import BackupError
        try:
            return await asyncio.to_thread(fn, *args)
        except BackupError as e:
            raise HTTPException(e.status, str(e)) from None

    @r.get("/backups")
    async def list_backups():
        return await _backup_call(backups().list)

    @r.post("/backups", dependencies=[Depends(require_auth)])
    async def save_backup(body: BackupBody, request: Request):
        from .backups import capture, clean_name
        client = request.client.host if request.client else "?"
        try:
            name, data = clean_name(body.name), capture(bms().snapshot or {})
        except Exception as e:  # noqa: BLE001 - BackupError carries the status
            raise HTTPException(getattr(e, "status", 400), str(e)) from None
        b = await _backup_call(backups().save, name, f"web from {client}", data)
        app.state.history.event("backup", None, f"Settings backup \"{name}\" saved ({len(data['settings'])} values)")
        return b

    @r.get("/backups/{bid}")
    async def get_backup(bid: int):
        b = await _backup_call(backups().get, bid)
        if b is None:
            raise HTTPException(404, "No such backup")
        return b

    @r.get("/backups/{bid}/download")
    async def download_backup(bid: int):
        from .backups import as_download
        b = await _backup_call(backups().get, bid)
        if b is None:
            raise HTTPException(404, "No such backup")
        safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in b["name"])[:40].strip("-") or "backup"
        stamp = time.strftime("%Y%m%d-%H%M", time.localtime(b["created"]))
        body = json.dumps(as_download(b, app.version), indent=2, ensure_ascii=False)
        return Response(body, media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="jkbms-settings-{stamp}-{safe}.json"'})

    @r.delete("/backups/{bid}", dependencies=[Depends(require_auth)])
    async def delete_backup(bid: int):
        b = await _backup_call(backups().get, bid)
        if b is None or not await _backup_call(backups().delete, bid):
            raise HTTPException(404, "No such backup")
        app.state.history.event("backup", None, f"Settings backup \"{b['name']}\" deleted")
        return {"deleted": bid}

    # --------------------------------------------------------- charge limit
    @r.get("/charge-limit")
    async def get_charge_limit():
        return bms().charge_limit_status()

    @r.put("/charge-limit", dependencies=[Depends(require_auth)])
    async def put_charge_limit(body: ChargeLimitBody):
        try:
            return await bms().set_charge_limit(body.enabled, body.start_soc, body.stop_soc, body.charge_on)
        except WriteError as e:
            raise HTTPException(e.status, str(e)) from None

    @r.post("/refresh")
    async def refresh():
        bms().refresh("live", "settings", "info")
        return {"ok": True}

    @r.get("/raw")
    async def raw(request: Request, address: int = Query(..., ge=0, le=0xFFFF),
                  count: int = Query(16, ge=1, le=MAX_READ_WORDS)):
        if address % 2:
            raise HTTPException(400, "JK-BMS requires an even start address")
        logged_in = auth().token_expiry(request.cookies.get(COOKIE)) is not None
        try:
            return await bms().read_raw(address, count, unmask=logged_in)
        except WriteError as e:
            raise HTTPException(e.status, str(e)) from None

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


def mount_api(app: FastAPI) -> None:
    """JSON API under /api and the live WebSocket at /ws."""
    app.include_router(build_router(app))

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        p = app.state.bms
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


def mount_ui(app: FastAPI, web_dir) -> None:
    """The web pages (skipped with http.serve_ui = false, when a separate frontend serves them)."""
    @app.get("/")
    async def index():
        return FileResponse(web_dir / "index.html", headers={"Cache-Control": "no-cache"})


def mount(app: FastAPI, web_dir) -> None:
    mount_api(app)
    mount_ui(app, web_dir)
