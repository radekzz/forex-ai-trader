"""Trade-management study: does moving the stop (break-even / trailing) improve the existing rule candidates?

Paired comparison on the development period only (the final holdout is cut off exactly like in the research
runner and never read): every strategy x params x exit candidate of every dataset is backtested with its plain
exit and with each management variant on the same signals and costs. A variant is a uniform rule change applied
to all candidates (nothing is selected per candidate), so the comparison itself is not an optimisation; a variant
that looks useful still has to go through the walk-forward runner and the gate as a new exit option.

Run: .venv/bin/python scripts/management_study.py   -> reports/management_study.json + summary on stdout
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
from forex_trader.research.runner import load_research_cfg  # noqa: E402
from forex_trader.strategies.library import MAX_LOOKBACK, candidate_grid, max_hold_bars  # noqa: E402

VARIANTS = {
    "be_1R": {"be_at_r": 1.0},
    "be_1.5R": {"be_at_r": 1.5},
    "trail_2atr_after_1R": {"trail_atr": 2.0, "trail_after_r": 1.0},
    "trail_1.5atr_after_1R": {"trail_atr": 1.5, "trail_after_r": 1.0},
    "be_1R+trail_2atr_after_2R": {"be_at_r": 1.0, "trail_atr": 2.0, "trail_after_r": 2.0},
}
MIN_TRADES = 30


def study(path: str) -> list[dict]:
    cfg = load_research_cfg()
    df = pd.read_parquet(path)
    symbol, tf = df["symbol"].iloc[0], df["timeframe"].iloc[0]
    dev = df[df["time"] < df["time"].iloc[-1] - pd.DateOffset(months=cfg["holdout_months"])].reset_index(drop=True)
    if len(dev) <= MAX_LOOKBACK + 50:
        return []
    point = point_size(symbol)
    costs = Costs(**cfg["costs"].get(symbol, cfg["costs"]["default"]))
    stress = costs.scaled(cfg["stress_cost_multiplier"])
    rows = []
    for c in candidate_grid():
        sig = c.signals(dev)
        sig[:MAX_LOOKBACK] = 0
        kw = dict(point=point, sl_atr=c.exits["sl_atr"], tp_atr=c.exits["tp_atr"],
                  max_hold_bars=max_hold_bars(tf, c.exits), opposite_exit=c.exits["opposite_exit"])
        base = run_backtest(dev, sig, costs=costs, **kw)
        if len(base) < MIN_TRADES:
            continue
        row = {"dataset": f"{symbol}_{tf}", "timeframe": tf, "candidate": c.key, "trades": len(base),
               "base": float(base["r"].mean()),
               "base_stress": float(run_backtest(dev, sig, costs=stress, **kw)["r"].mean())}
        for name, v in VARIANTS.items():
            row[name] = float(run_backtest(dev, sig, costs=costs, **kw, **v)["r"].mean())
            row[name + "_stress"] = float(run_backtest(dev, sig, costs=stress, **kw, **v)["r"].mean())
        rows.append(row)
    return rows


def main() -> int:
    paths = sorted(str(p) for p in (ROOT / "data" / "historical").glob("*.parquet"))
    workers = max(1, min(6, (os.cpu_count() or 2) - 2))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        rows = [r for out in ex.map(study, paths) for r in out]
    df = pd.DataFrame(rows)
    summary = {"configs": len(df), "datasets": int(df["dataset"].nunique()), "variants": {}}
    for name in VARIANTS:
        out = {}
        for scope, part in [("ALL", df)] + list(df.groupby("timeframe")):
            d = part[name] - part["base"]
            ds = part[name + "_stress"] - part["base_stress"]
            out[scope] = {"n": int(len(part)), "mean_diff_r": round(float(d.mean()), 4),
                          "median_diff_r": round(float(d.median()), 4), "share_improved": round(float((d > 0).mean()), 3),
                          "stress_mean_diff_r": round(float(ds.mean()), 4),
                          "base_positive": int((part["base"] > 0).sum()), "variant_positive": int((part[name] > 0).sum())}
        summary["variants"][name] = out
    rep = ROOT / "reports"
    rep.mkdir(exist_ok=True)
    (rep / "management_study.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=1))
    print(f"{summary['configs']} configurations on {summary['datasets']} datasets (dev period only)")
    for name, out in summary["variants"].items():
        a = out["ALL"]
        print(f"{name:28s} mean {a['mean_diff_r']:+.4f} R  median {a['median_diff_r']:+.4f} R  improved {a['share_improved']:.0%}"
              f"  stress {a['stress_mean_diff_r']:+.4f} R  positive {a['base_positive']}->{a['variant_positive']}")
        for tf, b in out.items():
            if tf != "ALL":
                print(f"   {tf:4s} n={b['n']:4d} mean {b['mean_diff_r']:+.4f} improved {b['share_improved']:.0%} "
                      f"positive {b['base_positive']}->{b['variant_positive']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
