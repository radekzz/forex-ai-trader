"""News-tone features from GDELT daily aggregates (forex_trader.news.gdelt), base minus quote currency zone.

Causality: the aggregate of day d is used only from `available_from(d)` (end of d+1, after its publication), and
z-scores use trailing statistics of earlier days only. Bars without data (before coverage, gaps) get NaN, which
means "unknown" (the model does not trade on such rows).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from forex_trader.news.gdelt import available_from

NEWS_VERSION = "g1"
NEWS_COLUMNS = ["news_tone_z", "news_tone_chg5", "news_goldstein_z", "news_conflict_z", "news_volume_z",
                "news_tone_base_z", "news_tone_quote_z"]
WIN = 60


def _daily(g: pd.DataFrame, ccy: str) -> pd.DataFrame:
    d = g[g["currency"] == ccy].set_index("date").sort_index()
    d = d[~d.index.duplicated()]
    d = d.asfreq("D")
    out = pd.DataFrame(index=d.index)
    for m in ("tone", "goldstein", "material_conflict"):
        prev = d[m].shift(1).rolling(WIN, min_periods=WIN // 2)          # trailing stats of earlier days only
        out[m + "_z"] = (d[m] - prev.mean()) / prev.std()
    lv = np.log1p(d["n"].astype(float))
    prev = lv.shift(1).rolling(WIN, min_periods=WIN // 2)
    out["volume_z"] = (lv - prev.mean()) / prev.std()
    out["tone"] = d["tone"]
    return out


def daily_pair(gdelt: pd.DataFrame, symbol: str) -> pd.DataFrame:
    base, quote = symbol[:3], symbol[3:6]
    b, q = _daily(gdelt, base), _daily(gdelt, quote)
    j = b.add_suffix("_b").join(q.add_suffix("_q"), how="inner")
    out = pd.DataFrame(index=j.index)
    out["news_tone_z"] = j["tone_z_b"] - j["tone_z_q"]
    diff = j["tone_b"] - j["tone_q"]
    out["news_tone_chg5"] = diff - diff.shift(5)
    out["news_goldstein_z"] = j["goldstein_z_b"] - j["goldstein_z_q"]
    out["news_conflict_z"] = j["material_conflict_z_b"] - j["material_conflict_z_q"]
    out["news_volume_z"] = j["volume_z_b"] - j["volume_z_q"]
    out["news_tone_base_z"] = j["tone_z_b"]
    out["news_tone_quote_z"] = j["tone_z_q"]
    out["available"] = available_from(pd.Series(out.index)).to_numpy()
    return out.reset_index(drop=True)


def news_features(df: pd.DataFrame, symbol: str, gdelt: pd.DataFrame, bar_minutes: int) -> pd.DataFrame:
    """One row per bar: features of the newest day whose aggregate is available at the bar close."""
    out = pd.DataFrame(np.nan, index=df.index, columns=NEWS_COLUMNS)
    if gdelt is None or gdelt.empty or symbol[:3] not in set(gdelt["currency"]) or symbol[3:6] not in set(gdelt["currency"]):
        return out
    daily = daily_pair(gdelt, symbol).dropna(subset=["available"]).sort_values("available")
    close_t = pd.to_datetime(df["time"], utc=True) + pd.Timedelta(minutes=bar_minutes)
    ns = lambda s: pd.to_datetime(s, utc=True).dt.tz_convert(None).to_numpy("datetime64[ns]")
    av, ct = ns(daily["available"]), ns(close_t.reset_index(drop=True))
    idx = np.searchsorted(av, ct, side="right") - 1
    ok = idx >= 0
    vals = daily[NEWS_COLUMNS].to_numpy(float)
    res = np.full((len(df), len(NEWS_COLUMNS)), np.nan)
    res[ok] = vals[idx[ok]]
    stale = np.zeros(len(df), bool)                     # newest available day older than 5 days: gap -> unknown
    stale[ok] = (ct[ok] - av[idx[ok]]) > np.timedelta64(5, "D")
    res[stale] = np.nan
    return pd.DataFrame(res, index=df.index, columns=NEWS_COLUMNS)
