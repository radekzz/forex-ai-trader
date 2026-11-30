"""Broker order lifecycle for validated strategies: entry signal -> EA report -> managed exits -> close report."""
from datetime import timedelta

from forex_trader.models import ExecutionReport, PositionInfo
from forex_trader.strategies.library import Candidate
from forex_trader.timeutil import iso
from tests.conftest import NOW, make_account, make_market
from tests.unit.test_news_selection import UP_CROSS, sel_entry, write_selection


def validated(settings, symbol="GBPUSD", opposite=True):
    settings.trading.enabled = True
    settings.smoke_test.auto_arm_on_first_demo_account = False
    e = sel_entry("ma_crossover", {"fast": 10, "slow": 30}, status="VALIDATED")
    e["candidate"]["exits"]["opposite_exit"] = opposite
    write_selection(settings, {symbol: [e]})
    return Candidate(**e["candidate"]).key


def open_report(engine, sid, symbol="GBPUSD", pos_id=777, side="BUY"):
    engine.on_execution_report(ExecutionReport(report_id=f"{sid}-OPEN", signal_id=sid, phase="OPEN", status="OK",
                                               position_id=pos_id, ticket=pos_id, symbol=symbol, side=side, volume=0.1,
                                               price=1.3, sl=1.29, tp=1.32, server_time=iso(NOW)), NOW)


def test_validated_strategy_orders_any_configured_symbol_and_is_managed(engine, db, settings):
    key = validated(settings)
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS, symbol="GBPUSD"), NOW)
    sig = db.one("SELECT * FROM signals WHERE kind='STRATEGY'")
    assert sig and sig["symbol"] == "GBPUSD" and sig["candidate"] == key and sig["timeframe"] == "M15"
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 0          # real order instead of paper
    open_report(engine, sig["signal_id"])
    pos = db.one("SELECT * FROM positions WHERE position_id=777")
    assert pos["candidate"] == key and pos["comment"] == "FAT-STR-" + sig["signal_id"] and pos["max_hold_bars"] == 96
    # time stop after 96 M15 bars -> one CLOSE request targeting the position comment, not repeated
    later = NOW + timedelta(hours=24, minutes=1)
    engine.on_market_data(make_market(now=later, symbol="GBPUSD"), later)
    engine.on_market_data(make_market(now=later + timedelta(seconds=2), symbol="GBPUSD"), later + timedelta(seconds=2))
    closes = db.query("SELECT * FROM signals WHERE kind='CLOSE'")
    assert len(closes) == 1 and closes[0]["target"] == pos["comment"] and closes[0]["reason"] == "MAX_HOLD"
    out = engine.pending_signals("GBPUSD", later)
    assert any(s["kind"] == "CLOSE" and s["target"] == pos["comment"] for s in out)
    engine.on_execution_report(ExecutionReport(report_id=f"{closes[0]['signal_id']}-CLOSE", signal_id=closes[0]["signal_id"],
                                               phase="CLOSE", status="OK", position_id=777, symbol="GBPUSD", side="BUY",
                                               price=1.305, profit=12.5, message="closed and verified"), later)
    pos = db.one("SELECT * FROM positions WHERE position_id=777")
    assert pos["status"] == "CLOSED" and pos["exit_reason"] == "MAX_HOLD" and pos["profit"] == 12.5


def test_opposite_signal_closes_broker_position_and_broker_close_is_recorded(engine, db, settings):
    key = validated(settings, opposite=True)
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS, symbol="GBPUSD"), NOW)
    sid = db.one("SELECT signal_id FROM signals WHERE kind='STRATEGY'")["signal_id"]
    open_report(engine, sid)
    down = UP_CROSS[:-1] + [1.16, 1.0]                                     # fast MA crosses below slow
    t2 = NOW + timedelta(minutes=15)
    engine.on_market_data(make_market(now=t2, closes=down, symbol="GBPUSD"), t2)
    assert db.one("SELECT reason FROM signals WHERE kind='CLOSE'")["reason"].startswith("OPPOSITE")
    # the EA reports the broker-side close (e.g. SL) of the original position under the opening signal id
    engine.on_execution_report(ExecutionReport(report_id=f"{sid}-CLOSE", signal_id=sid, phase="CLOSE", status="OK",
                                               position_id=777, symbol="GBPUSD", side="BUY", price=1.29, profit=-25.0,
                                               message="SL hit at broker"), t2)
    row = db.one("SELECT status, profit FROM positions WHERE position_id=777")
    assert row["status"] == "CLOSED" and row["profit"] == -25.0


