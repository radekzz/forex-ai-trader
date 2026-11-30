"""One-time final holdout check of ONE pre-specified research candidate.

Usage: .venv/bin/python scripts/holdout_check.py <run_id> <dataset> <family> [--allow-second-look]
The candidate is exactly the walk-forward choice the run recorded as live candidate; nothing is tuned here.
Signals are computed on the full history (causal); only trades entered inside the run's recorded holdout window
of each symbol count. The holdout is guarded per data (symbol x timeframe), not per label: once any check looked at
EURUSD_D1, every later look at EURUSD_D1 - under any family or dataset name - is refused unless explicitly forced,
and the number of prior looks is printed and recorded.
"""
from __future__ import annotations

import json
import sqlite3
import sys

import pandas as pd

from forex_trader.backtesting.engine import Costs, point_size, run_backtest
from forex_trader.backtesting.metrics import summarize
from forex_trader.config import load_settings
from forex_trader.research.runner import RESEARCH_DIR, load_research_cfg
from forex_trader.strategies.library import MAX_LOOKBACK, Candidate, max_hold_bars
from forex_trader.timeutil import iso, utcnow


def prior_looks(con: sqlite3.Connection) -> dict[str, int]:
    """symbol_tf -> number of earlier holdout checks that looked at it (also rows written by older versions)."""
    looks: dict[str, int] = {}
    for dataset, result, looked in con.execute("SELECT dataset, result, looked FROM holdout_checks"):
        names = json.loads(looked) if looked else [f"{sym}_{dataset.rsplit('_', 1)[-1]}"
                                                   for sym in json.loads(result).get("symbols", {})]
        for n in names:
            looks[n] = looks.get(n, 0) + 1
    return looks


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 1
    run_id, dataset, family = argv[:3]
    force = "--allow-second-look" in argv
    s, cfg = load_settings(), load_research_cfg()
    run_file = RESEARCH_DIR / "runs" / run_id / "results.json"
    if not run_file.exists():
        print(f"unknown run {run_id}")
        return 1
    run = json.loads(run_file.read_text())
    r = next((x for x in run["results"] if x["dataset"] == dataset and x["family"] == family), None)
    if r is None or not r.get("live_candidate"):
        print(f"no candidate for dataset={dataset} family={family} in run {run_id}")
        return 1
    cand = Candidate(**r["live_candidate"])
    tf = r["timeframe"]
    symbols = r.get("symbols") or [r["symbol"]]
    names = [f"{sym}_{tf}" for sym in symbols]
    holdout_start = {d["dataset"]: d["holdout_start"] for d in run["meta"]["datasets"]}
    con = sqlite3.connect(RESEARCH_DIR / "research.db")
    con.execute("CREATE TABLE IF NOT EXISTS holdout_checks (ts TEXT, run_id TEXT, dataset TEXT, family TEXT, "
                "candidate TEXT, result TEXT)")
    if "looked" not in {c[1] for c in con.execute("PRAGMA table_info(holdout_checks)")}:
        con.execute("ALTER TABLE holdout_checks ADD COLUMN looked TEXT")
    seen = {n: k for n, k in prior_looks(con).items() if n in names}
    if seen:
        print(f"holdout already looked at for {seen} (symbol_tf: earlier looks)")
        if not force:
            print("refusing a second look (use --allow-second-look only with a documented reason)")
            return 2
    risk, years = s.trading.risk_per_trade_percent, cfg["holdout_months"] / 12
    base, stress, per = [], [], {}
    for sym in symbols:
        df = pd.read_parquet(s.path(s.history.output_dir) / f"{sym}_{tf}.parquet")
        start = pd.Timestamp(holdout_start[f"{sym}_{tf}"])          # the run's split, not today's data end
        sig = cand.signals(df)
        sig[:MAX_LOOKBACK] = 0
        costs = Costs(**cfg["costs"].get(sym, cfg["costs"]["default"]))
        kw = dict(point=point_size(sym), sl_atr=cand.exits["sl_atr"], tp_atr=cand.exits["tp_atr"],
                  max_hold_bars=max_hold_bars(tf, cand.exits), opposite_exit=cand.exits["opposite_exit"])
        b = run_backtest(df, sig, costs=costs, **kw)
        st = run_backtest(df, sig, costs=costs.scaled(cfg["stress_cost_multiplier"]), **kw)
        end = start + pd.DateOffset(months=cfg["holdout_months"])  # fixed window: data exported later is excluded
        inside = lambda t: t[(t["entry_time"] >= start) & (t["entry_time"] < end)]
        b, st = inside(b), inside(st)
        per[sym] = {"holdout": [iso(start), iso(end)], "trades": len(b), "net_r": round(float(b["r"].sum()), 2)}
        base.append(b)
        stress.append(st)
    cat = lambda xs: pd.concat(xs, ignore_index=True).sort_values("entry_time")
    out = {"candidate": cand.key, "symbols": per, "prior_looks": seen,
           "holdout": summarize(cat(base), risk, years), "stress": summarize(cat(stress), risk, years),
           "development_oos": r["oos"]}
    con.execute("INSERT INTO holdout_checks(ts, run_id, dataset, family, candidate, result, looked) VALUES(?,?,?,?,?,?,?)",
                (iso(utcnow()), run_id, dataset, family, cand.key, json.dumps(out, default=str), json.dumps(names)))
    con.commit()
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
