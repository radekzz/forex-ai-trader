"""Causal feature pipeline. Row i uses bars up to and including bar i only (decision at the close of bar i).

The same function is used by research (historical Parquet) and live/paper trading (bars streamed by the EA),
so research and live features are identical by construction. Bump FEATURE_VERSION on any change.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from forex_trader.features.indicators import atr, ema, rsi, sma

FEATURE_VERSION = "v1"
FEATURE_LOOKBACK = 120   # bars needed before all features are defined (EMA100 / ATR100 / 64-bar return)


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    c, h, l, o = df["close"], df["high"], df["low"], df["open"]
    a14 = atr(df, 14)
    f = pd.DataFrame(index=df.index)
    for n in (1, 4, 16, 64):
        f[f"ret_{n}_atr"] = (c - c.shift(n)) / a14
    f["atr_pct"] = a14 / c * 100
    f["atr_ratio"] = a14 / atr(df, 100)
    f["rsi_14"] = rsi(c, 14) / 100
    f["rsi_4"] = rsi(c, 4) / 100
    e20, e50, e100 = ema(c, 20), ema(c, 50), ema(c, 100)
    f["dist_ema20"] = (c - e20) / a14
    f["dist_ema50"] = (c - e50) / a14
    f["dist_ema100"] = (c - e100) / a14
    f["ema20_100"] = (e20 - e100) / a14
    f["ema20_slope"] = (e20 - e20.shift(4)) / a14
    sd = c.rolling(20, min_periods=20).std()
    f["bb_z"] = (c - sma(c, 20)) / sd
    hi, lo = h.rolling(20, min_periods=20).max(), l.rolling(20, min_periods=20).min()
    f["donchian_pos"] = (c - lo) / (hi - lo)
    f["body_atr"] = (c - o) / a14
    f["range_atr"] = (h - l) / a14
    lr = np.log(c).diff()
    f["vol_ratio"] = lr.rolling(20, min_periods=20).std() / lr.rolling(100, min_periods=100).std()
    tv = df["tick_volume"].astype(float) if "tick_volume" in df else pd.Series(np.nan, index=df.index)
    f["tick_vol_ratio"] = tv / tv.rolling(50, min_periods=50).mean()
    t = pd.to_datetime(df["time"], utc=True)
    hour = t.dt.hour + t.dt.minute / 60
    f["hour_sin"], f["hour_cos"] = np.sin(2 * np.pi * hour / 24), np.cos(2 * np.pi * hour / 24)
    f["dow"] = t.dt.day_of_week / 4
    f = f.replace([np.inf, -np.inf], np.nan)
    f.iloc[:FEATURE_LOOKBACK] = np.nan
    f["tick_vol_ratio"] = f["tick_vol_ratio"].fillna(1.0)   # optional input: neutral when the source has no volume
    return f.astype(float)
