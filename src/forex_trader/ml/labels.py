"""Triple-barrier labels with exactly the execution rules of backtesting.engine.run_backtest.

For a decision at the close of bar i: entry at the open of bar i+1 (BUY at ask incl. spread + slippage),
SL/TP at sl_atr/tp_atr x ATR(14) of bar i, SL first when both are inside one bar, gapped stops fill at the open,
time exit at the close of the max_hold-th bar. Returns the net result in R for a long and a short trade and the
index of the exit bar (used to purge training rows whose outcome overlaps the test period).
Rows whose outcome is not known within the data are NaN.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from forex_trader.backtesting.engine import Costs
from forex_trader.features.indicators import atr


def triple_barrier(df: pd.DataFrame, *, point: float, costs: Costs, sl_atr: float, tp_atr: float,
                   max_hold: int) -> pd.DataFrame:
    o, h, l, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    n = len(df)
    spr = np.maximum(df["spread_points"].to_numpy(float), costs.min_spread_points) * point
    slip, comm = costs.slippage_points * point, costs.commission_points * point
    a = atr(df, 14).to_numpy(float)
    idx = np.arange(n)
    e = idx + 1
    ok = (e + max_hold - 1 < n) & np.isfinite(a) & (a > 0)
    ec = np.minimum(e, n - 1)
    d_sl, d_tp = sl_atr * a, tp_atr * a
    out = {}
    for side in (1, -1):
        entry = o[ec] + spr[ec] + slip if side == 1 else o[ec] - slip
        sl, tp = entry - side * d_sl, entry + side * d_tp
        px = np.full(n, np.nan)
        ex = np.full(n, -1)
        open_ = ok.copy()
        for k in range(max_hold):
            j = np.minimum(e + k, n - 1)
            if side == 1:
                hit_sl = open_ & (l[j] <= sl)
                fill_sl = (np.minimum(o[j], sl) if k else sl) - slip
                hit_tp = open_ & ~hit_sl & (h[j] >= tp)
            else:
                hit_sl = open_ & (h[j] + spr[j] >= sl)
                fill_sl = (np.maximum(o[j] + spr[j], sl) if k else sl) + slip
                hit_tp = open_ & ~hit_sl & (l[j] + spr[j] <= tp)
            px = np.where(hit_sl, fill_sl, px)
            px = np.where(hit_tp, tp, px)
            ex = np.where(hit_sl | hit_tp, j, ex)
            open_ &= ~(hit_sl | hit_tp)
            if k == max_hold - 1:   # time exit at the close (market exit pays slippage)
                mkt = c[j] - slip if side == 1 else c[j] + spr[j] + slip
                px = np.where(open_, mkt, px)
                ex = np.where(open_, j, ex)
        r = (side * (px - entry) - comm) / d_sl
        out["r_long" if side == 1 else "r_short"] = np.where(ok, r, np.nan)
        out["exit_long" if side == 1 else "exit_short"] = np.where(ok, ex, -1)
    res = pd.DataFrame(out, index=df.index)
    res["exit_idx"] = np.maximum(res["exit_long"], res["exit_short"])
    return res
