"""Walk-forward research for ML candidates, sharing the backtester, costs, windows and gate with the rule baselines.

Per walk-forward window a fresh model is trained on the training window only (rows whose triple-barrier outcome
is known before the window ends = purge) and predicts the following test window. Concatenated test-window signals
are backtested exactly like any rule strategy (OOS, 2x-cost stress, news filter). The live/paper model is trained
on the last `train_months` of the development period (never on the holdout) and stored in the model registry.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from forex_trader.backtesting.engine import Costs, run_backtest
from forex_trader.backtesting.metrics import curve, summarize
from forex_trader.ml.features import FEATURE_LOOKBACK, build_features
from forex_trader.ml.labels import triple_barrier
from forex_trader.ml.model import (_registry, calibration_error, fit_trade_model, save_model,
                                   set_status)
from forex_trader.regimes.detector import at_decisions, breakdown, detect_cfg
from forex_trader.timeutil import iso


def research_ml(dev: pd.DataFrame, symbol: str, tf: str, wins: list[tuple], cfg: dict, costs: Costs,
                stress_costs: Costs, point: float, max_hold: int, blackout, pre_event, *,
                oos_years: float | None, dataset_version: str) -> list[dict]:
    mc = cfg["ml"]
    ex = dict(mc["exits"])
    if ex.get("opposite_exit"):   # triple-barrier labels do not model an exit on an opposite signal
        raise ValueError("ml.exits.opposite_exit must be false (labels would not match the traded exit rule)")
    feats = build_features(dev)
    kinds = list(mc["models"]) + (["ensemble"] if mc.get("ensemble") else [])
    macro = None
    if any(k.endswith("_macro") for k in kinds):
        from forex_trader.execution.paper import TF_MINUTES
        from forex_trader.ml.macro import context, macro_features
        rates, events = context(Path(cfg["_rates_file"]), Path(cfg["_trader_db"]))
        macro = macro_features(dev, symbol, rates, events, TF_MINUTES.get(tf, 60))
    labels = triple_barrier(dev, point=point, costs=costs, sl_atr=ex["sl_atr"], tp_atr=ex["tp_atr"], max_hold=max_hold)
    times = dev["time"]
    t = times.dt.tz_convert("UTC").dt.tz_localize(None).to_numpy("datetime64[ns]")   # naive UTC for numpy
    known = labels["exit_idx"].to_numpy() >= 0
    exit_t = t[np.clip(labels["exit_idx"].to_numpy(), 0, len(t) - 1)]
    kw = dict(point=point, sl_atr=ex["sl_atr"], tp_atr=ex["tp_atr"], max_hold_bars=max_hold,
              opposite_exit=ex["opposite_exit"])
    y_long, y_short = (labels["r_long"] > 0).to_numpy(float), (labels["r_short"] > 0).to_numpy(float)
    reg = detect_cfg(dev, cfg.get("regimes"))
    out = []
    base_feats = feats
    for kind in kinds:
        feats = pd.concat([base_feats, macro], axis=1) if kind.endswith("_macro") and macro is not None else base_feats
        if kind.endswith("_macro") and macro is None:
            continue
        sig = np.zeros(len(dev), np.int8)
        pl, ps = np.full(len(dev), np.nan), np.full(len(dev), np.nan)
        chosen = []
        for a, b, z in wins:
            train = ((times >= a) & (times < b)).to_numpy() & known & (exit_t < b.tz_convert("UTC").tz_localize(None).to_datetime64())
            test = ((times >= b) & (times < z)).to_numpy()
            w = {"train": [iso(a), iso(b)], "test": [iso(b), iso(z)]}
            try:
                model = fit_trade_model(kind, feats, labels, train, cfg=mc, max_hold=max_hold)
                s, p_l, p_s = model.predict(feats[test])
            except Exception as e:   # a failing model must not abort the run (rule results included)
                chosen.append({**w, "candidate": "NO_TRADE", "reason": repr(e)[:200]})
                continue
            sig[test], pl[test], ps[test] = s, p_l, p_s
            chosen.append({**w, "candidate": f"ml_{kind}", "signals": int((s != 0).sum())})
        sig[:FEATURE_LOOKBACK] = 0
        oos_rows = np.isfinite(pl) & labels["r_long"].notna().to_numpy()
        calib = {"ece_long": calibration_error(pl[oos_rows], y_long[oos_rows]),
                 "ece_short": calibration_error(ps[oos_rows], y_short[oos_rows]),
                 "brier_long": round(float(np.mean((pl[oos_rows] - y_long[oos_rows]) ** 2)), 4) if oos_rows.any() else None,
                 "base_rate_long": round(float(y_long[oos_rows].mean()), 4) if oos_rows.any() else None}
        base = run_backtest(dev, sig, costs=costs, **kw)
        stress = run_backtest(dev, sig, costs=stress_costs, **kw)
        news = run_backtest(dev, sig, costs=costs, blackout=blackout, pre_event=pre_event, **kw) if blackout is not None else None
        live = None
        model_id = f"ml_{kind}_{symbol}_{tf}_{cfg['run_id']}"
        end = times.iloc[-1]
        start = end - pd.DateOffset(months=cfg["walk_forward"]["train_months"])
        rows = (times >= start).to_numpy() & known
        try:
            final = fit_trade_model(kind, feats, labels, rows, cfg=mc, max_hold=max_hold)
            final.meta.update(symbol=symbol, timeframe=tf)
            if kind.endswith("_macro"):
                from forex_trader.ml.macro import MACRO_VERSION
                final.meta["macro_version"] = MACRO_VERSION
            m = summarize(base, cfg["risk_percent"], oos_years)
            save_model(final, model_id, {"dataset": f"{symbol}_{tf}", "run_id": cfg["run_id"], "train_start": iso(start),
                                         "train_end": iso(end), "dataset_version": dataset_version,
                                         "hyperparams": {"kind": kind, "exits": ex, "min_edge_r": mc.get("min_edge_r")},
                                         "validation": {"oos": m, "calibration": calib},
                                         "stress": summarize(stress, cfg["risk_percent"], oos_years)},
                       model_dir=_model_dir(cfg), db_path=_registry_db(cfg))
            live = {"strategy": f"ml_{kind}", "params": {"model_id": model_id}, "exits": ex}
        except Exception:
            model_id = None
        out.append({"dataset": f"{symbol}_{tf}", "symbol": symbol, "timeframe": tf, "family": f"ml_{kind}",
                    "oos": summarize(base, cfg["risk_percent"], oos_years),
                    "stress": summarize(stress, cfg["risk_percent"], oos_years),
                    "news_filter": summarize(news, cfg["risk_percent"], oos_years) if news is not None else None,
                    "windows": chosen, "live_candidate": live, "model_id": model_id, "calibration": calib,
                    "by_regime": breakdown(base, at_decisions(base, dev, reg)), "oos_curve": curve(base)})
    return out


def _model_dir(cfg: dict):
    return cfg.get("_model_dir")      # None = default models/ (tests pass a temporary directory)


def _registry_db(cfg: dict):
    return cfg.get("_registry_db")    # None = default data/research/research.db


def update_registry(results: list[dict], selection: dict, cfg: dict | None = None) -> None:
    """Registry status after the gate: passed -> APPROVED_FOR_DEMO, chosen for paper -> EXPERIMENTAL,
    otherwise REJECTED (artifact removed, metadata kept). Earlier models no longer selected -> RETIRED
    (artifact kept for rollback)."""
    cfg = cfg or {}
    db = _registry_db(cfg)
    selected = {e["candidate"]["params"].get("model_id") for es in selection.values() for e in es
                if e["candidate"]["strategy"].startswith("ml_")}
    this_run = set()
    for r in results:
        mid = r.get("model_id")
        if not mid:
            continue
        this_run.add(mid)
        if r["passed"]:
            set_status(mid, "APPROVED_FOR_DEMO", None, db)
        elif mid in selected:
            set_status(mid, "EXPERIMENTAL", "paper forward test; gate: " + "; ".join(r["gate_failures"]), db)
        else:
            set_status(mid, "REJECTED", "; ".join(r["gate_failures"]), db)
    con = _registry(db)
    for mid, artifact, status, reason in con.execute("SELECT model_id, artifact, status, status_reason FROM models").fetchall():
        if mid in this_run:
            if status == "REJECTED":
                _unlink(artifact)
        elif status in ("EXPERIMENTAL", "APPROVED_FOR_DEMO", "ACTIVE_DEMO") and mid not in selected:
            if status == "EXPERIMENTAL" and reason is None:   # registered by a run that crashed before the gate
                set_status(mid, "REJECTED", "never gated (interrupted research run)", db)
                _unlink(artifact)
            else:
                set_status(mid, "RETIRED", "superseded by a newer research run", db)
    con.close()


def _unlink(artifact: str | None) -> None:
    from pathlib import Path

    from forex_trader.config import PROJECT_ROOT
    if artifact:
        p = Path(artifact) if Path(artifact).is_absolute() else PROJECT_ROOT / artifact
        p.unlink(missing_ok=True)
