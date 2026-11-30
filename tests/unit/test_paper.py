from datetime import timedelta

from forex_trader.models import Bar
from forex_trader.timeutil import iso
from tests.conftest import NOW, make_account, make_market

UP_CROSS = [1.1] * 30 + [1.09] * 2 + [1.15]   # fast SMA crosses above slow on the last bar
DOWN_CROSS = [1.1] * 30 + [1.11] * 2 + [1.05]


def open_buy(engine, db):
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    t = db.one("SELECT * FROM paper_trades")
    assert t and t["side"] == "BUY" and t["status"] == "OPEN"
    return t


def tick(engine, now, bid, ask=None, bars=None):
    m = make_market(now=now)
    m.bid, m.ask = bid, ask if ask is not None else bid + 0.00012
    m.bars = bars or []
    engine.on_market_data(m, now)


def test_signal_opens_paper_trade_and_never_a_broker_signal(engine, db):
    t = open_buy(engine, db)
    assert t["open_price"] == 1.10012                    # BUY at ask
    assert round(t["sl"], 5) == round(1.10012 - 0.002, 5) and round(t["tp"], 5) == round(1.10012 + 0.003, 5)
    assert db.one("SELECT COUNT(*) n FROM signals WHERE kind='STRATEGY'")["n"] == 0
    assert "paper BUY opened" in db.one("SELECT reason FROM decisions ORDER BY id DESC")["reason"]


def test_paper_take_profit_on_tick(engine, db):
    t = open_buy(engine, db)
    tick(engine, NOW + timedelta(seconds=2), bid=t["tp"] + 0.0001)
    c = db.one("SELECT * FROM paper_trades")
    assert c["status"] == "CLOSED" and c["exit_reason"] == "TP" and c["close_price"] == t["tp"]
    assert abs(c["r_multiple"] - 1.5) < 1e-6
    assert abs(c["est_pnl"] - 1.5 * 25.0) < 0.01         # 0.25 % of 10k equity at risk


def test_paper_stop_gap_fills_at_worse_price(engine, db):
    t = open_buy(engine, db)
    tick(engine, NOW + timedelta(seconds=2), bid=t["sl"] - 0.001)
    c = db.one("SELECT * FROM paper_trades")
    assert c["exit_reason"] == "SL" and c["close_price"] < t["sl"] and c["r_multiple"] < -1


def test_paper_bar_with_both_levels_assumes_stop_first(engine, db):
    t = open_buy(engine, db)
    later = NOW + timedelta(minutes=15)
    bar = Bar(t=iso(later), o=1.1001, h=t["tp"] + 0.001, l=t["sl"] - 0.0001, c=1.1001)
    tick(engine, later + timedelta(minutes=15), bid=1.1001, bars=[bar])
    c = db.one("SELECT * FROM paper_trades")
    assert c["exit_reason"] == "SL"


def test_paper_ignores_bar_that_started_before_entry(engine, db):
    t = open_buy(engine, db)
    bar = Bar(t=iso(NOW - timedelta(minutes=5)), o=1.1, h=1.1, l=t["sl"] - 0.001, c=1.1)
    tick(engine, NOW + timedelta(minutes=15), bid=1.1001, bars=[bar])
    assert db.one("SELECT status FROM paper_trades")["status"] == "OPEN"


def test_paper_sell_and_max_hold(engine, db, settings):
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=DOWN_CROSS), NOW)
    t = db.one("SELECT * FROM paper_trades")
    assert t["side"] == "SELL" and t["open_price"] == 1.1000   # SELL at bid
    later = NOW + timedelta(minutes=15 * settings.paper.max_hold_bars)
    tick(engine, later, bid=1.0995, ask=1.0996)
    c = db.one("SELECT * FROM paper_trades")
    assert c["exit_reason"] == "MAX_HOLD" and c["close_price"] == 1.0996 and c["pnl_points"] == 40.0


def test_paper_one_position_per_symbol(engine, db):
    open_buy(engine, db)
    engine._last_bar.clear()
    engine.on_market_data(make_market(now=NOW + timedelta(seconds=1), closes=DOWN_CROSS), NOW + timedelta(seconds=1))
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 1
    assert "paper blocked" in db.one("SELECT reason FROM decisions ORDER BY id DESC")["reason"]


def test_paper_respects_risk_rules(engine, db):
    engine.on_account_state(make_account(trade_mode="REAL"), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 0


def test_paper_disabled_when_real_trading_enabled(engine, db, settings):
    settings.trading.enabled = True
    open_buy_attempt = make_market(closes=UP_CROSS)
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(open_buy_attempt, NOW)
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 0


def test_status_exposes_paper(engine, db):
    open_buy(engine, db)
    st = engine.status()
    assert st["mode"] == "PAPER" and st["paper"]["open_trades"] == 1 and "pnl_points" in st["paper"]["open"][0]


def test_max_hold_waits_for_market_to_reopen(engine, db, settings):
    t = open_buy(engine, db)
    later = NOW + timedelta(minutes=15 * settings.paper.max_hold_bars + 1)
    m = make_market(now=later, market_open=False)
    engine.on_market_data(m, later)
    assert db.one("SELECT status FROM paper_trades")["status"] == "OPEN"
    tick(engine, later + timedelta(hours=40), bid=1.0995)          # reopening gap price
    c = db.one("SELECT * FROM paper_trades")
    assert c["exit_reason"] == "MAX_HOLD" and c["close_price"] == 1.0995


def test_paper_failure_does_not_break_smoke_path(engine, db, monkeypatch):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    monkeypatch.setattr(engine.paper, "on_market", lambda *a: 1 / 0)
    engine.on_market_data(make_market(), NOW)
    assert engine.smoke_state()["status"] == "SIGNAL_ISSUED"
    assert db.one("SELECT COUNT(*) n FROM errors WHERE source='paper'")["n"] == 1
