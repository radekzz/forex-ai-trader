"""Deterministic, causal market regime classification (value at bar i uses bars up to i only).

Two dimensions, both computable from the 300 bars the EA streams (same values in research and live):
- trend:      UPTREND / DOWNTREND when ADX(14) >= adx_trend and the 20-bar EMA50 slope agrees, else SIDEWAYS
- volatility: LOW_VOL / NORMAL_VOL / HIGH_VOL by the percentile of ATR(14) within the last `vol_window` bars;
              ABNORMAL_VOL when the bar's true range exceeds `abnormal_range_atr` x the previous ATR(14)
UNKNOWN until the indicators are warmed up. No claim is made that regimes improve trading: the research runner
tests a regime filter against the unfiltered result and live trading uses it only where it helped.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from forex_trader.features.indicators import adx, atr, ema

TRENDS = ("UPTREND", "DOWNTREND", "SIDEWAYS")
VOLS = ("LOW_VOL", "NORMAL_VOL", "HIGH_VOL", "ABNORMAL_VOL")
UNKNOWN = "UNKNOWN"


PARAMS = ("adx_trend", "vol_window", "low_pct", "high_pct", "abnormal_range_atr")


def detect_cfg(df: pd.DataFrame, cfg: dict | None) -> pd.DataFrame:
    """detect() with the parameters of config/default.yaml `regimes` (same values in research and live)."""
    return detect(df, **{k: v for k, v in (cfg or {}).items() if k in PARAMS})


def detect(df: pd.DataFrame, *, adx_trend: float = 25.0, vol_window: int = 200, low_pct: float = 0.2,
           high_pct: float = 0.8, abnormal_range_atr: float = 4.0) -> pd.DataFrame:
    c = df["close"]
    a = atr(df, 14)
    ax = adx(df, 14)
    e50 = ema(c, 50)
    slope = e50 - e50.shift(20)
    trend = np.where(ax >= adx_trend, np.where(slope > 0, "UPTREND", np.where(slope < 0, "DOWNTREND", "SIDEWAYS")),
                     "SIDEWAYS")
    trend = np.where(ax.isna() | slope.isna(), UNKNOWN, trend)
    pct = a.rolling(vol_window, min_periods=vol_window).rank(pct=True)
    vol = np.where(pct <= low_pct, "LOW_VOL", np.where(pct >= high_pct, "HIGH_VOL", "NORMAL_VOL"))
    prev = c.shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    vol = np.where(tr > abnormal_range_atr * a.shift(1), "ABNORMAL_VOL", vol)
    vol = np.where(pct.isna(), UNKNOWN, vol)
    return pd.DataFrame({"trend": trend, "vol": vol}, index=df.index)


def at_decisions(trades: pd.DataFrame, df: pd.DataFrame, reg: pd.DataFrame) -> pd.DataFrame:
    """Regime of the decision bar (the bar before the entry bar) for each trade."""
    if trades.empty:
        return pd.DataFrame({"trend": [], "vol": []})
    t = df["time"].to_numpy()
    e = np.searchsorted(t, trades["entry_time"].to_numpy())
    d = np.clip(e - 1, 0, len(df) - 1)
    return pd.DataFrame({"trend": reg["trend"].to_numpy()[d], "vol": reg["vol"].to_numpy()[d]}, index=trades.index)


def allowed_regimes(trades: pd.DataFrame, regs: pd.DataFrame, min_trades: int = 10) -> dict:
    """Regimes to trade, learned from in-sample trades: a regime is excluded only when it has >= min_trades
    trades and a non-positive mean R (insufficient evidence never excludes a regime)."""
    out = {}
    for dim, values in (("trend", TRENDS), ("vol", VOLS[:3])):
        keep = []
        for v in values:
            r = trades["r"][regs[dim] == v] if len(trades) else pd.Series(dtype=float)
            if len(r) < min_trades or r.mean() > 0:
                keep.append(v)
        out[dim] = keep
    return out


def is_allowed(trend: str, vol: str, allowed: dict | None) -> bool:
    if not allowed:
        return True
    return trend in allowed.get("trend", TRENDS) and vol in allowed.get("vol", VOLS)


def breakdown(trades: pd.DataFrame, regs: pd.DataFrame) -> dict:
    out = {}
    for dim in ("trend", "vol"):
        for v, g in trades["r"].groupby(regs[dim].to_numpy()) if len(trades) else []:
            out[f"{dim}:{v}"] = {"trades": int(len(g)), "expectancy_r": round(float(g.mean()), 4)}
    return out
