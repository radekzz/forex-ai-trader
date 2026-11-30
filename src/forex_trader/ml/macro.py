"""Macro features for ML models: official policy-rate differential (BIS) and the economic-calendar schedule (MT5).

All values are known at the decision time of bar i (bar close):
- rate_diff / rate_diff_chg60: policy rates used 7 days after their date (market_data.rates.rates_on);
- hours_to_next_high: scheduled high-impact releases of the pair's currencies (the calendar lists them in advance);
- hours_since_high / n_high_24h: releases whose time is before the bar close.
Same function for research and live; the context (rates + events) is loaded once and cached.
Rates use a 7-day lag (BIS publishes with a delay of up to about a week, so research never sees a rate earlier than
live would); live features are NaN (= no trade) when the newest rate is older than 21 days. Calendar features are
NaN for a currency without calendar history and before its coverage starts; only events with an exact time
(time_mode 0) are used. Known limitation: the stored calendar is the final schedule, so rare short-notice events
(emergency meetings) are "known" a little early in research.
"""
from __future__ import annotations

import sqlite3
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from forex_trader.market_data.rates import rates_on

MACRO_VERSION = "m2"
RATE_LAG_DAYS = 7
MACRO_COLUMNS = ["rate_diff", "rate_diff_chg60", "hours_to_next_high", "hours_since_high", "n_high_24h"]
CAP_H = 72.0


def load_events(db_path: str | Path) -> pd.DataFrame:
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            ev = pd.read_sql_query("SELECT currency, time_utc FROM calendar_events WHERE importance>=3 AND time_mode=0", con)
        finally:
            con.close()
    except (sqlite3.Error, pd.errors.DatabaseError):
        return pd.DataFrame(columns=["currency", "time"])
    ev["time"] = pd.to_datetime(ev["time_utc"], utc=True)
    return ev[["currency", "time"]].sort_values("time").reset_index(drop=True)


@lru_cache(maxsize=4)
def _context(rates_file: str, db_path: str, stamp: tuple) -> tuple[pd.DataFrame, pd.DataFrame]:
    rates = pd.read_parquet(rates_file) if Path(rates_file).exists() else pd.DataFrame(columns=["date", "currency", "rate"])
    return rates, load_events(db_path)


def context(rates_file: Path, db_path: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Cached (rates, events); reloaded when either file changes (mtime) - at most every few minutes live."""
    stamp = tuple(round(p.stat().st_mtime / 300) if p.exists() else 0 for p in (rates_file, db_path))
    return _context(str(rates_file), str(db_path), stamp)


def macro_features(df: pd.DataFrame, symbol: str, rates: pd.DataFrame, events: pd.DataFrame,
                   bar_minutes: int) -> pd.DataFrame:
    t = pd.to_datetime(df["time"], utc=True)
    close_t = t + pd.Timedelta(minutes=bar_minutes)                       # decision time = bar close
    base, quote = symbol[:3], symbol[3:6]
    L = RATE_LAG_DAYS
    diff = rates_on(rates, close_t, base, L) - rates_on(rates, close_t, quote, L)
    prev = rates_on(rates, close_t - pd.Timedelta(days=60), base, L) - rates_on(rates, close_t - pd.Timedelta(days=60), quote, L)
    out = pd.DataFrame(index=df.index)
    out["rate_diff"] = diff
    out["rate_diff_chg60"] = diff - prev
    have = set(events["currency"])
    ev = events[events["currency"].isin([base, quote])]["time"]
    if base in have and quote in have and len(ev):
        cover = max(events.loc[events["currency"] == c, "time"].min() for c in (base, quote))
        ns = lambda x: x.dt.tz_convert(None).to_numpy("datetime64[ns]")
        e, c = np.sort(ns(ev)), ns(close_t.reset_index(drop=True))
        i_next = np.searchsorted(e, c, side="right")                     # first release after the bar close
        nxt = np.where(i_next < len(e), (e[np.minimum(i_next, len(e) - 1)] - c) / np.timedelta64(1, "h"), CAP_H)
        prv = np.where(i_next > 0, (c - e[np.maximum(i_next - 1, 0)]) / np.timedelta64(1, "h"), CAP_H)
        n24 = i_next - np.searchsorted(e, c - np.timedelta64(24, "h"), side="right")
        out["hours_to_next_high"] = np.minimum(nxt, CAP_H)
        out["hours_since_high"] = np.minimum(prv, CAP_H)
        out["n_high_24h"] = n24.astype(float)
        before = (close_t < cover).to_numpy()   # no calendar coverage yet: unknown, not "quiet"
        out.loc[before, ["hours_to_next_high", "hours_since_high", "n_high_24h"]] = np.nan
    else:                                      # a currency without calendar history: unknown
        out["hours_to_next_high"] = np.nan
        out["hours_since_high"] = np.nan
        out["n_high_24h"] = np.nan
    return out.astype(float)


def rates_fresh(rates: pd.DataFrame, now, max_age_days: int = 21) -> bool:
    return len(rates) > 0 and (pd.Timestamp(now) - rates["date"].max()).days <= max_age_days
