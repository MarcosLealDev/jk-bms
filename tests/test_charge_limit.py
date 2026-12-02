"""SOC charge limit: hysteresis logic, persistence, API (auth + effect on BatChargeEN)."""
import pytest

from jkbms.charge_limit import CHARGING, HOLDING, ChargeLimit


def make(tmp_path, start=30, stop=80, soc=50, charge_on=True):
    cl = ChargeLimit(str(tmp_path / "cl.json"))
    cl.update(enabled=True, start_soc=start, stop_soc=stop, charge_on=charge_on, soc=soc)
    return cl


def test_disabled_does_nothing(tmp_path):
    cl = ChargeLimit(str(tmp_path / "cl.json"))
    assert cl.target(50) == (None, None)


def test_hysteresis_cycle(tmp_path):
    cl = make(tmp_path, soc=50)
    assert cl.cfg.phase == CHARGING
    assert cl.target(79)[0] == 1
    want, reason = cl.target(80)
    assert want == 0 and "stop limit" in reason
    assert cl.target(60) == (0, None)            # in the band: keep holding
    assert cl.target(31)[0] == 0
    want, reason = cl.target(30)
    assert want == 1 and "start limit" in reason
    assert cl.target(60) == (1, None)            # in the band: keep charging


def test_enable_above_stop_holds(tmp_path):
    cl = make(tmp_path, soc=95)
    assert cl.cfg.phase == HOLDING
    assert cl.target(95)[0] == 0


def test_charge_switch_off_forces_off(tmp_path):
    cl = make(tmp_path, soc=10, charge_on=False)
    assert cl.target(10)[0] == 0


def test_unknown_soc_is_ignored(tmp_path):
    cl = make(tmp_path)
    assert cl.target(None) == (None, None)


def test_validation(tmp_path):
    cl = ChargeLimit(str(tmp_path / "cl.json"))
    for start, stop in ((80, 30), (50, 52), (-1, 50), (20, 101)):
        with pytest.raises(ValueError):
            cl.update(enabled=True, start_soc=start, stop_soc=stop, charge_on=True, soc=50)


def test_persists_across_restart(tmp_path):
    cl = make(tmp_path, soc=50)
    cl.target(80)                                  # -> holding
    again = ChargeLimit(str(tmp_path / "cl.json"))
    assert again.cfg.enabled and again.cfg.phase == HOLDING
    assert (again.cfg.start_soc, again.cfg.stop_soc) == (30, 80)


# --------------------------------------------------------------------- API
testclient = pytest.importorskip("fastapi.testclient")


@pytest.fixture
def client(tmp_path):
    from jkbms.auth import write_auth_file
    from jkbms.config import DEFAULTS, _merge
    from jkbms.main import create_app
    write_auth_file(tmp_path / "auth.json", "test-password-1")
    cfg = _merge(DEFAULTS, {"simulate": True,
                            "history": {"db": str(tmp_path / "h.sqlite3")},
                            "auth": {"file": str(tmp_path / "auth.json")},
                            "charge_limit": {"file": str(tmp_path / "cl.json")}})
    with testclient.TestClient(create_app(cfg)) as c:
        import time
        for _ in range(50):                      # wait for the first poll
            if c.get("/api/snapshot").json().get("values", {}).get("SOCStateOfcharge") is not None:
                break
            time.sleep(0.1)
        yield c


def charge_en(c):
    return c.get("/api/snapshot").json()["values"]["BatChargeEN"]


def test_api_requires_login(client):
    body = {"enabled": True, "start_soc": 20, "stop_soc": 50, "charge_on": True}
    assert client.put("/api/charge-limit", json=body).status_code == 401
    assert client.get("/api/charge-limit").json()["enabled"] is False


def test_api_drives_charge_switch(client):
    assert client.post("/api/login", json={"password": "test-password-1"}).status_code == 200
    # simulator SOC is 61 %: a 20/50 limit means "holding" -> charge switch OFF
    r = client.put("/api/charge-limit", json={"enabled": True, "start_soc": 20, "stop_soc": 50, "charge_on": True})
    assert r.status_code == 200 and r.json()["phase"] == "holding"
    assert charge_en(client) == 0
    # raise the stop limit above SOC -> charging -> switch ON
    r = client.put("/api/charge-limit", json={"enabled": True, "start_soc": 20, "stop_soc": 90, "charge_on": True})
    assert r.json()["phase"] == "charging"
    assert charge_en(client) == 1
    # user turns Charge off while the limit is active -> OFF
    client.put("/api/charge-limit", json={"enabled": True, "start_soc": 20, "stop_soc": 90, "charge_on": False})
    assert charge_en(client) == 0
    # disable: manual again, switch follows the user's choice
    client.put("/api/charge-limit", json={"enabled": False, "start_soc": 20, "stop_soc": 90, "charge_on": True})
    assert charge_en(client) == 1
    assert client.put("/api/charge-limit", json={"enabled": True, "start_soc": 60, "stop_soc": 62}).status_code == 400
    kinds = [e["kind"] for e in client.get("/api/events").json()]
    assert "charge_limit" in kinds


def test_raw_hides_serial_and_passcodes_unless_logged_in(client):
    from jkbms.api import mask_secrets
    assert mask_secrets(0x1424, [1, 2, 3])[1] == [2]               # 0x1428.. masked, 0x1424/6 not
    assert mask_secrets(0x1448, [1] * 12)[1] == [4, 5, 6, 7, 8, 9, 10, 11]   # 0x1450..0x145F
    r = client.get("/api/raw", params={"address": 0x1400, "count": 64}).json()
    assert r["masked"] and all(r["words"][k] is None for k in r["masked"])
    assert r["words"][0] is not None                               # model name is not secret
    assert all(r["words"][k] is None for k in range(0x14, 0x24))   # 0x1428..0x1447
    client.post("/api/login", json={"password": "test-password-1"})
    r = client.get("/api/raw", params={"address": 0x1400, "count": 64}).json()
    assert r["masked"] == [] and None not in r["words"]
