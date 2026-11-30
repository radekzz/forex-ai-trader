"""Macro-surprise drift (research): does the market keep moving after an economic release surprised the forecast?

Data: MT5 economic calendar (official releases, actual vs forecast, release time in UTC) - stored in the trader DB.
For every release with an actual and a forecast value:
    surprise z = (actual - forecast) / std of that indicator's surprises in the training window.
Signal: at the close of the bar that contains the release, |z| >= z_min -> trade in the direction the indicator's
surprises moved the currency AFTER the release in the training window (learned per indicator, >= min_events),
mapped to the pair (base currency +, quote currency -). Entry at the next bar's open, i.e. the immediate jump is
never captured; exits by time stop `hold` bars plus 2/4 ATR SL/TP (shared bar backtester, same costs).
Walk-forward: indicator signs, z normalisation and the variant are chosen on training data only.
"""
from __future__ import annotations

import itertools
import sqlite3

import numpy as np
import pandas as pd

from forex_trader.backtesting.engine import Costs, point_size, run_backtest
from forex_trader.backtesting.metrics import curve, summarize
from forex_trader.research.pooled import _cat, _in
from forex_trader.timeutil import iso

GRID = {"z_min": [1.0, 1.5], "hold": [4, 12, 24]}
EXITS = {"sl_atr": 2.0, "tp_atr": 4.0}
TF_MIN = {"M15": 15, "H1": 60, "H4": 240}


def load_releases(db_path: str, currencies: set[str], min_importance: int = 2) -> pd.DataFrame:
    try:   # no trader DB / no calendar yet -> no releases (never abort the research run)
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            df = pd.read_sql_query("SELECT event_id, name, currency, time_utc, actual, forecast FROM calendar_events "
                                   "WHERE importance>=? AND actual IS NOT NULL AND forecast IS NOT NULL", con,
                                   params=(min_importance,))
        finally:
            con.close()
    except (sqlite3.Error, pd.errors.DatabaseError):
        return pd.DataFrame(columns=["event_id", "name", "currency", "time_utc", "actual", "forecast", "time", "surprise"])
    df = df[df["currency"].isin(currencies)].copy()
    df["time"] = pd.to_datetime(df["time_utc"], utc=True)
    df["surprise"] = df["actual"] - df["forecast"]
    return df.sort_values("time").reset_index(drop=True)


def _release_bars(df: pd.DataFrame, rel: pd.DataFrame, tf_min: int) -> np.ndarray:
    """Index of the bar that contains each release (its close is the first decision after the release); -1 if none."""
    ns = lambda x: x.dt.tz_convert("UTC").dt.tz_localize(None).to_numpy("datetime64[ns]")   # naive UTC for numpy
    t, rt = ns(df["time"]), ns(rel["time"])
    i = np.searchsorted(t, rt, side="right") - 1
    ok = (i >= 0) & (rt < t[np.clip(i, 0, len(t) - 1)] + np.timedelta64(tf_min, "m"))
    return np.where(ok, i, -1)


def _learn(rel: pd.DataFrame, min_events: int) -> tuple[dict, dict]:
    """Per indicator: surprise std and the sign of corr(surprise, post-release drift of its currency)."""
    std, sign = {}, {}
    for eid, g in rel.groupby("event_id"):
        g = g.dropna(subset=["drift"])
        sd = g["surprise"].std()
        if len(g) < min_events or not sd or not np.isfinite(sd):
            continue
        c = np.corrcoef(g["surprise"], g["drift"])[0, 1]
        if np.isfinite(c) and abs(c) > 0.05:
            std[eid], sign[eid] = sd, float(np.sign(c))
    return std, sign


