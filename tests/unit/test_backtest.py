import numpy as np
import pandas as pd

from forex_trader.backtesting.engine import Costs, run_backtest
from forex_trader.backtesting.metrics import max_drawdown_percent, summarize
from forex_trader.research.runner import gate, windows
from forex_trader.strategies.library import STRATEGIES, candidate_grid

ZERO = Costs(0, 0, 0)


def frame(rows):
    t = pd.date_range("2026-01-05", periods=len(rows), freq="15min", tz="UTC")
    o, h, l, c = zip(*rows)
    return pd.DataFrame({"time": t, "open": o, "high": h, "low": l, "close": c, "spread_points": 0})


def flat(n, px=1.1):
    return [(px, px + 0.0001, px - 0.0001, px)] * n


def test_entry_at_next_open_and_take_profit():
    df = frame(flat(3) + [(1.1010, 1.1030, 1.1005, 1.1020), (1.1020, 1.1300, 1.1010, 1.1200)])
    sig = np.zeros(len(df), np.int8); sig[2] = 1
    tr = run_backtest(df, sig, point=1e-5, costs=ZERO, sl_points=100, tp_points=200)
    assert len(tr) == 1 and tr.entry[0] == 1.1010 and tr.reason[0] == "TP"
    assert abs(tr.exit[0] - 1.1030) < 1e-12 and abs(tr.r[0] - 2.0) < 1e-9


def test_both_levels_in_one_bar_is_a_loss():
    df = frame(flat(3) + [(1.1, 1.2, 1.0, 1.1)])
    sig = np.zeros(len(df), np.int8); sig[2] = 1
    tr = run_backtest(df, sig, point=1e-5, costs=ZERO, sl_points=100, tp_points=100)
    assert tr.reason[0] == "SL" and abs(tr.r[0] + 1.0) < 1e-9


def test_gap_through_stop_fills_at_open():
    df = frame(flat(3) + [(1.1, 1.1001, 1.0999, 1.1), (1.0950, 1.0960, 1.0940, 1.0950)])
    sig = np.zeros(len(df), np.int8); sig[2] = 1
    tr = run_backtest(df, sig, point=1e-5, costs=ZERO, sl_points=100, tp_points=100)
    assert tr.reason[0] == "SL" and abs(tr.exit[0] - 1.0950) < 1e-12 and tr.r[0] < -1


def test_costs_reduce_result_and_sell_pays_spread():
    # market exit (time stop) on unchanged prices: free = 0 R, with costs the SELL pays spread + slippage
    df = frame(flat(6))
    sig = np.zeros(len(df), np.int8); sig[2] = -1
    free = run_backtest(df, sig, point=1e-5, costs=ZERO, sl_points=100, tp_points=100, max_hold_bars=2)
    paid = run_backtest(df, sig, point=1e-5, costs=Costs(10, 2, 0), sl_points=100, tp_points=100, max_hold_bars=2)
    assert free.reason[0] == "MAX_HOLD" and abs(free.r[0]) < 1e-9
    assert abs(paid.r[0] - (-(10 + 2 + 2) / 100)) < 1e-9   # spread + entry and exit slippage


def test_blackout_blocks_entry_and_pre_event_closes():
    df = frame(flat(6))
    sig = np.zeros(len(df), np.int8); sig[1] = 1
    bl = np.zeros(len(df), bool); bl[1] = True
    assert run_backtest(df, sig, point=1e-5, costs=ZERO, sl_points=100, tp_points=100, blackout=bl).empty
    pre = np.zeros(len(df), bool); pre[3] = True
    tr = run_backtest(df, sig, point=1e-5, costs=ZERO, sl_points=100, tp_points=100, pre_event=pre)
    assert tr.reason[0] == "NEWS"


def test_strategies_are_causal():
    rng = np.random.default_rng(1)
    c = 1.1 + np.cumsum(rng.normal(0, 0.0005, 600))
    df = pd.DataFrame({"open": c, "high": c + 0.0003, "low": c - 0.0003, "close": c})
    for name, (fn, grid) in STRATEGIES.items():
        params = {k: v[0] for k, v in grid.items()}
        full = fn(df, **params)
        cut = fn(df.iloc[:400].copy(), **params)
        assert (full[:400] == cut).all(), name   # future bars never change past signals


def test_grid_and_windows():
    assert len({c.key for c in candidate_grid()}) == len(candidate_grid()) > 20
    w = windows(pd.Timestamp("2022-01-01", tz="UTC"), pd.Timestamp("2025-01-01", tz="UTC"), 24, 6)
    assert len(w) == 2 and w[0][1] == w[0][2] - pd.DateOffset(months=6) and w[1][0] == w[0][0] + pd.DateOffset(months=6)


def test_metrics_and_gate():
    assert round(max_drawdown_percent(np.array([1, -1, -1, 2]), 1.0), 3) == round((1.01 - 1.01 * 0.99 * 0.99) / 1.01 * 100, 3)
    trades = pd.DataFrame({"r": [1.5, -1.0] * 200})
    m = summarize(trades, 0.25, 2.0)
    assert m["trades"] == 400 and m["profit_factor"] == 1.5 and m["expectancy_r"] == 0.25
    cfg = {"stress_cost_multiplier": 2, "validation": {
        "require_positive_net_expectancy": True, "require_positive_out_of_sample_return": True,
        "require_stress_testing": True, "require_baseline_comparison": True, "min_profit_factor": 1.2,
        "max_drawdown_percent": 5.0, "min_trade_count_target": 300, "require_statistical_uncertainty_report": True}}
    assert gate(m, m, 0.0, cfg) == []
    bad = summarize(pd.DataFrame({"r": [1.0, -1.0] * 50}), 0.25, 1.0)
    fails = gate(bad, bad, 0.0, cfg)
    assert any("PF" in f for f in fails) and any("OOS trades" in f for f in fails)
