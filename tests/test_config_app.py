"""Environment overrides (Docker) and the API-only backend (http.serve_ui = false)."""
import copy

import pytest

from jkbms.config import DEFAULTS, _merge, env_overrides


def test_env_overrides(tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("s3cret\n")
    o = env_overrides({"JKBMS_MODE": "web", "JKBMS_DATA_DIR": "/data", "JKBMS_SERVE_UI": "0",
                       "JKBMS_HTTP_PORT": "9000", "JKBMS_PG_HOST": "nas", "JKBMS_PG_PORT": "5433",
                       "JKBMS_PG_USER": "jkbms_web", "JKBMS_PG_PASSWORD_FILE": str(secret)})
    cfg = _merge(DEFAULTS, o)
    assert cfg["mode"] == "web"
    assert cfg["auth"]["file"] == "/data/auth.json" and cfg["charge_limit"]["file"] == "/data/charge_limit.json"
    assert cfg["http"]["serve_ui"] is False and cfg["http"]["port"] == 9000
    assert cfg["history"]["backend"] == "postgres"
    pg = cfg["history"]["postgres"]
    assert (pg["host"], pg["port"], pg["user"], pg["password"], pg["dbname"]) == \
        ("nas", 5433, "jkbms_web", "s3cret", "jk_bms")      # dbname keeps its default
    assert cfg["history"]["db"] == "/data/history.sqlite3"


def test_no_env_changes_nothing():
    assert env_overrides({}) == {}


@pytest.mark.parametrize("serve_ui", [True, False])
def test_api_only_backend(tmp_path, serve_ui):
    from fastapi.testclient import TestClient
    from jkbms.main import create_app
    cfg = copy.deepcopy(DEFAULTS)
    cfg = _merge(cfg, {"simulate": True, "http": {"serve_ui": serve_ui},
                       "history": {"db": str(tmp_path / "h.sqlite3")},
                       "auth": {"file": str(tmp_path / "auth.json")},
                       "charge_limit": {"file": str(tmp_path / "cl.json")}})
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/registers").status_code == 200
        h = c.get("/api/health")
        assert h.status_code == 200 and h.json()["ok"] is True and h.json()["database"]["backend"] == "sqlite"
        assert (c.get("/").status_code == 200) is serve_ui
        assert (c.get("/static/app.js").status_code == 200) is serve_ui
