"""Do GDELT news-tone features improve the ML trade models? (research question for the news engine)

For each pair (both currency zones covered by GDELT) and timeframe, on the development period only (final holdout
cut off exactly like in the research runner, never read):
- Same walk-forward windows, triple-barrier labels, costs, purge and backtester as forex_trader.research.ml_research.
- Model kinds logreg / lgbm, each with price features only and with price + news features (paired, same rows:
  both variants start where news coverage begins, so the comparison covers the same period).
- Information coefficient: Spearman correlation of each news feature with the realised triple-barrier long-minus-
  short result, per calendar year (t-statistic over years = less dependent than per bar).
Results: reports/gdelt_study.json and a short summary on stdout.

Run: .venv/bin/python scripts/gdelt_study.py   (needs data/news/gdelt_daily.parquet: python -m forex_trader.news.gdelt)
"""
from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from forex_trader.backtesting.engine import Costs, point_size, run_backtest  # noqa: E402
from forex_trader.backtesting.metrics import summarize  # noqa: E402
from forex_trader.execution.paper import TF_MINUTES  # noqa: E402
from forex_trader.ml.features import FEATURE_LOOKBACK, build_features  # noqa: E402
from forex_trader.ml.labels import triple_barrier  # noqa: E402
from forex_trader.ml.model import fit_trade_model  # noqa: E402
from forex_trader.ml.news_features import NEWS_COLUMNS, news_features  # noqa: E402
from forex_trader.news.gdelt import load  # noqa: E402
from forex_trader.research.runner import load_research_cfg, windows  # noqa: E402
from forex_trader.strategies.library import MAX_HOLD  # noqa: E402

PAIRS = ["EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD", "EURGBP", "EURJPY"]
TFS = ["D1", "H4"]
KINDS = ["logreg", "lgbm"]


def _degenerate(model) -> bool:
    """A tree model without a single split predicts a constant (e.g. too few rows for min_child_samples)."""
    for side in (model.long, model.short):
        for b in side.bases:
            if hasattr(b, "booster_") and any(t["num_leaves"] > 1 for t in b.booster_.dump_model()["tree_info"]):
                return False
            if not hasattr(b, "booster_"):
                return False
    return True


def study(path: str) -> dict | None:
    cfg = load_research_cfg()
    mc = cfg["ml"]
    ex = mc["exits"]
    df = pd.read_parquet(path)
    sym, tf = df["symbol"].iloc[0], df["timeframe"].iloc[0]
    dev = df[df["time"] < df["time"].iloc[-1] - pd.DateOffset(months=cfg["holdout_months"])].reset_index(drop=True)
    news = news_features(dev, sym, load(), TF_MINUTES[tf])
    covered = np.isfinite(news.to_numpy(float)).all(axis=1)
    if covered.sum() < 500:
        return None
    first = dev["time"][covered].iloc[0]
    point, costs = point_size(sym), Costs(**cfg["costs"].get(sym, cfg["costs"]["default"]))
    max_hold = MAX_HOLD[tf]
    price = build_features(dev)
    both = pd.concat([price, news], axis=1)
    labels = triple_barrier(dev, point=point, costs=costs, sl_atr=ex["sl_atr"], tp_atr=ex["tp_atr"], max_hold=max_hold)
    times = dev["time"]
    t = times.dt.tz_convert("UTC").dt.tz_localize(None).to_numpy("datetime64[ns]")
    known = labels["exit_idx"].to_numpy() >= 0
    exit_t = t[np.clip(labels["exit_idx"].to_numpy(), 0, len(t) - 1)]
    wins = windows(first, times.iloc[-1], cfg["walk_forward"]["train_months"], cfg["walk_forward"]["test_months"])
    if not wins:
        return None
    kw = dict(point=point, sl_atr=ex["sl_atr"], tp_atr=ex["tp_atr"], max_hold_bars=max_hold, opposite_exit=False)
    years = (wins[-1][2] - wins[0][1]).days / 365.25
    out = {"dataset": f"{sym}_{tf}", "symbol": sym, "timeframe": tf, "news_from": str(first), "windows": len(wins),
           "oos_years": round(years, 2), "models": {}}
    for kind in KINDS:
        for name, feats in (("price", price), ("price+news", both)):
            sig = np.zeros(len(dev), np.int8)
            failed, degenerate = [], 0
            for a, b, z in wins:
                b_ns = b.tz_convert("UTC").tz_localize(None).to_datetime64()
                train = ((times >= a) & (times < b)).to_numpy() & known & (exit_t < b_ns) & covered
                test = ((times >= b) & (times < z)).to_numpy() & covered
                try:
                    model = fit_trade_model(kind, feats, labels, train, cfg=mc, max_hold=max_hold)
                    degenerate += _degenerate(model)
                    sig[test] = model.predict(feats[test])[0]
                except Exception as e:
                    failed.append(repr(e)[:120])
                    continue
            sig[:FEATURE_LOOKBACK] = 0
            tr = run_backtest(dev, sig, costs=costs, **kw)
            st = run_backtest(dev, sig, costs=costs.scaled(cfg["stress_cost_multiplier"]), **kw)
            m = summarize(tr, cfg["risk_percent"] if "risk_percent" in cfg else 0.25, years)
            out["models"][f"{kind}/{name}"] = {k: m[k] for k in ("trades", "expectancy_r", "profit_factor",
                                                                 "max_dd_percent", "ci95_expectancy")}
            out["models"][f"{kind}/{name}"]["stress_expectancy_r"] = summarize(st)["expectancy_r"]
            out["models"][f"{kind}/{name}"].update(windows_failed=failed, windows_degenerate=degenerate,
                                                    degenerate=degenerate > len(wins) / 2)
    target = (labels["r_long"] - labels["r_short"]).to_numpy(float)
    ic = {}
    year = times.dt.year.to_numpy()
    for c in NEWS_COLUMNS:
        x = news[c].to_numpy(float)
        per = []
        for y in np.unique(year[covered]):
            m = covered & (year == y) & np.isfinite(target)
            if m.sum() > 50:
                per.append(pd.Series(x[m]).corr(pd.Series(target[m]), method="spearman"))
        per = np.array([p for p in per if np.isfinite(p)])
        ic[c] = {"mean_ic": round(float(per.mean()), 4) if len(per) else None,
                 "t": round(float(per.mean() / per.std(ddof=1) * np.sqrt(len(per))), 2) if len(per) > 2 and per.std(ddof=1) > 0 else None,
                 "years": int(len(per))}
    out["ic"] = ic
    return out


