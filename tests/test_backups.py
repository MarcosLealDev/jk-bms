"""Settings backups: capture rules and the API (SQLite store, simulated BMS)."""
import time

import pytest

from jkbms.backups import BACKUP_TAGS, BackupError, capture


def _snap(age_settings=5, ok=True, linked=None, values=None):
    now = time.time()
    comms = {"ok": ok, "area_ts": {"settings": now - age_settings, "info": now - 10, "live": now}}
    if linked is not None:
        comms["linked"] = linked
    return {"ts": now, "comms": comms, "values": values if values is not None else {t: 1 for t in BACKUP_TAGS}}


def test_capture_rules():
    d = capture(_snap())
    assert set(d["settings"]) == set(BACKUP_TAGS) and "bms" in d and d["read_at"]
    assert not any(t in d["settings"] for t in ("Emergency", "Shutdown", "LIFEPO4"))   # commands are not settings
    for bad in (_snap(age_settings=600), _snap(ok=False), _snap(linked=False), _snap(values={})):
        with pytest.raises(BackupError) as e:
            capture(bad)
        assert e.value.status == 503


testclient = pytest.importorskip("fastapi.testclient")


@pytest.fixture
def client(tmp_path):
    from jkbms.auth import write_auth_file
    from jkbms.config import DEFAULTS, _merge
    from jkbms.main import create_app
    write_auth_file(tmp_path / "auth.json", "backup-pass-1")
    cfg = _merge(DEFAULTS, {"simulate": True,
                            "history": {"db": str(tmp_path / "h.sqlite3")},
                            "auth": {"file": str(tmp_path / "auth.json")},
                            "charge_limit": {"file": str(tmp_path / "cl.json")}})
    with testclient.TestClient(create_app(cfg)) as c:
        for _ in range(50):                      # wait for the first full poll
            if c.get("/api/snapshot").json().get("comms", {}).get("area_ts", {}).get("info"):
                break
            time.sleep(0.1)
        yield c


def test_backup_api(client):
    assert client.get("/api/backups").json() == []
    assert client.post("/api/backups", json={"name": "initial"}).status_code == 401      # login needed
    client.post("/api/login", json={"password": "backup-pass-1"})
    assert client.post("/api/backups", json={"name": "   "}).status_code == 400
    r = client.post("/api/backups", json={"name": "  initial   setup "})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["name"] == "initial setup" and b["created_by"].startswith("web from")
    current = client.get("/api/snapshot").json()["values"]
    assert b["settings"]["VolCellOV"] == current["VolCellOV"] and len(b["settings"]) > 50
    assert b["bms"]["ManufacturerDeviceID"]

    lst = client.get("/api/backups").json()
    assert [x["id"] for x in lst] == [b["id"]]
    assert client.get(f"/api/backups/{b['id']}").json()["settings"] == b["settings"]
    d = client.get(f"/api/backups/{b['id']}/download")
    assert d.status_code == 200 and "attachment" in d.headers["content-disposition"]
    assert "initial-setup" in d.headers["content-disposition"]
    j = d.json()
    assert j["type"] == "jk-bms settings backup" and j["settings"] == b["settings"]
    assert j["fields"]["VolCellOV"]["name"] and j["fields"]["VolCellOV"]["address"].startswith("0x")

    client.post("/api/logout")
    client.cookies.clear()
    assert client.delete(f"/api/backups/{b['id']}").status_code == 401
    assert client.get(f"/api/backups/{b['id']}").status_code == 200                   # viewing stays open
    client.post("/api/login", json={"password": "backup-pass-1"})
    assert client.delete(f"/api/backups/{b['id']}").status_code == 200
    assert client.get(f"/api/backups/{b['id']}").status_code == 404
    kinds = [(e["kind"], e["message"]) for e in client.get("/api/events?kind=backup").json()]
    assert len(kinds) == 2 and "saved" in kinds[1][1] and "deleted" in kinds[0][1]
