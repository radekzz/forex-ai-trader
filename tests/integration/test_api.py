import json

import pytest
from fastapi.testclient import TestClient

from forex_trader.api.server import create_app
from forex_trader.execution.file_bridge import FileBridge
from forex_trader.timeutil import iso, utcnow
from tests.conftest import TOKEN, make_account, make_market

H = {"X-Auth-Token": TOKEN}


@pytest.fixture
def client(settings, db):
    app = create_app(settings, db, TOKEN)
    with TestClient(app) as c:
        yield c, app


def live_market():
    return make_market(now=utcnow())


def test_health_open_but_rest_requires_token(client):
    c, _ = client
    assert c.get("/health").status_code == 200
    assert c.get("/signals", params={"symbol": "EURUSD"}).status_code == 401
    assert c.post("/heartbeat", json={}, headers={"X-Auth-Token": "wrong"}).status_code == 401


def test_full_http_smoke_flow(client, db):
    c, app = client
    assert c.post("/heartbeat", json={"ea_id": "x"}, headers=H).status_code == 200
    assert c.post("/account-state", json=json.loads(make_account().model_dump_json()), headers=H).status_code == 200
    app.state.engine.arm_smoke_test()
    assert c.post("/market-data", json=json.loads(live_market().model_dump_json()), headers=H).status_code == 200
    sigs = c.get("/signals", params={"symbol": "EURUSD"}, headers=H).json()["signals"]
    assert len(sigs) == 1
    sid = sigs[0]["signal_id"]
    for phase in ("OPEN", "CLOSE"):
        r = c.post("/execution-report", headers=H, json={"report_id": f"{sid}-{phase}", "signal_id": sid,
                                                           "phase": phase, "status": "OK", "position_id": 9})
        assert r.json() == {"ok": True, "duplicate": False}
    assert app.state.engine.smoke_state()["status"] == "COMPLETED"
    assert c.get("/status", headers=H).json()["smoke_test"]["status"] == "COMPLETED"


def test_invalid_payload_rejected(client):
    c, _ = client
    assert c.post("/market-data", json={"symbol": "EURUSD", "bid": -1}, headers=H).status_code == 422


def test_file_bridge_roundtrip(settings, db, tmp_path):
    from forex_trader.execution.engine import Engine
    eng = Engine(settings, db)
    fb = FileBridge(eng, tmp_path / "bridge", TOKEN, ["EURUSD"])
    msgs = [("/heartbeat", {"ea_id": "x", "server_time": iso(utcnow())}),
            ("/account-state", json.loads(make_account().model_dump_json())),
            ("/market-data", json.loads(live_market().model_dump_json()))]
    eng.arm_smoke_test()
    for i, (t, body) in enumerate(msgs):
        (fb.out_dir / f"{i:03d}.json").write_text(json.dumps({"type": t, "token": TOKEN, "body": body}))
    (fb.out_dir / "999.json").write_text(json.dumps({"type": "/heartbeat", "token": "bad", "body": {}}))
    (fb.out_dir / "ignored.tmp").write_text("partial")
    (fb.out_dir / "998.json").write_text("[1, 2]")
    assert fb.poll_once() == 5
    assert (fb.rejected_dir / "999.json").exists() and (fb.rejected_dir / "998.json").exists()
    assert (fb.out_dir / "ignored.tmp").exists()
    data = json.loads((fb.in_dir / "signals_EURUSD.json").read_text())
    assert len(data["signals"]) == 1 and data["signals"][0]["kind"] == "SMOKE_TEST"
    assert data["token"] == TOKEN
    assert db.one("SELECT COUNT(*) n FROM heartbeats")["n"] == 1
    errs = " ".join(r["message"] for r in db.query("SELECT message FROM errors"))
    assert "invalid token" in errs and "object body" in errs
