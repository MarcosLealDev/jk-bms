"""Password protection: hashing, sessions, rate limit, and the API gate on writes."""
import time

import pytest

from jkbms.auth import COOKIE, MAX_FAILS, Auth, check_password, hash_password, write_auth_file


def test_hash_roundtrip():
    h = hash_password("correct horse", iterations=1000)
    assert check_password("correct horse", h)
    assert not check_password("wrong", h)
    assert not check_password("x", "garbage")


def test_tokens(tmp_path):
    f = tmp_path / "auth.json"
    a = Auth(str(f))
    assert not a.configured
    assert a.token_expiry("1.2.3") is None
    write_auth_file(f, "first-password")
    assert a.configured
    assert (f.stat().st_mode & 0o777) == 0o600
    t = a.make_token()
    assert a.token_expiry(t) > time.time()
    exp, nonce, sig = t.split(".")
    assert a.token_expiry(f"{int(exp) + 9999}.{nonce}.{sig}") is None      # tampered expiry
    assert a.token_expiry("not-a-token") is None
    # changing the password invalidates existing sessions
    time.sleep(0.01)
    write_auth_file(f, "second-password")
    import os
    os.utime(f, (time.time() + 5, time.time() + 5))   # make sure mtime changes on coarse filesystems
    assert a.token_expiry(t) is None


def test_rate_limit(tmp_path):
    f = tmp_path / "auth.json"
    write_auth_file(f, "the-password")
    a = Auth(str(f))
    for _ in range(MAX_FAILS):
        assert not a.login("1.2.3.4", "nope")
    assert a.retry_after("1.2.3.4") > 0
    assert a.retry_after("5.6.7.8") == 0


# --------------------------------------------------------------------- API
fastapi_testclient = pytest.importorskip("fastapi.testclient")


@pytest.fixture
def client(tmp_path):
    from jkbms.config import DEFAULTS, _merge
    from jkbms.main import create_app
    cfg = _merge(DEFAULTS, {"simulate": True,
                            "history": {"db": str(tmp_path / "h.sqlite3")},
                            "auth": {"file": str(tmp_path / "auth.json")},
                            "charge_limit": {"file": str(tmp_path / "cl.json")}})
    with fastapi_testclient.TestClient(create_app(cfg)) as c:
        c.auth_file = tmp_path / "auth.json"
        yield c


def put(c, tag, value):
    return c.put(f"/api/settings/{tag}", json={"value": value})


def test_api_locked_without_password(client):
    assert client.get("/api/snapshot").status_code == 200          # viewing stays open
    assert client.get("/api/auth").json() == {"configured": False, "logged_in": False, "expires": None}
    assert put(client, "VolBalanTrig", 0.011).status_code == 503
    assert client.post("/api/command/Timecalibration", json={}).status_code == 503
    assert client.post("/api/login", json={"password": "x"}).status_code == 503


def test_api_login_flow(client):
    write_auth_file(client.auth_file, "battery-pass-1")
    assert put(client, "VolBalanTrig", 0.011).status_code == 401
    assert client.post("/api/command/Emergency", json={"confirm": "Emergency"}).status_code == 401
    assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
    r = client.post("/api/login", json={"password": "battery-pass-1"})
    assert r.status_code == 200 and COOKIE in r.cookies
    assert client.get("/api/auth").json()["logged_in"] is True
    r = put(client, "VolBalanTrig", 0.011)
    assert r.status_code == 200 and r.json()["verified"] is True
    client.post("/api/logout")
    client.cookies.clear()
    assert put(client, "VolBalanTrig", 0.010).status_code == 401
    kinds = [e["kind"] for e in client.get("/api/events").json()]
    assert "auth" in kinds and "write" in kinds


def test_api_first_run_setup(client):
    assert client.post("/api/setup", json={"password": "short"}).status_code == 400
    r = client.post("/api/setup", json={"password": "first-visit-1"})
    assert r.status_code == 200 and r.json()["logged_in"] is True and COOKIE in r.cookies
    assert client.get("/api/auth").json()["configured"] is True
    assert put(client, "VolBalanTrig", 0.011).status_code == 200      # logged in right away
    # a second first-run setup (another visitor) is refused, the password stays
    other = fastapi_testclient.TestClient(client.app)
    assert other.post("/api/setup", json={"password": "attacker-pass"}).status_code == 409
    assert other.post("/api/login", json={"password": "first-visit-1"}).status_code == 200
    assert any("Password created" in e["message"] for e in client.get("/api/events").json())


def test_api_change_password(client):
    write_auth_file(client.auth_file, "old-password-1")
    assert client.post("/api/password", json={"current": "old-password-1", "new": "new-password-1"}).status_code == 401
    assert client.post("/api/login", json={"password": "old-password-1"}).status_code == 200
    other = fastapi_testclient.TestClient(client.app)
    assert other.post("/api/login", json={"password": "old-password-1"}).status_code == 200
    assert client.post("/api/password", json={"current": "wrong-one", "new": "new-password-1"}).status_code == 401
    assert client.post("/api/password", json={"current": "old-password-1", "new": "short"}).status_code == 400
    r = client.post("/api/password", json={"current": "old-password-1", "new": "new-password-1"})
    assert r.status_code == 200 and r.json()["logged_in"] is True
    assert client.get("/api/auth").json()["logged_in"] is True        # this browser stays logged in
    assert other.get("/api/auth").json()["logged_in"] is False        # every other session is out
    assert other.post("/api/login", json={"password": "old-password-1"}).status_code == 401
    assert other.post("/api/login", json={"password": "new-password-1"}).status_code == 200
