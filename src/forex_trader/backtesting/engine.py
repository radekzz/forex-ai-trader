"""Bar-based, event-driven backtester with conservative execution assumptions.

- Signal at the close of bar i -> entry at the open of bar i+1 (the first price available after the decision).
- Bars are bid OHLC. BUY enters at ask = open + spread, exits on bid. SELL enters on bid, exits at ask = bid + spread.
- Spread per bar = max(broker bar spread, configured minimum spread). MT5 bar spread is the bar's minimum,
  so a realistic floor is configured per symbol. Slippage is applied to entries and stop exits.
- If SL and TP are both inside one bar, the SL is assumed first. A stop gapped through at the bar open
  fills at the open. A TP fills at the TP level, never better.
- At most one position. Signals while a position is open are ignored, except as an exit
  when `opposite_exit` is set.
- Optional news arrays: `blackout[i]` blocks an entry decided at bar i, `pre_event[i]` closes an open
  position at the close of bar i (a high-impact event is due before the next bar ends).
- Market exits (time stop, opposite signal, news, end of data) fill at the bar close with slippage.
- Optional trade management (evaluated only at bar closes, so a stop is never moved by prices inside the bar
  that is being checked): `be_at_r` moves the stop to the entry price once the bar's best price has reached
  be_at_r x the initial risk; `trail_atr` trails the stop trail_atr x ATR(signal bar) behind the best price once
  it has reached `trail_after_r` x the initial risk. A moved stop only ever tightens and applies from the next bar.
  A moved stop that is already beyond the bar close is filled at the next bar open (gap rule), where a broker would
  reject the modification and the EA would close at market - close to the same price except over weekend gaps.
  STOP_MOVED marks an exit at a moved stop; it can still be a loss (trail below the entry).
- Not modelled: swap, partial fills, requotes. Stress tests double the costs instead.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from forex_trader.features.indicators import atr


@dataclass(frozen=True)
class Costs:
    min_spread_points: float = 5.0
    slippage_points: float = 1.0
    commission_points: float = 0.0       # round-turn commission expressed in points

    def scaled(self, k: float) -> "Costs":
        return Costs(self.min_spread_points * k, self.slippage_points * k, self.commission_points * k)


def point_size(symbol: str) -> float:
    return 0.001 if "JPY" in symbol.upper() else 0.00001


def run_backtest(df: pd.DataFrame, signals: np.ndarray, *, point: float, costs: Costs,
                 sl_atr: float | None = None, tp_atr: float | None = None,
                 sl_points: float | None = None, tp_points: float | None = None,
                 max_hold_bars: int = 0, opposite_exit: bool = False,
                 blackout: np.ndarray | None = None, pre_event: np.ndarray | None = None,
                 be_at_r: float | None = None, trail_atr: float | None = None,
                 trail_after_r: float = 1.0) -> pd.DataFrame:
    """Returns one row per closed trade (R = net result / initial stop distance)."""
    o, h, l, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    t = df["time"].to_numpy()
    spr = np.maximum(df["spread_points"].to_numpy(float), costs.min_spread_points) * point
    slip, comm = costs.slippage_points * point, costs.commission_points * point
    a = atr(df, 14).to_numpy(float)
    n = len(df)
    trades = []
    side = 0
    e = entry = sl = tp = risk = trail = 0.0
    e = 0
    sl0 = 0.0

    def close(i: int, px: float, why: str) -> None:
        nonlocal side
        pnl = side * (px - entry) - comm
        if why == "SL" and sl != sl0:
            why = "STOP_MOVED"
        trades.append((t[e], t[i], "BUY" if side == 1 else "SELL", entry, px, why, pnl / point, pnl / risk, i - e + 1))
        side = 0

    for i in range(n):
        if side:
            s = spr[i]
            if side == 1:
                if l[i] <= sl:
                    close(i, (min(o[i], sl) if i > e else sl) - slip, "SL")
                elif h[i] >= tp:
                    close(i, tp, "TP")
            else:
                if h[i] + s >= sl:
                    close(i, (max(o[i] + s, sl) if i > e else sl) + slip, "SL")
                elif l[i] + s <= tp:
                    close(i, tp, "TP")
            if side:
                mkt = c[i] - slip if side == 1 else c[i] + s + slip
                if max_hold_bars and i - e + 1 >= max_hold_bars:
                    close(i, mkt, "MAX_HOLD")
                elif opposite_exit and signals[i] == -side:
                    close(i, mkt, "OPPOSITE")
                elif pre_event is not None and pre_event[i]:
                    close(i, mkt, "NEWS")
            if side and (be_at_r is not None or trail_atr is not None):   # tighten the stop for the next bar
                best = h[i] if side == 1 else l[i] + s                     # best exit price seen (bid / ask)
                gain = side * (best - entry)
                prop = [sl]
                if be_at_r is not None and gain >= be_at_r * risk:
                    prop.append(entry)
                if trail_atr is not None and trail > 0 and gain >= trail_after_r * risk:
                    prop.append(best - side * trail)
                sl = max(prop) if side == 1 else min(prop)                  # only ever tightens
        if i < n - 1 and side == 0 and signals[i] != 0 and not (blackout is not None and blackout[i]):
            if sl_points is not None:
                dist_sl, dist_tp = sl_points * point, tp_points * point
            else:
                if not np.isfinite(a[i]) or a[i] <= 0:
                    continue
                dist_sl, dist_tp = sl_atr * a[i], tp_atr * a[i]
            side, e = int(signals[i]), i + 1
            entry = o[e] + spr[e] + slip if side == 1 else o[e] - slip
            sl, tp = entry - side * dist_sl, entry + side * dist_tp
            sl0, risk = sl, dist_sl
            trail = (trail_atr * a[i]) if trail_atr is not None and np.isfinite(a[i]) else 0.0
    if side:   # still open at the end of the data: close at the last close so a final loss is not hidden
        close(n - 1, c[n - 1] - slip if side == 1 else c[n - 1] + spr[n - 1] + slip, "END")
    cols = ["entry_time", "exit_time", "side", "entry", "exit", "reason", "pnl_points", "r", "bars"]
    return pd.DataFrame(trades, columns=cols)
