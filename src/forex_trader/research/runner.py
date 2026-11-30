"""Autonomous research runner: walk-forward selection, stress tests, validation gate, live candidate selection.

Protocol (per dataset = symbol x timeframe):
1. The final `holdout_months` are cut off and never evaluated here (kept for a single, deliberate final check).
2. Every candidate (strategy x params x exits, see strategies.library) is backtested once on the development
   period with normal and with stressed (x stress_cost_multiplier) costs. All of them are recorded as trials.
3. Walk-forward: in each rolling window the candidate with the best in-sample expectancy (min trades) is chosen,
   per strategy family and across all families ("AUTO"). Its trades in the following test window are
   out-of-sample (OOS). A window where no candidate has positive in-sample expectancy trades nothing.
4. The concatenated OOS trades go through the validation gate (config/research.yaml).
5. The live/paper candidate per symbol is the most recent window's choice of the best-ranked result.

Run: python -m forex_trader.research.runner   (make research)
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from forex_trader.backtesting.engine import Costs, point_size, run_backtest
from forex_trader.backtesting.metrics import curve, summarize
from forex_trader.config import PROJECT_ROOT, load_settings
from forex_trader.regimes.detector import allowed_regimes, at_decisions, breakdown, detect_cfg, is_allowed
from forex_trader.strategies.library import MAX_HOLD, MAX_LOOKBACK, Candidate, candidate_grid, max_hold_bars
from forex_trader.timeutil import iso, utcnow

RESEARCH_DIR = PROJECT_ROOT / "data" / "research"
SELECTION_FILE = RESEARCH_DIR / "selection.json"


def load_research_cfg() -> dict:
    return yaml.safe_load((PROJECT_ROOT / "config" / "research.yaml").read_text())


def windows(start: pd.Timestamp, end: pd.Timestamp, train_m: int, test_m: int) -> list[tuple]:
    out, t0 = [], start
    while t0 + pd.DateOffset(months=train_m + test_m) <= end + pd.Timedelta(days=1):
        tr_end = t0 + pd.DateOffset(months=train_m)
        out.append((t0, tr_end, tr_end + pd.DateOffset(months=test_m)))
        t0 = t0 + pd.DateOffset(months=test_m)
    return out


def gate(m: dict, stress: dict, baseline_exp: float | None, cfg: dict, calibration: dict | None = None) -> list[str]:
    """Returns the list of failed criteria (empty = passed). Thresholds are never relaxed here.
    `calibration` is given for ML models only (deterministic rules output no probabilities)."""
    v, fails = cfg["validation"], []
    if calibration is not None and v.get("require_probability_calibration"):
        lim = v.get("max_calibration_error", 0.05)
        for side in ("long", "short"):
            e = calibration.get(f"ece_{side}")
            if e is None or e > lim:
                fails.append(f"probability calibration ({side}) ECE {e} > {lim}")
    exp = m["expectancy_r"]
    if not m["trades"]:
        return ["no out-of-sample trades"]
    if v["require_positive_net_expectancy"] and not exp > 0:
        fails.append(f"OOS expectancy {exp} R <= 0")
    if v["require_positive_out_of_sample_return"] and not m["return_percent"] > 0:
        fails.append(f"OOS return {m['return_percent']} % <= 0")
    if (m["profit_factor"] or 0) < v["min_profit_factor"]:
        fails.append(f"PF {m['profit_factor']} < {v['min_profit_factor']}")
    if m["max_dd_percent"] > v["max_drawdown_percent"]:
        fails.append(f"max DD {m['max_dd_percent']} % > {v['max_drawdown_percent']} %")
    if m["trades"] < v["min_trade_count_target"]:
        fails.append(f"{m['trades']} OOS trades < {v['min_trade_count_target']}")
    if v["require_stress_testing"] and not (stress["expectancy_r"] or 0) > 0:
        fails.append(f"stress ({cfg['stress_cost_multiplier']}x costs) expectancy {stress['expectancy_r']} R <= 0")
    if v["require_baseline_comparison"] and baseline_exp is not None and exp is not None and exp <= baseline_exp:
        fails.append("does not beat the MA-crossover baseline OOS")
    if v["require_statistical_uncertainty_report"] and not m["ci95_expectancy"][0] > 0:
        fails.append(f"95 % CI of expectancy includes 0 ({m['ci95_expectancy']})")
    return fails


def research_dataset(path: str, cfg: dict, news_db: str | None) -> dict:
    """Runs in a worker process. Returns results and trial records for one dataset."""
    from forex_trader.news.calendar import news_arrays
    df = pd.read_parquet(path)
    symbol, tf = df["symbol"].iloc[0], df["timeframe"].iloc[0]
    holdout_start = df["time"].iloc[-1] - pd.DateOffset(months=cfg["holdout_months"])
    dev = df[df["time"] < holdout_start].reset_index(drop=True)
    if len(dev) <= MAX_LOOKBACK + 50:   # too short (e.g. little broker history): skip, never abort the whole run
        return {"dataset": f"{symbol}_{tf}", "symbol": symbol, "timeframe": tf, "t0": None, "dev_end": None,
                "trades": None, "results": [], "trials": [], "windows": 0, "skipped": f"only {len(dev)} dev bars",
                "dev": [], "holdout_start": iso(holdout_start), "news_coverage": None}
    point = point_size(symbol)
    costs = Costs(**cfg["costs"].get(symbol, cfg["costs"]["default"]))
    stress_costs = costs.scaled(cfg["stress_cost_multiplier"])
    max_hold = MAX_HOLD.get(tf, 96)
    blackout, pre_event, news_cov = news_arrays(dev, symbol, news_db, cfg["news"]) if news_db else (None, None, None)
    t0 = dev["time"].iloc[MAX_LOOKBACK]
    wins = windows(t0, dev["time"].iloc[-1], cfg["walk_forward"]["train_months"], cfg["walk_forward"]["test_months"])
    cands = candidate_grid()
    base, stress, newsf, trials = {}, {}, {}, []
    years_dev = (dev["time"].iloc[-1] - t0).days / 365.25
    for c in cands:
        sig = c.signals(dev)
        sig[:MAX_LOOKBACK] = 0
        kw = dict(point=point, sl_atr=c.exits["sl_atr"], tp_atr=c.exits["tp_atr"], max_hold_bars=max_hold_bars(tf, c.exits),
                  opposite_exit=c.exits["opposite_exit"])
        base[c.key] = run_backtest(dev, sig, costs=costs, **kw)
        stress[c.key] = run_backtest(dev, sig, costs=stress_costs, **kw)
        if blackout is not None:
            newsf[c.key] = run_backtest(dev, sig, costs=costs, blackout=blackout, pre_event=pre_event, **kw)
        trials.append({"dataset": f"{symbol}_{tf}", "candidate": c.key, "strategy": c.strategy,
                       **{f"dev_{k}": v for k, v in summarize(base[c.key], cfg["risk_percent"], years_dev).items()
                          if k in ("trades", "expectancy_r", "profit_factor", "max_dd_percent")}})

    def in_window(tr: pd.DataFrame, a, b, purge: bool = False) -> pd.DataFrame:
        m = (tr["entry_time"] >= a) & (tr["entry_time"] < b)
        if purge:   # in-sample trades must have finished before the test window (no test-period prices)
            m &= tr["exit_time"] < b
        return tr[m]

    results = []
    reg = detect_cfg(dev, cfg.get("regimes"))
    reg_min = (cfg.get("regimes") or {}).get("filter_min_trades", 10)

    def regime_filtered(ins: pd.DataFrame, test: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
        """Regimes learned on the in-sample trades only, applied to the test-window trades. Approximation: a
        blocked trade is dropped; the strategy is not re-run, so a later signal it would have taken is not added."""
        allowed = allowed_regimes(ins, at_decisions(ins, dev, reg), reg_min)
        rg = at_decisions(test, dev, reg)
        keep = np.array([is_allowed(t, v, allowed) for t, v in zip(rg["trend"], rg["vol"])], bool)
        return (test[keep] if len(test) else test), allowed

    families = sorted({c.strategy for c in cands}) + ["AUTO"]
    for fam in families:
        pool = [c for c in cands if fam == "AUTO" or c.strategy == fam]
        oos, oos_stress, oos_news, oos_reg, chosen, allowed = [], [], [], [], [], None
        for a, b, z in wins:
            best, best_exp = None, 0.0
            for c in pool:
                tr = in_window(base[c.key], a, b, purge=True)
                if len(tr) >= cfg["walk_forward"]["min_train_trades"] and tr["r"].mean() > best_exp:
                    best, best_exp = c, tr["r"].mean()
            chosen.append({"train": [iso(a), iso(b)], "test": [iso(b), iso(z)],
                           "candidate": best.key if best else "NO_TRADE", "train_expectancy_r": round(best_exp, 4)})
            if best:
                oos.append(in_window(base[best.key], b, z))
                f, allowed = regime_filtered(in_window(base[best.key], a, b, purge=True), oos[-1])
                oos_reg.append(f)
                chosen[-1]["regimes_allowed"] = allowed
                oos_stress.append(in_window(stress[best.key], b, z))
                if newsf:
                    oos_news.append(in_window(newsf[best.key], b, z))
        cat = lambda xs: pd.concat(xs, ignore_index=True) if xs else pd.DataFrame(columns=["r", "entry_time"])
        oos_years = (wins[-1][2] - wins[0][1]).days / 365.25 if wins else None
        m = summarize(cat(oos), cfg["risk_percent"], oos_years)
        ms = summarize(cat(oos_stress), cfg["risk_percent"], oos_years)
        mn = summarize(cat(oos_news), cfg["risk_percent"], oos_years) if newsf else None
        last = next((c for c in cands if chosen and c.key == chosen[-1]["candidate"]), None)
        all_oos = cat(oos)
        results.append({"dataset": f"{symbol}_{tf}", "symbol": symbol, "timeframe": tf, "family": fam,
                        "oos": m, "stress": ms, "news_filter": mn, "windows": chosen,
                        "live_candidate": asdict(last) if last else None,
                        "regime_filter": summarize(cat(oos_reg), cfg["risk_percent"], oos_years),
                        "regimes_allowed": allowed if last else None,
                        "by_regime": breakdown(all_oos, at_decisions(all_oos, dev, reg)), "oos_curve": curve(all_oos),
                        # live risk rule: no entries after an ABNORMAL_VOL bar - its effect on the same OOS trades
                        "abnormal_block": summarize(all_oos[(at_decisions(all_oos, dev, reg)["vol"] != "ABNORMAL_VOL").to_numpy()]
                                                    if len(all_oos) else all_oos, cfg["risk_percent"], oos_years)})
    if cfg.get("ml", {}).get("enabled"):
        from forex_trader.research.ml_research import research_ml
        results += research_ml(dev, symbol, tf, wins, cfg, costs, stress_costs, point, max_hold, blackout, pre_event,
                               oos_years=(wins[-1][2] - wins[0][1]).days / 365.25 if wins else None,
                               dataset_version=f"{len(df)}:{iso(df['time'].iloc[0])}:{iso(df['time'].iloc[-1])}")
        for r in results:   # every ML model is a trial too (multiple-testing record)
            if r.get("calibration"):
                trials.append({"dataset": f"{symbol}_{tf}", "candidate": r["family"], "strategy": r["family"],
                               **{f"dev_{k}": r["oos"][k] for k in ("trades", "expectancy_r", "profit_factor", "max_dd_percent")}})
    for r in results:   # regime-filter variants are additional tests (multiple-testing record)
        if r.get("regime_filter"):
            trials.append({"dataset": f"{symbol}_{tf}", "candidate": f"{r['family']}+regime_filter", "strategy": r["family"],
                           **{f"dev_{k}": r["regime_filter"][k] for k in ("trades", "expectancy_r", "profit_factor", "max_dd_percent")}})
    baseline = next(r for r in results if r["family"] == "ma_crossover")["oos"]["expectancy_r"]
    for r in results:
        r["baseline_ma_expectancy_r"] = baseline
        r["gate_failures"] = gate(r["oos"], r["stress"], None if r["family"] == "ma_crossover" else baseline, cfg,
                                  r.get("calibration"))
        r["passed"] = not r["gate_failures"]
    keep = ["entry_time", "exit_time", "r"]
    trades = {c.key: {"base": base[c.key][keep], "stress": stress[c.key][keep],
                      "news": newsf[c.key][keep] if newsf else None} for c in cands} if cfg.get("pooled") else None
    return {"dataset": f"{symbol}_{tf}", "symbol": symbol, "timeframe": tf, "t0": t0, "dev_end": dev["time"].iloc[-1],
            "trades": trades, "results": results, "trials": trials, "windows": len(wins),
            "dev": [iso(dev["time"].iloc[0]), iso(dev["time"].iloc[-1])], "holdout_start": iso(holdout_start),
            "news_coverage": news_cov}


def select_live(results: list[dict], symbols: list[str], per_symbol: int = 3, previous: dict | None = None,
                degraded: set[str] | frozenset = frozenset(), margin_r: float = 0.05,
                cover_timeframes: list[str] | tuple = ()) -> dict:
    """Paper/live candidates per symbol with a champion-challenger rule.

    Ranking: validated first, then OOS expectancy; only positive OOS expectancy (at least the best one per symbol).
    Champions (previously selected timeframe+family) stay while their re-run OOS expectancy is positive and they are
    not degraded in forward trading. A challenger takes a free slot, or replaces the weakest champion only when it is
    validated while that champion is not, or beats it by more than `margin_r` R OOS expectancy.
    """
    from forex_trader.strategies.library import Candidate
    out = {}
    exp = lambda r: r["oos"]["expectancy_r"] if r["oos"]["expectancy_r"] is not None else -9
    for sym in symbols:
        rs = [r for r in results if (r["symbol"] == sym or sym in r.get("symbols", []))
              and not r["family"].startswith("AUTO") and r["live_candidate"] and (r["oos"]["trades"] or 0) >= 30]
        rs.sort(key=lambda r: (r["passed"], exp(r)), reverse=True)
        is_degraded = lambda r: Candidate(**r["live_candidate"]).key in degraded
        by_id = {(r["timeframe"], r["family"]): r for r in rs}
        prev = [(e["timeframe"], e.get("family") or e["candidate"]["strategy"], Candidate(**e["candidate"]).key)
                for e in (previous or {}).get(sym, [])]
        champions = [by_id[(tf, fam)] for tf, fam, key in prev
                     if (tf, fam) in by_id and exp(by_id[(tf, fam)]) > 0 and key not in degraded
                     and not is_degraded(by_id[(tf, fam)])][:per_symbol]
        chosen = list(champions)
        for r in rs:
            if r in chosen or exp(r) <= 0 or is_degraded(r):
                continue
            if len(chosen) < per_symbol:
                chosen.append(r)
                continue
            weakest = min(chosen, key=lambda c: (c["passed"], exp(c)))
            if (r["passed"] and not weakest["passed"]) or exp(r) > exp(weakest) + margin_r:
                chosen[chosen.index(weakest)] = r
        if not chosen:
            chosen = [r for r in rs if not is_degraded(r)][:1]
        for tf in cover_timeframes:   # paper coverage: the best positive candidate of each listed timeframe
            if not any(r["timeframe"] == tf for r in chosen):
                best = next((r for r in rs if r["timeframe"] == tf and exp(r) > 0 and not is_degraded(r)), None)
                if best:
                    chosen.append(best)
        uniq, seen = [], set()   # per-symbol and pooled result may name the same candidate: one slot each
        for r in chosen:
            ident = (r["timeframe"], Candidate(**r["live_candidate"]).key)
            if ident not in seen:
                seen.add(ident)
                uniq.append(r)
        chosen = uniq
        chosen.sort(key=lambda r: (r["passed"], exp(r)), reverse=True)
        out[sym] = [{"timeframe": r["timeframe"], "family": r["family"], "candidate": r["live_candidate"],
                     "dataset": r.get("dataset"), "oos_curve": r.get("oos_curve", []),
                     "role": "CHAMPION" if r in champions else "CHALLENGER",
                     "status": "VALIDATED" if r["passed"] else "CANDIDATE_NOT_VALIDATED",
                     # close before high-impact news only where that improved OOS expectancy for this candidate
                     "news_exit": bool(r["news_filter"] and (r["news_filter"]["expectancy_r"] or -9) > (r["oos"]["expectancy_r"] or -9)),
                     # trade only in the regimes learned in-sample, where that filter improved OOS expectancy
                     "regime_filter": r["regimes_allowed"] if (r.get("regime_filter") and r.get("regimes_allowed")
                                      and (r["regime_filter"]["trades"] or 0) >= 30
                                      and (r["regime_filter"]["expectancy_r"] or -9) > (r["oos"]["expectancy_r"] or -9)) else None,
                     "oos": r["oos"], "gate_failures": r["gate_failures"]} for r in chosen]
    return out


def degraded_candidates(db_path: str) -> set[str]:
    """Candidate keys suspended by the live degradation check (app_state 'degraded:<key>' in the trader DB)."""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = con.execute("SELECT key FROM app_state WHERE key LIKE 'degraded:%'").fetchall()
        con.close()
    except sqlite3.Error:
        return set()
    return {k[len("degraded:"):] for (k,) in rows}


def save_trials(db_path: Path, run_id: str, trials: list[dict], meta: dict) -> None:
    con = sqlite3.connect(db_path)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS research_runs (run_id TEXT PRIMARY KEY, ts TEXT, config_hash TEXT, trials INTEGER, payload TEXT);
    CREATE TABLE IF NOT EXISTS trials (id INTEGER PRIMARY KEY, run_id TEXT, dataset TEXT, candidate TEXT, strategy TEXT,
      dev_trades INTEGER, dev_expectancy_r REAL, dev_profit_factor REAL, dev_max_dd_percent REAL);""")
    con.execute("INSERT INTO research_runs VALUES(?,?,?,?,?)", (run_id, iso(utcnow()), meta["config_hash"], len(trials),
                                                                json.dumps(meta)))
    con.executemany("INSERT INTO trials(run_id,dataset,candidate,strategy,dev_trades,dev_expectancy_r,dev_profit_factor,"
                    "dev_max_dd_percent) VALUES(?,?,?,?,?,?,?,?)",
                    [(run_id, t["dataset"], t["candidate"], t["strategy"], t["dev_trades"], t["dev_expectancy_r"],
                      t["dev_profit_factor"], t["dev_max_dd_percent"]) for t in trials])
    con.commit()
    con.close()


