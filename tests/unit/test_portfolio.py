from forex_trader.research.runner import select_live
from forex_trader.risk.portfolio import currency_exposure, portfolio_reasons
from forex_trader.strategies.library import Candidate
from forex_trader.timeutil import iso
from tests.conftest import NOW, make_account, make_market
from tests.unit.test_news_selection import UP_CROSS, sel_entry, write_selection


def test_currency_exposure_and_limits():
    assert currency_exposure([("EURUSD", "SELL"), ("GBPUSD", "SELL")], 0.25) == {"EUR": -0.25, "USD": 0.5, "GBP": -0.25}
    assert portfolio_reasons("USDJPY", "BUY", [], 0.25, 1.0, 0.5) == []
    r = portfolio_reasons("USDJPY", "BUY", [("EURUSD", "SELL"), ("GBPUSD", "SELL")], 0.25, 1.0, 0.5)
    assert r == ["USD exposure +0.75% > 0.5%"]                      # third long-USD position
    assert portfolio_reasons("USDJPY", "SELL", [("EURUSD", "SELL"), ("GBPUSD", "SELL")], 0.25, 1.0, 0.5) == []  # hedges USD
    assert "portfolio risk" in portfolio_reasons("EURUSD", "BUY", [("GBPUSD", "BUY")] * 4, 0.25, 1.0, 9)[0]


def add_closed(db, cand, rs):
    for i, r in enumerate(rs):
        db.insert("paper_trades", {"paper_id": f"{cand[:5]}{i}", "symbol": "EURUSD", "side": "BUY", "strategy": cand,
                                   "candidate": cand, "open_time": iso(NOW), "open_price": 1.1, "sl": 1.09, "tp": 1.12,
                                   "status": "CLOSED", "r_multiple": r, "updated_at": iso(NOW)})


def test_degraded_candidate_is_suspended(engine, db, settings):
    entry = sel_entry("ma_crossover", {"fast": 10, "slow": 30})
    key = Candidate(**entry["candidate"]).key
    add_closed(db, key, [-1.0, -0.9, -1.0, 0.5] * 6)                # 24 trades, mean -0.6 R vs OOS +0.1 R
    assert "degraded" in engine.paper.degradation(key, 0.1)
    assert engine.paper.degradation(key, None) is None
    write_selection(settings, {"EURUSD": [entry]})
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    assert db.one("SELECT COUNT(*) n FROM paper_trades WHERE status='OPEN'")["n"] == 0
    assert "degraded" in db.one("SELECT reason FROM decisions ORDER BY id DESC")["reason"]
    assert db.get_state(f"degraded:{key}")["reason"].startswith("degraded")
    assert engine.status()["strategies"][0]["degraded"]


def test_few_or_consistent_trades_are_not_degraded(engine, db):
    add_closed(db, "a", [-1.0] * 5)
    assert engine.paper.degradation("a", 0.1) is None              # too few trades
    add_closed(db, "b", [1.0, -1.0] * 15)
    assert engine.paper.degradation("b", 0.1) is None              # mean 0 vs 0.1: not significant


def res(tf, fam, exp, passed=False, sym="EURUSD"):
    return {"symbol": sym, "timeframe": tf, "family": fam, "passed": passed, "gate_failures": [] if passed else ["x"],
            "oos": {"expectancy_r": exp, "trades": 100}, "news_filter": None,
            "live_candidate": {"strategy": fam, "params": {"n": 1}, "exits": {}}}


def test_champion_challenger_selection():
    results = [res("H1", "a", 0.10), res("H1", "b", 0.12), res("H4", "c", 0.20), res("H4", "d", 0.30)]
    first = select_live(results, ["EURUSD"], 2)["EURUSD"]
    assert [e["family"] for e in first] == ["d", "c"] and all(e["role"] == "CHALLENGER" for e in first)
    prev = {"EURUSD": first}
    results2 = [res("H1", "a", 0.10), res("H1", "b", 0.23), res("H4", "c", 0.20), res("H4", "d", 0.30)]
    keep = select_live(results2, ["EURUSD"], 2, prev)["EURUSD"]
    assert [e["family"] for e in keep] == ["d", "c"]                # b beats c by only 0.03 R -> champion stays
    results3 = [res("H1", "a", 0.10), res("H1", "b", 0.40), res("H4", "c", 0.20), res("H4", "d", 0.30)]
    swap = select_live(results3, ["EURUSD"], 2, prev)["EURUSD"]
    assert {e["family"] for e in swap} == {"b", "d"} and {e["family"]: e["role"] for e in swap}["d"] == "CHAMPION"
    deg = Candidate(**res("H4", "d", 0)["live_candidate"]).key
    out = select_live(results, ["EURUSD"], 2, prev, {deg})["EURUSD"]
    assert "d" not in [e["family"] for e in out]                    # degraded champion is dropped
    validated = select_live(results + [res("H1", "e", 0.05, passed=True)], ["EURUSD"], 2, prev)["EURUSD"]
    assert validated[0]["family"] == "e" and validated[0]["status"] == "VALIDATED"
