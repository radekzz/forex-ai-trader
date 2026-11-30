import numpy as np
import pandas as pd

from forex_trader.research.pooled import pooled_results
from forex_trader.research.runner import windows
from forex_trader.strategies.library import EXITS, candidate_grid, max_hold_bars, tsmom


def test_tsmom_flips_with_the_sign_of_the_n_bar_return():
    c = np.r_[np.linspace(1.0, 1.1, 50), np.linspace(1.1, 0.9, 50)]
    sig = tsmom(pd.DataFrame({"close": c}), n=10)
    assert sig[11:50].sum() == 0 and (sig == -1).sum() == 1 and np.argmax(sig == -1) > 50


def test_trend_exit_has_a_longer_time_stop():
    trend = next(e for e in EXITS if e.get("max_hold_mult"))
    assert max_hold_bars("H4", trend) == 4 * max_hold_bars("H4", {}) == 120


def fake_out(symbol, edge_key, t0, end):
    """Every candidate trades weekly; `edge_key` wins (+1 R) and everything else loses (-0.2 R)."""
    times = pd.date_range(t0, end, freq="7D", tz="UTC")
    trades = {}
    for c in candidate_grid():
        r = 1.0 if c.key == edge_key else -0.2
        df = pd.DataFrame({"entry_time": times, "exit_time": times + pd.Timedelta(hours=4), "r": r})
        trades[c.key] = {"base": df, "stress": df.assign(r=df["r"] - 0.05), "news": None}
    return {"symbol": symbol, "timeframe": "H4", "t0": pd.Timestamp(t0, tz="UTC"), "dev_end": pd.Timestamp(end, tz="UTC"),
            "trades": trades}


def test_pooled_walk_forward_picks_one_parameter_set_for_all_symbols():
    edge = next(c.key for c in candidate_grid() if c.strategy == "tsmom")
    outs = [fake_out(s, edge, "2016-01-01", "2021-01-01") for s in ("EURUSD", "GBPUSD", "USDJPY")]
    cfg = {"walk_forward": {"train_months": 24, "test_months": 6, "min_train_trades": 30}, "risk_percent": 0.25}
    res = {r["family"]: r for r in pooled_results(outs, cfg, windows)}
    auto = res["AUTO@pooled"]
    assert auto["dataset"] == "POOLED_H4" and auto["symbols"] == ["EURUSD", "GBPUSD", "USDJPY"]
    assert all(w["candidate"] == edge for w in auto["windows"])
    n_test_weeks = sum(1 for _ in pd.date_range("2018-01-01", "2021-01-01", freq="7D")) - 1
    assert auto["oos"]["trades"] >= 3 * (n_test_weeks - 2) and auto["oos"]["expectancy_r"] == 1.0
    assert res["ma_crossover@pooled"]["oos"]["trades"] == 0        # no family member has a positive in-sample mean
    assert auto["baseline_ma_expectancy_r"] is None


def test_same_candidate_from_pooled_and_per_symbol_takes_one_slot():
    from forex_trader.research.runner import select_live
    lc = {"strategy": "tsmom", "params": {"n": 60}, "exits": {}}
    base = {"timeframe": "D1", "passed": False, "gate_failures": ["x"], "news_filter": None, "live_candidate": lc}
    results = [{**base, "symbol": "EURUSD", "family": "tsmom", "oos": {"expectancy_r": 0.2, "trades": 100}},
               {**base, "symbol": "ALL", "symbols": ["EURUSD", "GBPUSD"], "family": "tsmom@pooled",
                "oos": {"expectancy_r": 0.1, "trades": 300}}]
    sel = select_live(results, ["EURUSD", "GBPUSD", "USDJPY"], 3)
    assert len(sel["EURUSD"]) == 1 and sel["GBPUSD"][0]["family"] == "tsmom@pooled" and sel["USDJPY"] == []


def test_too_short_dataset_is_skipped_not_fatal(tmp_path):
    from forex_trader.research.runner import research_dataset
    t = pd.date_range("2024-01-01", periods=200, freq="1D", tz="UTC")
    df = pd.DataFrame({"time": t, "open": 1.1, "high": 1.11, "low": 1.09, "close": 1.1, "spread_points": 5,
                       "symbol": "AUDUSD", "timeframe": "D1"})
    f = tmp_path / "AUDUSD_D1.parquet"
    df.to_parquet(f)
    out = research_dataset(str(f), {"holdout_months": 12}, None)
    assert out["results"] == [] and "skipped" in out and out["trades"] is None


def test_timeframe_coverage_adds_only_positive_non_degraded_candidates():
    from forex_trader.research.runner import select_live
    from forex_trader.strategies.library import Candidate
    mk = lambda tf, fam, exp, n=1: {"symbol": "EURUSD", "timeframe": tf, "family": fam, "passed": False,
                                     "gate_failures": ["x"], "news_filter": None,
                                     "oos": {"expectancy_r": exp, "trades": 100},
                                     "live_candidate": {"strategy": fam, "params": {"n": n}, "exits": {}}}
    results = [mk("D1", "a", 0.3), mk("D1", "b", 0.2), mk("H4", "c", 0.1), mk("M15", "d", 0.05),
               mk("M15", "e", 0.04), mk("H1", "f", -0.01)]
    degraded = {Candidate(**results[3]["live_candidate"]).key}
    sel = select_live(results, ["EURUSD"], 3, None, degraded, 0.05, ["M15", "H1"])["EURUSD"]
    fams = [e["family"] for e in sel]
    assert fams[:3] == ["a", "b", "c"] and "e" in fams and "d" not in fams and "f" not in fams and len(fams) == 4
