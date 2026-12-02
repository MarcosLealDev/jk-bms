"""Entry point: python -m jkbms.main  (or uvicorn jkbms.main:app)."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .api import mount
from .auth import Auth
from .charge_limit import ChargeLimit
from .config import ROOT, load_config
from .history import History
from .poller import Poller

WEB = ROOT / "web"
log = logging.getLogger("jkbms")


def make_bus(cfg: dict):
    if cfg.get("simulate"):
        from .simbus import SimBus
        log.warning("SIMULATION MODE: serving tests/fixtures/dump.json")
        return SimBus()
    from .bus import BmsBus
    s = cfg["serial"]
    return BmsBus(s["port"], s["baudrate"], s["bytesize"], s["parity"], s["stopbits"], s["unit"],
                  s["timeout"], s["retries"], s["frame_gap"])


def create_app(cfg: dict | None = None) -> FastAPI:
    cfg = cfg or load_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        h = cfg["history"]
        if h.get("backend") == "postgres":
            from .history_pg import PgHistory
            app.state.history = PgHistory(h["postgres"], h["sample_interval"], h["retention_days"],
                                           timescaledb=h.get("timescaledb", "auto"))
            from .dblog import attach
            app.state.log_handler = attach(app.state.history)
        else:
            app.state.history = History(h["db"], h["sample_interval"], h["raw_days"], h["minute_days"])
        app.state.poller = Poller(make_bus(cfg), cfg, app.state.history)
        app.state.auth = Auth(cfg["auth"]["file"], cfg["auth"]["session_hours"])
        app.state.poller.charge_limit = ChargeLimit(cfg["charge_limit"]["file"])
        if not app.state.auth.configured:
            log.warning("No password set: settings and controls are locked. Run: ~/jk-bms/set-password.sh")
        app.state.poller.start()
        yield
        await app.state.poller.stop()
        if getattr(app.state, "log_handler", None):
            from .dblog import detach
            detach(app.state.log_handler)
        app.state.history.close()

    app = FastAPI(title="JK-BMS", lifespan=lifespan)
    app.state.cfg = cfg
    @app.middleware("http")
    async def no_cache_static(request, call_next):
        resp = await call_next(request)
        if request.url.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"   # revalidate (ETag) so UI updates show up
        return resp

    mount(app, WEB)
    app.mount("/static", StaticFiles(directory=WEB), name="static")
    return app




def main() -> None:
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    uvicorn.run(create_app(cfg), host=cfg["http"]["host"], port=cfg["http"]["port"], log_level="info",
                access_log=bool(cfg["http"].get("access_log", False)))


if __name__ == "__main__":
    main()
