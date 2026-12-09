"""Entry point: python -m jkbms.main  (or uvicorn jkbms.main:app).

config "mode" picks what this machine does:
  all        poll the BMS and serve the web pages (single machine, default)
  collector  poll the BMS, store in PostgreSQL, run queued commands; no web server
  web        serve the web pages from PostgreSQL; no serial port
"""
from __future__ import annotations

import asyncio
import logging
import signal
import socket
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import mount_api, mount_ui
from .auth import make_auth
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


def make_history(cfg: dict, manage: bool = True):
    """History store plus (PostgreSQL) the handler that copies the service log into it."""
    h = cfg["history"]
    if h.get("backend") == "postgres":
        from .dblog import attach
        from .history_pg import PgHistory
        history = PgHistory(h["postgres"], h["sample_interval"], h["retention_days"],
                            timescaledb=h.get("timescaledb", "auto"), manage=manage)
        return history, attach(history, prefix="" if manage else "web/")
    return History(h["db"], h["sample_interval"], h["raw_days"], h["minute_days"]), None


def close_history(history, handler) -> None:
    if handler:
        from .dblog import detach
        detach(handler)
    history.close()


def start_bms(cfg: dict, history):
    """Local poller (modes all/collector), plus the database live link when enabled."""
    poller = Poller(make_bus(cfg), cfg, history)
    poller.charge_limit = ChargeLimit(cfg["charge_limit"]["file"])
    link = None
    if cfg["history"].get("backend") == "postgres" and cfg["link"].get("enabled", True):
        from .link import Collector
        link = Collector(cfg["history"]["postgres"], poller, cfg["link"]["command_timeout"])
        poller.listeners.append(link.publish)
        link.start(asyncio.get_running_loop())
    poller.start()
    return poller, link


def create_app(cfg: dict | None = None) -> FastAPI:
    cfg = cfg or load_config()
    web_only = cfg["mode"] == "web"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.history, handler = make_history(cfg, manage=not web_only)
        from .backups import make_backups
        app.state.backups = make_backups(cfg, app.state.history)
        link = None
        if web_only:
            from .link import RemoteBms
            app.state.bms = RemoteBms(cfg["history"]["postgres"], cfg["link"]["command_timeout"],
                                      cfg["link"]["stale_after"], source=f"web@{socket.gethostname()}")
            app.state.bms.start()
        else:
            app.state.bms, link = start_bms(cfg, app.state.history)
        app.state.poller = app.state.bms          # older name, kept for scripts
        app.state.auth = make_auth(cfg)
        if not await asyncio.to_thread(lambda: app.state.auth.configured):
            log.warning("No password set: open the web page to create one (settings and controls are locked)")
        yield
        await app.state.bms.stop()
        if link:
            await asyncio.to_thread(link.close)
        if hasattr(app.state.backups, "close"):
            app.state.backups.close()
        close_history(app.state.history, handler)

    app = FastAPI(title="JK-BMS", version=__version__, lifespan=lifespan)
    app.state.cfg = cfg

    @app.middleware("http")
    async def no_cache_static(request, call_next):
        resp = await call_next(request)
        if request.url.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"   # revalidate (ETag) so UI updates show up
        return resp

    mount_api(app)
    if cfg["http"].get("serve_ui", True):
        mount_ui(app, WEB)
        app.mount("/static", StaticFiles(directory=WEB), name="static")
    return app


async def run_collector(cfg: dict) -> None:
    """Mode "collector": poll, store and run commands until SIGTERM/SIGINT."""
    history, handler = make_history(cfg)
    poller, link = start_bms(cfg, history)
    log.info("jk-bms %s collector running: %s -> PostgreSQL %s (no web server in this mode)",
             __version__, cfg["serial"]["port"], cfg["history"]["postgres"].get("host"))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    log.info("collector stopping")
    await poller.stop()
    if link:
        await asyncio.to_thread(link.close)
    close_history(history, handler)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    if cfg["mode"] == "collector":
        asyncio.run(run_collector(cfg))
        return
    import uvicorn
    uvicorn.run(create_app(cfg), host=cfg["http"]["host"], port=cfg["http"]["port"], log_level="info",
                access_log=bool(cfg["http"].get("access_log", False)),
                # behind the frontend proxy: real client IP (login rate limit, events) and https scheme
                proxy_headers=True, forwarded_allow_ips=cfg["http"].get("forwarded_allow_ips", "127.0.0.1"))


if __name__ == "__main__":
    main()