def main() -> int:
    hist = ROOT / "data" / "historical"
    paths = [str(hist / f"{p}_{tf}.parquet") for p in PAIRS for tf in TFS if (hist / f"{p}_{tf}.parquet").exists()]
    with ProcessPoolExecutor(max_workers=max(1, min(6, (os.cpu_count() or 2) - 2))) as ex:
        res = [r for r in ex.map(study, paths) if r]
    (ROOT / "reports").mkdir(exist_ok=True)
    (ROOT / "reports" / "gdelt_study.json").write_text(json.dumps(res, indent=1, default=str))
    print(f"{len(res)} datasets (development period only, news coverage from {min(r['news_from'] for r in res)[:10]})")
    keys = [f"{k}/{n}" for k in KINDS for n in ("price", "price+news")]
    for tf in TFS:
        part = [r for r in res if r["timeframe"] == tf]
        if not part:
            continue
        print(f"\n{tf}: mean OOS expectancy over {len(part)} pairs (trades)")
        for k in keys:
            ok = [r for r in part if not r["models"][k]["degenerate"]]
            e = [r["models"][k]["expectancy_r"] for r in ok if r["models"][k]["expectancy_r"] is not None]
            n = sum(r["models"][k]["trades"] for r in ok)
            pos = sum(1 for x in e if x > 0)
            fails = sum(len(r["models"][k]["windows_failed"]) for r in part)
            if not e:
                print(f"  {k:20s} DEGENERATE (no tree split in most windows) on all pairs - no evidence")
                continue
            print(f"  {k:20s} {np.mean(e):+.4f} R  ({n} trades, {pos}/{len(e)} pairs positive, "
                  f"{len(part) - len(ok)} degenerate pairs excluded, {fails} failed windows)")
        label = {"price": "P", "price+news": "P+N"}
        for r in part:
            print("   ", r["dataset"], " ".join(
                f"{k.split('/')[0][:3]}/{label[k.split('/')[1]]} "
                + ("degen" if r["models"][k]["degenerate"] else
                   f"{r['models'][k]['expectancy_r']:+.3f}" if r["models"][k]["expectancy_r"] is not None else "-")
                for k in keys))
    print("\nInformation coefficient (Spearman vs long-minus-short outcome, mean over years, pooled over datasets).")
    print("Caution: t over ~9-11 yearly values (|t|>2 ~ p 0.07), 18 dependent datasets x 7 features, no multiple-testing")
    print("correction - descriptive only:")
    for c in NEWS_COLUMNS:
        v = [r["ic"][c]["mean_ic"] for r in res if r["ic"][c]["mean_ic"] is not None]
        ts = [r["ic"][c]["t"] for r in res if r["ic"][c]["t"] is not None]
        print(f"  {c:20s} mean IC {np.mean(v):+.4f}  max |t| {max(abs(x) for x in ts):.1f}  datasets |t|>2: "
              f"{sum(abs(x) > 2 for x in ts)}/{len(ts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
