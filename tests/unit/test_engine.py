from datetime import timedelta

from forex_trader.models import ExecutionReport
from tests.conftest import NOW, make_account, make_market, smoke_position


def rep(sid, phase, status="OK", **kw):
    return ExecutionReport(report_id=f"{sid}-{phase}", signal_id=sid, phase=phase, status=status, **kw)


def test_smoke_full_lifecycle(engine, db):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    st = engine.smoke_state()
    assert st["status"] == "SIGNAL_ISSUED"
    sid = st["signal_id"]
    sigs = engine.pending_signals("EURUSD", NOW)
    assert len(sigs) == 1 and sigs[0]["kind"] == "SMOKE_TEST" and sigs[0]["comment"] == f"FAT-SMK-{sid}"
    assert sigs[0]["sl_points"] > 0 and sigs[0]["tp_points"] > 0
    assert engine.on_execution_report(rep(sid, "OPEN", position_id=77, volume=0.14, price=1.1, sl=1.098, tp=1.102), NOW)
    assert engine.smoke_state()["status"] == "OPENED"
    assert engine.on_execution_report(rep(sid, "CLOSE", position_id=77, price=1.1001, profit=1.2), NOW)
    assert engine.smoke_state()["status"] == "COMPLETED"
    pos = db.one("SELECT * FROM positions WHERE position_id=77")
    assert pos["status"] == "CLOSED" and pos["profit"] == 1.2 and pos["sl"] == 1.098
    # disabled automatically: no new smoke signals
    engine.on_market_data(make_market(now=NOW + timedelta(seconds=5)), NOW + timedelta(seconds=5))
    assert db.one("SELECT COUNT(*) n FROM signals")["n"] == 1


