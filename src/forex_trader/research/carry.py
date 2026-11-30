"""FX carry (research): hold the higher-yielding currency against the lower-yielding one.

Rates: official central-bank policy rates (BIS WS_CBPOL, market_data/rates.py), each value used only from the day
after it is published. Every `hold` D1 bars each pair with |rate differential| >= `thr` is held in the direction that
earns the differential. Trades use the shared bar backtester (spread, slippage, gaps, 3 ATR protective stop, time
stop = hold); on top, the overnight interest is accrued: side * differential minus a broker swap markup (% p.a.),
for the calendar days held. The swap markup and all costs are doubled in the stress test.
Approximations: the accrual uses the differential known at the decision bar for the whole holding period (rate
changes during a trade are ignored - stale, not future data) and the days between entry and exit bar opens
(about one day of carry short per trade).
"""
from __future__ import annotations

import itertools

import numpy as np
import pandas as pd

from forex_trader.backtesting.engine import Costs, point_size, run_backtest
from forex_trader.backtesting.metrics import curve, summarize
from forex_trader.features.indicators import atr
from forex_trader.market_data.rates import rates_on
from forex_trader.research.pooled import _cat, _in
from forex_trader.timeutil import iso

GRID = {"thr": [0.5, 1.0, 2.0], "hold": [21, 63]}
SL_ATR, TP_ATR = 3.0, 20.0


def carry_trades(f: pd.DataFrame, sym: str, rates: pd.DataFrame, thr: float, hold: int, costs: Costs,
                 markup: float, with_carry: bool = True) -> pd.DataFrame:
    diff = rates_on(rates, f["time"], sym[:3]) - rates_on(rates, f["time"], sym[3:6])
    sig = np.zeros(len(f), np.int8)
    for t in range(0, len(f), hold):
        if np.isfinite(diff[t]) and abs(diff[t]) >= thr:
            sig[t] = 1 if diff[t] > 0 else -1
    tr = run_backtest(f, sig, point=point_size(sym), costs=costs, sl_atr=SL_ATR, tp_atr=TP_ATR, max_hold_bars=hold)
    if tr.empty or not with_carry:
        return tr[["entry_time", "exit_time", "r"]] if len(tr) else tr
    a = atr(f, 14).to_numpy(float)
    times = f["time"].to_numpy()
    e = np.searchsorted(times, tr["entry_time"].to_numpy())          # entry bar; decision bar = e - 1
    side = np.where(tr["side"].to_numpy() == "BUY", 1.0, -1.0)
    days = (pd.to_datetime(tr["exit_time"]) - pd.to_datetime(tr["entry_time"])).dt.total_seconds().to_numpy() / 86400
    carry_pct = side * diff[e - 1] - markup                            # % p.a. earned (or paid) on the notional
    risk = SL_ATR * a[e - 1]
    tr = tr.copy()
    tr["r"] = tr["r"] + carry_pct / 100 * days / 365 * tr["entry"].to_numpy() / risk
    return tr[["entry_time", "exit_time", "r"]]


def carry_results(frames: dict[str, pd.DataFrame], rates: pd.DataFrame, cfg: dict, windows_fn,
                  markup: float = 1.0) -> list[dict]:
    if len(frames) < 3 or rates is None or rates.empty:
        return []
    variants = [dict(zip(GRID, v)) for v in itertools.product(*GRID.values())]
    trades = {}
    for v in variants:
        key = f"carry(thr={v['thr']},hold={v['hold']})"
        trades[key] = {}
        for sym, f in frames.items():
            costs = Costs(**cfg["costs"].get(sym, cfg["costs"]["default"]))
            k = cfg["stress_cost_multiplier"]
            trades[key][sym] = {
                "base": carry_trades(f, sym, rates, v["thr"], v["hold"], costs, markup),
                "stress": carry_trades(f, sym, rates, v["thr"], v["hold"], costs.scaled(k), markup * k),
                "spot": carry_trades(f, sym, rates, v["thr"], v["hold"], costs, markup, with_carry=False)}
    start = max(f["time"].iloc[100] for f in frames.values())
    end = min(f["time"].iloc[-1] for f in frames.values())
    wins = windows_fn(start, end, cfg["walk_forward"]["train_months"], cfg["walk_forward"]["test_months"])
    if not wins:
        return []
    oos, oos_s, oos_spot, chosen = [], [], [], []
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
            oos_spot += [_in(t["spot"], b, z) for t in trades[best].values()]
    years = (wins[-1][2] - wins[0][1]).days / 365.25
    return [{"dataset": "CARRY_D1", "symbol": "ALL", "symbols": sorted(frames), "timeframe": "D1", "family": "carry",
             "windows": chosen, "oos": summarize(_cat(oos), cfg["risk_percent"], years),
             "stress": summarize(_cat(oos_s), cfg["risk_percent"], years),
             "spot_only": summarize(_cat(oos_spot), cfg["risk_percent"], years), "news_filter": None,
             "oos_curve": curve(_cat(oos)), "live_candidate": None, "variants_tested": len(variants),
             "swap_markup_pct": markup}]
