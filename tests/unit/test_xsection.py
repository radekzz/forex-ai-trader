import numpy as np
import pandas as pd

from forex_trader.research.runner import windows
from forex_trader.research.xsection import signals, xsection_results


def closes(n=400, seed=3):
    rng = np.random.default_rng(seed)
    t = pd.date_range("2010-01-01", periods=n, freq="1D", tz="UTC")
    drift = np.array([0.002, 0.001, 0.0, 0.0, -0.001, -0.002])
    data = np.exp(np.cumsum(drift + rng.normal(0, 0.003, (n, 6)), axis=0))
    return pd.DataFrame(data, index=t, columns=["A", "B", "C", "D", "E", "F"])


def test_ranks_strongest_long_weakest_short_only_on_rebalance_bars():
    sig = signals(closes(), n=60, hold=20, k=2, start=200)
    rebal = sig.iloc[200::20]
    assert (rebal["A"] == 1).all() and (rebal["F"] == -1).all()
    assert (sig.iloc[201:220] == 0).all().all() and (rebal.sum(axis=1) == 0).all()


def test_signals_are_causal():
    c = closes()
    full, cut = signals(c, 20, 5, 2, start=130), signals(c.iloc[:300], 20, 5, 2, start=130)
    assert (full.iloc[:300] == cut).all().all()


def test_walk_forward_result_shape():
    c = closes(n=1400)
    frames = {s: pd.DataFrame({"time": c.index, "open": c[s].shift(1).fillna(c[s].iloc[0]), "high": c[s] * 1.002,
                               "low": c[s] * 0.998, "close": c[s], "spread_points": 5}) for s in c.columns}
    cfg = {"costs": {"default": {"min_spread_points": 5, "slippage_points": 1, "commission_points": 0}},
           "stress_cost_multiplier": 2, "risk_percent": 0.25,
           "walk_forward": {"train_months": 24, "test_months": 6, "min_train_trades": 30}}
    r = xsection_results(frames, "D1", cfg, windows)[0]
    assert r["dataset"] == "XSEC_D1" and r["live_candidate"] is None and r["variants_tested"] == 12
    assert len(r["trial_rows"]) == 12 and r["oos"]["trades"] > 0


def test_short_history_pair_is_dropped_and_too_little_data_returns_nothing():
    c = closes(n=1400)
    mk = lambda s, cc: pd.DataFrame({"time": cc.index, "open": cc[s], "high": cc[s] * 1.002, "low": cc[s] * 0.998,
                                     "close": cc[s], "spread_points": 5})
    cfg = {"costs": {"default": {"min_spread_points": 5, "slippage_points": 1, "commission_points": 0}},
           "stress_cost_multiplier": 2, "risk_percent": 0.25,
           "walk_forward": {"train_months": 24, "test_months": 6, "min_train_trades": 30}}
    frames = {s: mk(s, c) for s in c.columns}
    frames["G"] = mk("A", c.iloc[-100:]).assign()                       # a 7th pair with very short history
    r = xsection_results(frames, "D1", cfg, windows)[0]
    assert "G" not in r["symbols"] and len(r["symbols"]) == 6
    tiny = {s: mk(s, c.iloc[:200]) for s in c.columns}
    assert xsection_results(tiny, "D1", cfg, windows) == []