def test_missing_broker_position_is_reconciled(engine, db, settings):
    validated(settings)
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS, symbol="GBPUSD"), NOW)
    sid = db.one("SELECT signal_id FROM signals WHERE kind='STRATEGY'")["signal_id"]
    open_report(engine, sid)
    live = PositionInfo(ticket=777, symbol="GBPUSD", side="BUY", volume=0.1, price_open=1.3, magic=26112701,
                        comment="FAT-STR-" + sid)
    t = NOW + timedelta(hours=3)                                          # a long-held position (old updated_at)
    engine.on_account_state(make_account(positions=[live]), t)
    engine.on_account_state(make_account(), t + timedelta(seconds=4))     # one snapshot without it (terminal syncing)
    engine.on_account_state(make_account(), t + timedelta(minutes=3))
    assert db.one("SELECT status FROM positions WHERE position_id=777")["status"] == "OPEN"
    engine.on_account_state(make_account(positions=[live]), t + timedelta(minutes=4))   # seen again -> timer reset
    engine.on_account_state(make_account(), t + timedelta(minutes=5))
    engine.on_account_state(make_account(), t + timedelta(minutes=9))
    assert db.one("SELECT status FROM positions WHERE position_id=777")["status"] == "OPEN"
    engine.on_account_state(make_account(), t + timedelta(minutes=10, seconds=30))
    assert "result unknown" in db.one("SELECT exit_reason FROM positions WHERE position_id=777")["exit_reason"]


def test_close_reason_comes_from_the_close_report(engine, db, settings):
    validated(settings)
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS, symbol="GBPUSD"), NOW)
    sid = db.one("SELECT signal_id FROM signals WHERE kind='STRATEGY'")["signal_id"]
    open_report(engine, sid)
    later = NOW + timedelta(hours=25)
    engine.on_market_data(make_market(now=later, symbol="GBPUSD"), later)        # MAX_HOLD close requested ...
    engine.on_execution_report(ExecutionReport(report_id=f"{sid}-CLOSE", signal_id=sid, phase="CLOSE", status="OK",
                                               position_id=777, symbol="GBPUSD", side="BUY", price=1.29, profit=-25.0,
                                               message="SL hit at broker"), later)   # ... but the SL hit first
    row = db.one("SELECT exit_reason, close_request_reason FROM positions WHERE position_id=777")
    assert row["exit_reason"] == "SL hit at broker" and row["close_request_reason"] == "MAX_HOLD"


def test_pending_entry_signals_count_toward_limits(engine, db, settings):
    validated(settings)
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS, symbol="GBPUSD"), NOW)
    assert db.one("SELECT COUNT(*) n FROM signals WHERE kind='STRATEGY'")["n"] == 1
    write_selection(settings, {"GBPUSD": [], "USDJPY": [sel_entry("ma_crossover", {"fast": 10, "slow": 30}, status="VALIDATED")]})
    import os, time
    os.utime(settings.paper.selection_file, (time.time() + 5, time.time() + 5))
    engine.on_market_data(make_market(closes=UP_CROSS, symbol="USDJPY"), NOW)
    assert db.one("SELECT COUNT(*) n FROM signals WHERE kind='STRATEGY'")["n"] == 1   # max 1 incl. the pending one
    assert "max open positions" in db.one("SELECT reasons FROM risk_decisions ORDER BY id DESC")["reasons"]


def test_not_validated_or_disabled_never_orders(engine, db, settings):
    validated(settings)
    settings.trading.enabled = False
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS, symbol="GBPUSD"), NOW)
    assert db.one("SELECT COUNT(*) n FROM signals WHERE kind='STRATEGY'")["n"] == 0


def test_portfolio_currency_limit_blocks_broker_order(engine, db, settings):
    validated(settings, symbol="EURUSD")
    settings.trading.max_open_positions = 5
    usd_long = [PositionInfo(ticket=i, symbol=s, side="SELL", volume=0.1, price_open=1.1, magic=26112701,
                             comment=f"FAT-STR-x{i}") for i, s in ((1, "GBPUSD"), (2, "AUDUSD"))]
    engine.on_account_state(make_account(positions=usd_long), NOW)
    engine.on_market_data(make_market(closes=[1.1] * 257 + [1.11] * 2 + [1.05]), NOW)   # SELL EURUSD = long USD
    assert db.one("SELECT COUNT(*) n FROM signals WHERE kind='STRATEGY'")["n"] == 0
    reasons = db.one("SELECT reasons FROM risk_decisions ORDER BY id DESC")["reasons"]
    assert "USD exposure" in reasons
