"""Pooled (cross-symbol) walk-forward: one parameter set per strategy family is chosen per window on the
in-sample trades of ALL symbols of a timeframe together, and judged on all symbols' out-of-sample trades.

Why: a rule that only works on one pair with pair-specific parameters is more likely a fit to noise; pooling
triples the out-of-sample trade count (statistical power) and halves the number of free choices per trade.
Trades of different symbols overlap in time (one position per symbol), so drawdown/return are portfolio-like.
"""
from __future__ import annotations

from dataclasses import asdict

import pandas as pd

from forex_trader.backtesting.metrics import curve, summarize
from forex_trader.strategies.library import candidate_grid
from forex_trader.timeutil import iso


def _in(tr: pd.DataFrame, a, b, purge: bool = False) -> pd.DataFrame:
    m = (tr["entry_time"] >= a) & (tr["entry_time"] < b)
    if purge:
        m &= tr["exit_time"] < b
    return tr[m]


def _cat(xs: list[pd.DataFrame]) -> pd.DataFrame:
    xs = [x for x in xs if len(x)]
    if not xs:
        return pd.DataFrame(columns=["entry_time", "exit_time", "r"])
    return pd.concat(xs, ignore_index=True).sort_values("entry_time", kind="stable").reset_index(drop=True)


def pooled_results(outs: list[dict], cfg: dict, windows_fn) -> list[dict]:
    """`outs`: research_dataset outputs that carry per-candidate trades ("trades")."""
    cands = candidate_grid()
    by_tf: dict[str, list[dict]] = {}
    for o in outs:
        if o.get("trades"):
            by_tf.setdefault(o["timeframe"], []).append(o)
    results = []
    for tf, group in sorted(by_tf.items()):
        if len(group) < 2:
            continue
        start = max(pd.Timestamp(o["t0"]) for o in group)
        end = min(pd.Timestamp(o["dev_end"]) for o in group)
        wins = windows_fn(start, end, cfg["walk_forward"]["train_months"], cfg["walk_forward"]["test_months"])
        if not wins:
            continue
        years = (wins[-1][2] - wins[0][1]).days / 365.25
        symbols = [o["symbol"] for o in group]
        for fam in sorted({c.strategy for c in cands}) + ["AUTO"]:
            pool = [c for c in cands if fam == "AUTO" or c.strategy == fam]
            oos, oos_s, oos_n, chosen = [], [], [], []
            news_ok = True
            for a, b, z in wins:
                best, best_exp = None, 0.0
                for c in pool:
                    ins = _cat([_in(o["trades"][c.key]["base"], a, b, purge=True) for o in group])
                    if len(ins) >= cfg["walk_forward"]["min_train_trades"] and ins["r"].mean() > best_exp:
                        best, best_exp = c, ins["r"].mean()
                chosen.append({"train": [iso(a), iso(b)], "test": [iso(b), iso(z)],
                               "candidate": best.key if best else "NO_TRADE", "train_expectancy_r": round(best_exp, 4)})
                if best:
                    oos += [_in(o["trades"][best.key]["base"], b, z) for o in group]
                    oos_s += [_in(o["trades"][best.key]["stress"], b, z) for o in group]
                    # news-filter comparison only when every symbol has calendar coverage (same symbol set as oos)
                    if news_ok and all(o["trades"][best.key].get("news") is not None for o in group):
                        oos_n += [_in(o["trades"][best.key]["news"], b, z) for o in group]
                    else:
                        news_ok = False
            last = next((c for c in cands if c.key == chosen[-1]["candidate"]), None)
            results.append({"dataset": f"POOLED_{tf}", "symbol": "ALL", "symbols": symbols, "timeframe": tf,
                            "family": f"{fam}@pooled", "windows": chosen,
                            "oos": summarize(_cat(oos), cfg["risk_percent"], years), "oos_curve": curve(_cat(oos)),
                            "stress": summarize(_cat(oos_s), cfg["risk_percent"], years),
                            "news_filter": summarize(_cat(oos_n), cfg["risk_percent"], years) if news_ok and oos_n else None,
                            "live_candidate": asdict(last) if last else None})
        baseline = next(r for r in results if r["dataset"] == f"POOLED_{tf}" and r["family"] == "ma_crossover@pooled")
        for r in results:
            if r["dataset"] == f"POOLED_{tf}":
                r["baseline_ma_expectancy_r"] = baseline["oos"]["expectancy_r"]
    return results