def news_surprise_results(frames: dict[str, pd.DataFrame], tf: str, db_path: str, cfg: dict, windows_fn,
                          min_events: int = 8) -> list[dict]:
    """`frames`: symbol -> development-period OHLC of timeframe `tf` (holdout removed)."""
    if not frames or tf not in TF_MIN:
        return []
    cur = {c for s in frames for c in (s[:3], s[3:6])}
    rel_all = load_releases(db_path, cur)
    if rel_all.empty:
        return []
    variants = [dict(zip(GRID, v)) for v in itertools.product(*GRID.values())]
    starts = [f["time"].iloc[0] for f in frames.values()]
    ends = [f["time"].iloc[-1] for f in frames.values()]
    start = max(max(starts), rel_all["time"].iloc[0])
    wins = windows_fn(start, min(ends), cfg["walk_forward"]["train_months"], cfg["walk_forward"]["test_months"])
    if not wins:
        return []
    # per symbol: release bar index and the currency's signed post-release drift (in ATR-free log return units)
    per_sym = {}
    for sym, f in frames.items():
        idx = _release_bars(f, rel_all, TF_MIN[tf])
        c = f["close"].to_numpy(float)
        o = f["open"].to_numpy(float)
        per_sym[sym] = (idx, c, o)
    results_by_variant = {}
    chosen = []
    oos, oos_s = [], []
    for v in variants:
        results_by_variant[f"news_surprise(z={v['z_min']},hold={v['hold']})"] = v
    for a, b, z in wins:
        tr_rel = rel_all[(rel_all["time"] >= a) & (rel_all["time"] < b)].copy()
        best, best_exp, best_trades = None, 0.0, None
        for key, v in results_by_variant.items():
            ins, test = [], []
            for sym, f in frames.items():
                idx, c, o = per_sym[sym]
                # training drift of each release: currency-signed return from next open to close `hold` bars later
                sgn_pair = np.where(rel_all["currency"].to_numpy() == sym[:3], 1.0,
                                    np.where(rel_all["currency"].to_numpy() == sym[3:6], -1.0, 0.0))
                e = idx + 1
                x = e + v["hold"] - 1
                okd = (idx >= 0) & (x < len(c)) & (sgn_pair != 0)
                drift = np.full(len(rel_all), np.nan)
                drift[okd] = sgn_pair[okd] * np.log(c[x[okd]] / o[e[okd]])
                # the drift is known only once its exit BAR has closed (bars skip weekends/gaps: use bar times)
                done = pd.Series(pd.NaT, index=rel_all.index, dtype=f["time"].dtype)
                done[okd] = f["time"].iloc[x[okd]].to_numpy()
                done = done + pd.Timedelta(minutes=TF_MIN[tf])
                rel = rel_all.assign(drift=drift, sym_sign=sgn_pair, bar=idx, done=done)
                std, sign = _learn(rel[(rel["time"] >= a) & (rel["time"] < b) & (rel["done"] < b)], min_events)
                votes = np.zeros(len(f))
                for r in rel[(rel["bar"] >= 0) & (rel["sym_sign"] != 0) & rel["event_id"].isin(sign.keys())].itertuples():
                    zz = r.surprise / std[r.event_id]
                    if abs(zz) >= v["z_min"]:
                        votes[r.bar] += np.sign(zz) * sign[r.event_id] * r.sym_sign   # several releases in one bar: net
                sig = np.sign(votes).astype(np.int8)
                costs = Costs(**cfg["costs"].get(sym, cfg["costs"]["default"]))
                kw = dict(point=point_size(sym), sl_atr=EXITS["sl_atr"], tp_atr=EXITS["tp_atr"], max_hold_bars=v["hold"])
                bt = run_backtest(f, sig, costs=costs, **kw)
                st = run_backtest(f, sig, costs=costs.scaled(cfg["stress_cost_multiplier"]), **kw)
                ins.append(_in(bt, a, b, purge=True))
                test.append((_in(bt, b, z), _in(st, b, z)))
            ins = _cat(ins)
            if len(ins) >= cfg["walk_forward"]["min_train_trades"] and ins["r"].mean() > best_exp:
                best, best_exp, best_trades = key, ins["r"].mean(), test
        chosen.append({"train": [iso(a), iso(b)], "test": [iso(b), iso(z)], "candidate": best or "NO_TRADE",
                       "train_expectancy_r": round(best_exp, 4)})
        if best:
            oos += [t[0] for t in best_trades]
            oos_s += [t[1] for t in best_trades]
    years = (wins[-1][2] - wins[0][1]).days / 365.25
    return [{"dataset": f"NEWS_{tf}", "symbol": "ALL", "symbols": sorted(frames), "timeframe": tf,
             "family": "news_surprise", "windows": chosen, "oos": summarize(_cat(oos), cfg["risk_percent"], years),
             "stress": summarize(_cat(oos_s), cfg["risk_percent"], years), "news_filter": None,
             "oos_curve": curve(_cat(oos)), "live_candidate": None, "variants_tested": len(variants)}]
