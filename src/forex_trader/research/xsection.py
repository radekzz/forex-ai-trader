"""Cross-sectional momentum (research only): rank all pairs of a timeframe by volatility-adjusted n-bar return at
every rebalance; BUY the top k, SELL the bottom k, hold for `hold` bars (time stop), wide ATR stop as protection.

Each pair is still backtested by the shared bar backtester (same costs, fills and exits as every other candidate).
A variant (n, hold, k) is chosen per walk-forward window on the purged in-sample trades of all pairs together and
judged on the following test window. Not modelled: swap/carry (multi-week holds -> material; covered only by the
2x-cost stress test). The time stop counts each pair's own bars while rebalancing runs on the common index, so
with session/holiday differences an exit can drift a bar from the rebalance grid (no look-ahead). Not tradable live yet: it needs all pairs streamed, so `live_candidate` is None.
"""
from __future__ import annotations

import itertools

import numpy as np
import pandas as pd

from forex_trader.backtesting.engine import Costs, point_size, run_backtest
from forex_trader.backtesting.metrics import curve, summarize
from forex_trader.research.pooled import _cat, _in
from forex_trader.timeutil import iso

GRID = {"n": [20, 60, 120], "hold": [5, 20], "k": [2, 3]}
EXITS = {"sl_atr": 3.0, "tp_atr": 9.0}


def scores(closes: pd.DataFrame, n: int) -> pd.DataFrame:
    """Volatility-adjusted momentum per pair (columns), causal: row t uses closes up to t."""
    lr = np.log(closes).diff()
    vol = lr.rolling(100, min_periods=100).std() * np.sqrt(n)
    return (np.log(closes) - np.log(closes.shift(n))) / vol


def signals(closes: pd.DataFrame, n: int, hold: int, k: int, start: int = 0) -> pd.DataFrame:
    """+1 / -1 / 0 per pair at every `hold`-th bar from `start`; pairs with undefined scores are not ranked."""
    sc = scores(closes, n)
    out = pd.DataFrame(0, index=closes.index, columns=closes.columns, dtype=np.int8)
    for t in range(start, len(closes), hold):
        row = sc.iloc[t].dropna()
        if len(row) < 2 * k:
            continue
        order = row.sort_values()
        out.iloc[t, [closes.columns.get_loc(c) for c in order.index[-k:]]] = 1
        out.iloc[t, [closes.columns.get_loc(c) for c in order.index[:k]]] = -1
    return out


def xsection_results(frames: dict[str, pd.DataFrame], tf: str, cfg: dict, windows_fn) -> list[dict]:
    """`frames`: symbol -> development-period OHLC (holdout already removed). Returns one result per timeframe."""
    if len(frames) < 6:
        return []
    # a pair whose history is much shorter than the others would shrink the common (inner-joined) index: drop it
    med = float(np.median([len(f) for f in frames.values()]))
    frames = {sym: f for sym, f in frames.items() if len(f) >= 0.8 * med}
    if len(frames) < 6:
        return []
    closes = pd.concat({s: f.set_index("time")["close"] for s, f in frames.items()}, axis=1, join="inner").dropna()
    if len(closes) <= 130 + max(GRID["hold"]) + 50:
        return []
    variants = [dict(zip(GRID, v)) for v in itertools.product(*GRID.values())]
    trades: dict[str, dict[str, dict[str, pd.DataFrame]]] = {}
    for v in variants:
        key = f"xsmom(n={v['n']},hold={v['hold']},k={v['k']})"
        sig = signals(closes, v["n"], v["hold"], v["k"], start=130)
        trades[key] = {}
        for sym, f in frames.items():
            s = sig[sym].reindex(f["time"]).fillna(0).to_numpy(np.int8)   # bars missing in the common index: no signal
            costs = Costs(**cfg["costs"].get(sym, cfg["costs"]["default"]))
            kw = dict(point=point_size(sym), sl_atr=EXITS["sl_atr"], tp_atr=EXITS["tp_atr"], max_hold_bars=v["hold"])
            trades[key][sym] = {"base": run_backtest(f, s, costs=costs, **kw)[["entry_time", "exit_time", "r"]],
                                "stress": run_backtest(f, s, costs=costs.scaled(cfg["stress_cost_multiplier"]),
                                                       **kw)[["entry_time", "exit_time", "r"]]}
    start, end = closes.index[130], closes.index[-1]
    wins = windows_fn(start, end, cfg["walk_forward"]["train_months"], cfg["walk_forward"]["test_months"])
    if not wins:
        return []
    oos, oos_s, chosen = [], [], []
    for a, b, z in wins:
        best, best_exp = None, 0.0
        for key, per in trades.items():
            ins = _cat([_in(t["base"], a, b, purge=True) for t in per.values()])
            if len(ins) >= cfg["walk_forward"]["min_train_trades"] and ins["r"].mean() > best_exp:
                best, best_exp = key, ins["r"].mean()
        chosen.append({"train": [iso(a), iso(b)], "test": [iso(b), iso(z)], "candidate": best or "NO_TRADE",
                       "train_expectancy_r": round(best_exp, 4)})
        if best:
            oos += [_in(t["base"], b, z) for t in trades[best].values()]
            oos_s += [_in(t["stress"], b, z) for t in trades[best].values()]
    years = (wins[-1][2] - wins[0][1]).days / 365.25
    return [{"dataset": f"XSEC_{tf}", "symbol": "ALL", "symbols": sorted(frames), "timeframe": tf, "family": "xsmom",
             "windows": chosen, "oos": summarize(_cat(oos), cfg["risk_percent"], years), "oos_curve": curve(_cat(oos)),
             "stress": summarize(_cat(oos_s), cfg["risk_percent"], years), "news_filter": None,
             "live_candidate": None, "variants_tested": len(variants),
             "trial_rows": [{"dataset": f"XSEC_{tf}", "candidate": key, "strategy": "xsmom",
                             **{f"dev_{m}": v for m, v in summarize(_cat([t["base"] for t in per.values()]),
                                                                    cfg["risk_percent"], None).items()
                                if m in ("trades", "expectancy_r", "profit_factor", "max_dd_percent")}}
                            for key, per in trades.items()]}]