def test_smoke_never_issued_on_real_account(engine, db):
    engine.on_account_state(make_account(trade_mode="REAL"), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    assert engine.smoke_state()["status"] == "ARMED"
    assert db.one("SELECT COUNT(*) n FROM signals")["n"] == 0
    r = db.one("SELECT reasons FROM risk_decisions ORDER BY id DESC")
    assert "not DEMO" in r["reasons"]


def test_smoke_waits_while_market_closed(engine, db):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    for i in range(5):
        engine.on_market_data(make_market(market_open=False), NOW)
    assert engine.smoke_state()["status"] == "ARMED"
    assert db.one("SELECT COUNT(*) n FROM risk_decisions")["n"] == 1  # deduplicated block logging


def test_smoke_blocked_by_leftover_smoke_position(engine, db):
    engine.on_account_state(make_account(positions=[smoke_position("old")]), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    assert engine.smoke_state()["status"] == "ARMED"


def test_duplicate_execution_report_is_idempotent(engine, db):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    sid = engine.smoke_state()["signal_id"]
    assert engine.on_execution_report(rep(sid, "OPEN", position_id=5), NOW) is True
    assert engine.on_execution_report(rep(sid, "OPEN", position_id=5), NOW) is False
    assert db.one("SELECT COUNT(*) n FROM execution_reports")["n"] == 1


def test_signal_expiration(engine, settings):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    later = NOW + timedelta(seconds=settings.api.signal_ttl_seconds + 1)
    assert engine.pending_signals("EURUSD", later) == []


def test_expired_unexecuted_smoke_signal_rearms_only_after_grace(engine, settings):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    just_expired = NOW + timedelta(seconds=settings.api.signal_ttl_seconds + 1)
    engine.on_account_state(make_account(), just_expired)
    assert engine.smoke_state()["status"] == "SIGNAL_ISSUED"  # a late OPEN report may still arrive
    much_later = NOW + timedelta(minutes=10)
    engine.on_account_state(make_account(), much_later)
    assert engine.smoke_state()["status"] == "ARMED"


def test_late_open_report_for_rearmed_signal_is_adopted(engine):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    sid = engine.smoke_state()["signal_id"]
    engine.on_account_state(make_account(), NOW + timedelta(minutes=10))
    assert engine.smoke_state()["status"] == "ARMED"
    engine.on_execution_report(rep(sid, "OPEN", position_id=3), NOW + timedelta(minutes=10))
    st = engine.smoke_state()
    assert st["status"] == "OPENED" and st["signal_id"] == sid
    engine.on_execution_report(rep(sid, "CLOSE", position_id=3), NOW + timedelta(minutes=10))
    assert engine.smoke_state()["status"] == "COMPLETED"


def test_opened_without_close_report_recovers(engine):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    sid = engine.smoke_state()["signal_id"]
    engine.on_execution_report(rep(sid, "OPEN", position_id=3), NOW)
    engine.on_account_state(make_account(positions=[smoke_position(sid)]), NOW + timedelta(minutes=30))
    assert engine.smoke_state()["status"] == "OPENED"  # still open at broker
    engine.on_account_state(make_account(), NOW + timedelta(seconds=30))
    assert engine.smoke_state()["status"] == "OPENED"  # within grace
    engine.on_account_state(make_account(), NOW + timedelta(minutes=30))
    assert engine.smoke_state()["status"] == "COMPLETED_UNVERIFIED"


def test_ea_reject_rearms_with_cooldown_then_fails(engine, db):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    t = NOW
    for i in range(10):
        engine.on_market_data(make_market(now=t), t)
        st = engine.smoke_state()
        assert st["status"] == "SIGNAL_ISSUED", (i, st)
        engine.on_execution_report(rep(st["signal_id"], "REJECT", status="REJECTED", message="AutoTrading disabled"), t)
        engine.on_market_data(make_market(now=t + timedelta(seconds=5)), t + timedelta(seconds=5))
        if i < 9:
            assert engine.smoke_state()["status"] == "ARMED"  # cooldown: no new signal yet
        t += timedelta(seconds=61)
    assert engine.smoke_state()["status"] == "FAILED"


def test_open_failure_disarms_smoke(engine):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    sid = engine.smoke_state()["signal_id"]
    engine.on_execution_report(rep(sid, "OPEN", status="FAILED", retcode=10019, message="no money"), NOW)
    assert engine.smoke_state()["status"] == "FAILED"


def test_strategy_decisions_recorded_but_not_emitted_when_disabled(engine, db):
    engine.on_account_state(make_account(), NOW)
    closes = [1.10] * 40 + [1.09] * 4 + [1.13]
    engine.on_market_data(make_market(closes=closes), NOW)
    d = db.one("SELECT * FROM decisions ORDER BY id DESC")
    assert d["action"] in ("BUY", "SELL", "HOLD") and d["emitted"] == 0
    assert db.one("SELECT COUNT(*) n FROM signals WHERE kind='STRATEGY'")["n"] == 0
    # same bar again is not re-evaluated
    engine.on_market_data(make_market(closes=closes), NOW)
    assert db.one("SELECT COUNT(*) n FROM decisions")["n"] == 1


def test_bars_persisted_to_parquet(engine, settings):
    import pandas as pd
    engine.on_market_data(make_market(closes=[1.1 + i * 1e-4 for i in range(40)]), NOW)
    df = pd.read_parquet(settings.path(settings.app.bars_parquet_dir) / "EURUSD_M15.parquet")
    assert len(df) == 40 and df["t"].is_monotonic_increasing and (df["source"] == "mt5_bridge").all()


def test_risk_state_survives_restart(settings, tmp_path):
    """Smoke-test/risk state lives in SQLite, so a new engine instance sees it."""
    from forex_trader.execution.engine import Engine
    from forex_trader.persistence.db import Database
    path = tmp_path / "t.db"
    e1 = Engine(settings, Database(path))
    e1.arm_smoke_test(NOW)
    e2 = Engine(settings, Database(path))
    assert e2.smoke_state()["status"] == "ARMED"


def test_auto_arm_once_on_first_demo_account(engine, db):
    engine.on_account_state(make_account(), NOW)
    assert engine.smoke_state()["status"] == "ARMED"
    engine.db.set_state("smoke_test", {"status": "IDLE"})
    engine.on_account_state(make_account(), NOW)
    assert engine.smoke_state()["status"] == "IDLE"  # never re-armed automatically


def test_no_auto_arm_on_real_account(engine):
    engine.on_account_state(make_account(trade_mode="REAL"), NOW)
    assert engine.smoke_state()["status"] == "IDLE"


def test_ea_smoke_latch_reject_is_terminal(engine):
    engine.on_account_state(make_account(), NOW)
    engine.arm_smoke_test(NOW)
    engine.on_market_data(make_market(), NOW)
    sid = engine.smoke_state()["signal_id"]
    engine.on_execution_report(rep(sid, "REJECT", status="REJECTED",
                                   message="smoke test already done for this login (EA latch)"), NOW)
    assert engine.smoke_state()["status"] == "FAILED"
