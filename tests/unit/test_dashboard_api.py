from fastapi.testclient import TestClient

from forex_trader.api.server import create_app
from tests.conftest import NOW, make_account, make_market
from tests.unit.test_news_selection import UP_CROSS, sel_entry, write_selection


def test_dashboard_page_and_data(settings, db):
    write_selection(settings, {"EURUSD": [sel_entry("ma_crossover", {"fast": 10, "slow": 30})]})
    app = create_app(settings, db, token="x" * 32)
    eng = app.state.engine
    eng.on_account_state(make_account(), NOW)
    eng.on_market_data(make_market(closes=UP_CROSS), NOW)
    c = TestClient(app)
    page = c.get("/dashboard")
    assert page.status_code == 200 and "Co bot sleduje" in page.text and page.headers["x-frame-options"] == "DENY"
    d = c.get("/api/dashboard").json()
    assert d["mode"] == "PAPER" and d["markets"][0]["symbol"] == "EURUSD"
    w = d["watch"][0]
    assert "SMA10" in w["rule"] and w["last_decision"] and w["next_bar_close"]
    assert d["paper"]["open"] and "SL" in d["paper"]["open"][0]["manage"] and d["paper"]["open"][0]["opened_because"]
    assert "token" not in str(d).lower() and "password" not in str(d).lower()


def test_dashboard_rejects_foreign_host(settings, db):
    c = TestClient(create_app(settings, db, token="x" * 32))
    assert c.get("/api/dashboard", headers={"host": "evil.example:8765"}).status_code == 403
