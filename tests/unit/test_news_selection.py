import json
from datetime import timedelta

from forex_trader.news.calendar import entry_block_reason, exit_reason
from forex_trader.timeutil import iso
from tests.conftest import NOW, make_account, make_market


def add_event(db, minutes, currency="USD", importance=3, name="Nonfarm Payrolls", vid=1):
    db.execute("INSERT INTO calendar_events(value_id,event_id,time_utc,time_server,currency,importance,time_mode,name) "
               "VALUES(?,?,?,?,?,?,?,?)", (vid, 1, iso(NOW + timedelta(minutes=minutes)), 0, currency, importance, 0, name))


def fresh_calendar(db):
    db.set_state("calendar_recent_exported_at", iso(NOW - timedelta(minutes=5)))


def test_blackout_before_and_after_high_impact(db, settings):
    settings.news.enabled = True
    settings.news.stale_after_minutes = 600
    fresh_calendar(db)
    add_event(db, 20)
    assert "Nonfarm" in entry_block_reason(db, "EURUSD", NOW, settings.news)
    assert entry_block_reason(db, "EURUSD", NOW + timedelta(minutes=60), settings.news) is None
    assert "Nonfarm" in entry_block_reason(db, "EURUSD", NOW + timedelta(minutes=45), settings.news)  # 25 min after
    assert entry_block_reason(db, "GBPJPY", NOW, settings.news) is None   # other currencies


def test_moderate_events_do_not_block_and_stale_calendar_blocks(db, settings):
    settings.news.enabled = True
    add_event(db, 10, importance=2)
    assert "stale" in entry_block_reason(db, "EURUSD", NOW, settings.news)
    fresh_calendar(db)
    assert entry_block_reason(db, "EURUSD", NOW, settings.news) is None


def test_exit_reason_window(db, settings):
    settings.news.enabled = True
    add_event(db, 10, currency="EUR", name="ECB Rate Decision")
    assert "ECB" in exit_reason(db, "EURUSD", NOW, settings.news)
    assert exit_reason(db, "EURUSD", NOW - timedelta(minutes=30), settings.news) is None


UP_CROSS = [1.1] * 257 + [1.09] * 2 + [1.15]   # >= MIN_LIVE_BARS


def write_selection(settings, entries):
    with open(settings.paper.selection_file, "w") as f:
        json.dump({"symbols": entries}, f)


def sel_entry(strategy, params, tf="M15", news_exit=False, status="CANDIDATE_NOT_VALIDATED"):
    return {"timeframe": tf, "status": status, "news_exit": news_exit,
            "candidate": {"strategy": strategy, "params": params, "exits": {"sl_atr": 1.5, "tp_atr": 3.0, "opposite_exit": True}},
            "oos": {"expectancy_r": 0.1, "trades": 100}, "gate_failures": ["x"]}


def test_selected_candidates_trade_independently_on_paper(engine, db, settings):
    write_selection(settings, {"EURUSD": [sel_entry("ma_crossover", {"fast": 10, "slow": 30}),
                                          sel_entry("ma_crossover", {"fast": 5, "slow": 20}),
                                          sel_entry("ma_crossover", {"fast": 10, "slow": 30}, tf="H1")]})
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    rows = db.query("SELECT candidate, timeframe, sl_points FROM paper_trades")
    assert len(rows) >= 1 and all(r["timeframe"] == "M15" for r in rows)   # H1 candidate not evaluated on M15 bars
    assert all(r["sl_points"] > 0 for r in rows)                             # ATR-based stop
    assert db.one("SELECT COUNT(*) n FROM signals WHERE kind='STRATEGY'")["n"] == 0
    engine.on_market_data(make_market(now=NOW + timedelta(seconds=1), closes=UP_CROSS[:100]), NOW + timedelta(seconds=1))
    assert "insufficient bars" in db.one("SELECT reason FROM decisions ORDER BY id DESC")["reason"]
    st = engine.status()
    assert len(st["strategies"]) == 3 and "paper" in st["strategies"][0]


def test_news_blackout_blocks_paper_entry(engine, db, settings):
    settings.news.enabled = True
    fresh_calendar(db)
    add_event(db, 10)
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 0
    assert "news blackout" in db.one("SELECT reason FROM decisions ORDER BY id DESC")["reason"]


def test_news_exit_only_for_candidates_that_benefit(engine, db, settings):
    write_selection(settings, {"EURUSD": [sel_entry("ma_crossover", {"fast": 10, "slow": 30}, news_exit=False)]})
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    assert db.one("SELECT status FROM paper_trades")["status"] == "OPEN"
    settings.news.enabled = True
    fresh_calendar(db)
    add_event(db, 30, currency="EUR")
    engine.on_market_data(make_market(now=NOW + timedelta(minutes=20)), NOW + timedelta(minutes=20))
    assert db.one("SELECT status FROM paper_trades")["status"] == "OPEN"
    write_selection(settings, {"EURUSD": [sel_entry("ma_crossover", {"fast": 10, "slow": 30}, news_exit=True)]})
    import os, time
    os.utime(settings.paper.selection_file, (time.time() + 5, time.time() + 5))
    engine.on_market_data(make_market(now=NOW + timedelta(minutes=21)), NOW + timedelta(minutes=21))
    t = db.one("SELECT status, exit_reason, exit_detail FROM paper_trades")
    assert t["status"] == "CLOSED" and t["exit_reason"] == "NEWS" and "EUR" in t["exit_detail"]


def test_failing_research_is_not_relaunched_in_a_loop(db, settings):
    from forex_trader.api.server import _research_due
    from forex_trader.timeutil import utcnow
    assert _research_due(settings, db, 24)                      # never run, no selection
    db.set_state("research_started_at", iso(utcnow()))
    assert not _research_due(settings, db, 24)                  # started (and e.g. failed) recently -> wait
    db.set_state("research_started_at", iso(utcnow() - timedelta(hours=25)))
    assert _research_due(settings, db, 24)


def test_bar_already_decided_is_not_reevaluated_after_restart(engine, db, settings):
    from tests.conftest import Engine
    write_selection(settings, {"EURUSD": [sel_entry("ma_crossover", {"fast": 10, "slow": 30})]})
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    db.execute("UPDATE paper_trades SET status='CLOSED'")
    restarted = Engine(settings, db)
    restarted.on_account_state(make_account(), NOW)
    same_bars = make_market(closes=UP_CROSS).model_copy(update={"tick_time": iso(NOW + timedelta(seconds=5))})
    restarted.on_market_data(same_bars, NOW + timedelta(seconds=5))
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 1