def main() -> int:
    s = load_settings()
    cfg = load_research_cfg()
    cfg["risk_percent"] = s.trading.risk_per_trade_percent
    cfg["news"] = s.news.model_dump()
    cfg["regimes"] = s.regimes.model_dump()
    cfg["_rates_file"] = str(PROJECT_ROOT / "data" / "rates" / "policy_rates.parquet")
    cfg["_trader_db"] = str(s.path(s.app.db_path))
    data_dir = s.path(s.history.output_dir)
    combos = [(sym, tf) for sym in s.history.symbols for tf in s.history.timeframes]
    combos += [(sym, tf) for sym in s.history.extra_symbols for tf in s.history.extra_timeframes]
    paths = [str(data_dir / f"{sym}_{tf}.parquet") for sym, tf in combos
             if (data_dir / f"{sym}_{tf}.parquet").exists()]
    if not paths:
        print("no historical data in", data_dir, "- start the system (make start) so the EA exports history")
        return 1
    RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
    run_id = utcnow().strftime("%Y%m%dT%H%M%SZ")
    cfg["run_id"] = run_id
    started = time.time()
    news_db = str(s.path(s.app.db_path))
    workers = max(1, min(cfg["max_workers"], (os.cpu_count() or 2) - 2, len(paths)))
    print(f"research run {run_id}: {len(paths)} datasets, {len(candidate_grid())} candidates each, {workers} workers")
    with ProcessPoolExecutor(max_workers=workers) as ex:
        out = list(ex.map(research_dataset, paths, [cfg] * len(paths), [news_db] * len(paths)))
    results = [r for o in out for r in o["results"]]
    if cfg.get("pooled"):   # same rules on all symbols of a timeframe, one parameter set per window
        from forex_trader.research.pooled import pooled_results
        pooled = pooled_results(out, cfg, windows)
        for r in pooled:
            r["gate_failures"] = gate(r["oos"], r["stress"], None if r["family"] == "ma_crossover@pooled"
                                      else r["baseline_ma_expectancy_r"], cfg)
        results += pooled
        pooled_trials = [{"dataset": r["dataset"], "candidate": r["family"], "strategy": r["family"],
                          **{f"dev_{k}": r["oos"][k] for k in ("trades", "expectancy_r", "profit_factor", "max_dd_percent")}}
                         for r in pooled]
    else:
        pooled_trials = []
    try:   # optional research family: a failure is logged, never aborts the run
        rates_file = PROJECT_ROOT / "data" / "rates" / "policy_rates.parquet"
        if cfg.get("carry", {}).get("enabled") and rates_file.exists():   # FX carry on BIS policy rates (research only)
            from forex_trader.research.carry import carry_results
            frames = {}
            for sym in s.history.symbols + s.history.extra_symbols:
                f = data_dir / f"{sym}_D1.parquet"
                if f.exists():
                    df = pd.read_parquet(f)
                    if len(df) > MAX_LOOKBACK + 50:
                        cut = df["time"].iloc[-1] - pd.DateOffset(months=cfg["holdout_months"])
                        frames[sym] = df[df["time"] < cut].reset_index(drop=True)
            for r in carry_results(frames, pd.read_parquet(rates_file), cfg, windows, cfg["carry"].get("swap_markup_pct", 1.0)):
                r["baseline_ma_expectancy_r"] = None
                r["gate_failures"] = gate(r["oos"], r["stress"], None, cfg) + ["no baseline available for comparison"]
                pooled_trials.append({"dataset": r["dataset"], "candidate": "carry (walk-forward)", "strategy": "carry",
                                      **{f"dev_{k}": r["oos"][k] for k in ("trades", "expectancy_r", "profit_factor", "max_dd_percent")}})
                results.append(r)
    except Exception as e:
        print(f"carry research failed: {e!r}")
    try:   # optional research family: a failure is logged, never aborts the run
        if cfg.get("news_surprise", {}).get("enabled"):   # macro-surprise drift from the MT5 calendar (research only)
            from forex_trader.research.news_surprise import news_surprise_results
            for tf in cfg["news_surprise"].get("timeframes", ["H4"]):
                frames = {}
                for sym in s.history.symbols + s.history.extra_symbols:
                    f = data_dir / f"{sym}_{tf}.parquet"
                    if f.exists():
                        df = pd.read_parquet(f)
                        if len(df) > MAX_LOOKBACK + 50:
                            cut = df["time"].iloc[-1] - pd.DateOffset(months=cfg["holdout_months"])
                            frames[sym] = df[df["time"] < cut].reset_index(drop=True)
                for r in news_surprise_results(frames, tf, news_db, cfg, windows):
                    r["baseline_ma_expectancy_r"] = None
                    r["gate_failures"] = gate(r["oos"], r["stress"], None, cfg) + ["no baseline available for comparison"]
                    pooled_trials.append({"dataset": r["dataset"], "candidate": "news_surprise (walk-forward)",
                                          "strategy": "news_surprise", **{f"dev_{k}": r["oos"][k] for k in
                                          ("trades", "expectancy_r", "profit_factor", "max_dd_percent")}})
                    results.append(r)
    except Exception as e:
        print(f"news_surprise research failed: {e!r}")
    try:   # optional research family: a failure is logged, never aborts the run
        if cfg.get("xsection", {}).get("enabled"):   # cross-sectional momentum over all pairs (research only)
            from forex_trader.research.xsection import xsection_results
            for tf in cfg["xsection"].get("timeframes", ["D1"]):
                frames = {}
                for sym in s.history.symbols + s.history.extra_symbols:
                    f = data_dir / f"{sym}_{tf}.parquet"
                    if f.exists():
                        df = pd.read_parquet(f)
                        if len(df) <= MAX_LOOKBACK + 50:   # empty / too short history: leave the pair out
                            continue
                        cut = df["time"].iloc[-1] - pd.DateOffset(months=cfg["holdout_months"])
                        frames[sym] = df[df["time"] < cut].reset_index(drop=True)
                for r in xsection_results(frames, tf, cfg, windows):
                    base = next((x for x in results if x["dataset"] == f"POOLED_{tf}" and x["family"] == "ma_crossover@pooled"), None)
                    r["baseline_ma_expectancy_r"] = base["oos"]["expectancy_r"] if base else None
                    r["gate_failures"] = gate(r["oos"], r["stress"], r["baseline_ma_expectancy_r"], cfg)
                    if r["baseline_ma_expectancy_r"] is None and cfg["validation"].get("require_baseline_comparison"):
                        r["gate_failures"].append("no baseline available for comparison")
                    pooled_trials += r.pop("trial_rows")
                    results.append(r)
    except Exception as e:
        print(f"xsection research failed: {e!r}")
    # Multiple testing: every (dataset, family) result is a separate gate test. A pass additionally requires the
    # bootstrap p-value to survive a Bonferroni correction over all gate tests of this run.
    alpha = 0.05 / max(1, len(results))
    for r in results:
        p = r["oos"]["p_value_mean_le_0"]
        if p is None or p >= alpha:
            r["gate_failures"].append(f"not significant after multiple-testing correction (p={p}, alpha={alpha:.5f})")
        r["passed"] = not r["gate_failures"]
    trials = [t for o in out for t in o["trials"]] + pooled_trials
    cfg_hash = hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:12]
    try:
        previous = json.loads(SELECTION_FILE.read_text()).get("symbols") if SELECTION_FILE.exists() else None
    except (ValueError, OSError):
        previous = None
    selection = select_live(results, s.symbols, cfg.get("paper_candidates_per_symbol", 3), previous,
                            degraded_candidates(news_db), cfg.get("challenger_margin_r", 0.05),
                            cfg.get("paper_cover_timeframes", []))
    meta = {"run_id": run_id, "config_hash": cfg_hash, "trials_total": len(trials), "gate_tests": len(results),
            "stress_cost_multiplier": cfg["stress_cost_multiplier"], "datasets": [
        {k: o[k] for k in ("dataset", "windows", "dev", "holdout_start", "news_coverage")} for o in out],
        "duration_s": round(time.time() - started, 1), "passed": [f"{r['dataset']}:{r['family']}" for r in results if r["passed"]]}
    save_trials(RESEARCH_DIR / "research.db", run_id, trials, meta)
    if cfg.get("ml", {}).get("enabled"):
        from forex_trader.research.ml_research import update_registry
        update_registry(results, selection)
    run_dir = RESEARCH_DIR / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "results.json").write_text(json.dumps({"meta": meta, "results": results}, indent=1, default=str))
    tmp = SELECTION_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"run_id": run_id, "generated_at": iso(utcnow()), "symbols": selection}, indent=1, default=str))
    tmp.replace(SELECTION_FILE)
    from forex_trader.reporting.research_report import build_research_report
    rep = build_research_report(meta, results, selection, PROJECT_ROOT / "reports" / "research.html")
    print(f"done in {meta['duration_s']} s: {len(trials)} trials, {len(meta['passed'])} passed the validation gate")
    for sym, sels in selection.items():
        for sel in sels:
            print(f"  {sym}: {sel['status']} {sel['timeframe']} {Candidate(**sel['candidate']).key} "
                  f"OOS {sel['oos']['trades']} trades, exp {sel['oos']['expectancy_r']} R, PF {sel['oos']['profit_factor']}")
    print("report:", rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
