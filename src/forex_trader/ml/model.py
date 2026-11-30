"""Calibrated long/short classifiers, expected-value decisions, walk-forward predictions and a model registry.

Two binary targets per model: "a long (short) trade decided at this bar ends with R > 0" (triple-barrier label).
The base classifier is fit on the first part of the training window; a Platt (logistic) calibration is fit on the
chronologically later part, so calibrated probabilities are never fit on the rows they were trained on.
Decision: EV = p * avg_win_R + (1 - p) * avg_loss_R (both from the training labels, costs included).
BUY / SELL only when the better side's EV exceeds `min_edge_r`; otherwise NO_TRADE (signal 0).
"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from forex_trader.config import PROJECT_ROOT
from forex_trader.ml.features import FEATURE_VERSION, build_features
from forex_trader.timeutil import iso, utcnow

MODEL_DIR = PROJECT_ROOT / "models"
REGISTRY_DB = PROJECT_ROOT / "data" / "research" / "research.db"
MODEL_KINDS = ("logreg", "lgbm", "xgb")
USABLE = ("EXPERIMENTAL", "APPROVED_FOR_DEMO", "ACTIVE_DEMO")   # RETIRED/REJECTED are never loaded
STATUSES = ("EXPERIMENTAL", "VALIDATING", "REJECTED", "APPROVED_FOR_DEMO", "ACTIVE_DEMO", "RETIRED")


def _base(kind: str, seed: int):
    if kind == "logreg":
        return make_pipeline(StandardScaler(), LogisticRegression(C=0.1, max_iter=2000))
    if kind == "lgbm":
        from lightgbm import LGBMClassifier
        return LGBMClassifier(n_estimators=200, learning_rate=0.03, num_leaves=15, min_child_samples=200,
                              subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0,
                              random_state=seed, n_jobs=1, verbose=-1)
    if kind == "xgb":
        from xgboost import XGBClassifier
        return XGBClassifier(n_estimators=200, max_depth=3, learning_rate=0.03, subsample=0.8, colsample_bytree=0.8,
                             min_child_weight=50, random_state=seed, n_jobs=1, verbosity=0)
    raise ValueError(f"unknown model kind {kind}")


def _logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p)).reshape(-1, 1)


@dataclass
class SideModel:
    """One calibrated classifier for one side, or several averaged (ensemble)."""
    bases: list
    calib: LogisticRegression | None
    avg_win_r: float
    avg_loss_r: float

    def proba(self, X: np.ndarray) -> np.ndarray:
        raw = np.mean([b.predict_proba(X)[:, 1] for b in self.bases], axis=0)
        return self.calib.predict_proba(_logit(raw))[:, 1] if self.calib is not None else raw

    def ev(self, p: np.ndarray) -> np.ndarray:
        return p * self.avg_win_r + (1 - p) * self.avg_loss_r


@dataclass
class TradeModel:
    kind: str                      # logreg | lgbm | xgb | ensemble
    features: list[str]
    long: SideModel
    short: SideModel
    min_edge_r: float
    meta: dict = field(default_factory=dict)

    def predict(self, feats: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Returns (signal, p_long, p_short). Rows with undefined features never trade."""
        X = feats[self.features].to_numpy(float)
        valid = np.isfinite(X).all(axis=1)
        pl, ps = np.full(len(X), np.nan), np.full(len(X), np.nan)
        sig = np.zeros(len(X), dtype=np.int8)
        if valid.any():
            pl[valid], ps[valid] = self.long.proba(X[valid]), self.short.proba(X[valid])
            evl, evs = self.long.ev(pl[valid]), self.short.ev(ps[valid])
            s = np.where((evl > self.min_edge_r) & (evl >= evs), 1, np.where(evs > self.min_edge_r, -1, 0))
            sig[valid] = s
        return sig, pl, ps


def _fit_side(kinds: list[str], X: np.ndarray, r: np.ndarray, calib_frac: float, seed: int, gap: int) -> SideModel:
    y = (r > 0).astype(int)
    n_cal = int(len(y) * calib_frac)
    n_fit = len(y) - n_cal - gap
    if n_fit < 200 or len(np.unique(y[:n_fit])) < 2:
        raise ValueError("not enough training rows")
    bases = [_base(k, seed).fit(X[:n_fit], y[:n_fit]) for k in kinds]
    side = SideModel(bases, None, float(r[r > 0].mean()) if (r > 0).any() else 0.0,
                     float(r[r <= 0].mean()) if (r <= 0).any() else -1.0)
    if n_cal >= 200 and len(np.unique(y[-n_cal:])) == 2:
        raw = np.mean([b.predict_proba(X[-n_cal:])[:, 1] for b in bases], axis=0)
        side.calib = LogisticRegression(C=1e6, max_iter=1000).fit(_logit(raw), y[-n_cal:])
    return side


def fit_trade_model(kind: str, feats: pd.DataFrame, labels: pd.DataFrame, rows: np.ndarray, *, cfg: dict,
                    max_hold: int) -> TradeModel:
    """`rows`: boolean mask of training rows (already purged: outcome known before the training window ends)."""
    cols = list(feats.columns)
    m = rows & np.isfinite(feats.to_numpy(float)).all(axis=1) & labels["r_long"].notna().to_numpy()
    X = feats.to_numpy(float)[m]
    base = kind.removesuffix("_macro")     # "<kind>_macro" = same model on price + macro features
    kinds = list(MODEL_KINDS) if base == "ensemble" else [base]
    seed, frac = int(cfg.get("seed", 42)), float(cfg.get("calibration_fraction", 0.2))
    # gap between fit and calibration rows = max holding period (purge overlapping labels)
    lo = _fit_side(kinds, X, labels["r_long"].to_numpy(float)[m], frac, seed, max_hold)
    sh = _fit_side(kinds, X, labels["r_short"].to_numpy(float)[m], frac, seed, max_hold)
    return TradeModel(kind, cols, lo, sh, float(cfg.get("min_edge_r", 0.05)),
                      {"feature_version": FEATURE_VERSION, "train_rows": int(m.sum()), "seed": seed,
                       "macro": kind.endswith("_macro")})


def calibration_error(p: np.ndarray, y: np.ndarray, bins: int = 10) -> float | None:
    """Expected calibration error (weighted |mean predicted - observed frequency| over probability bins)."""
    ok = np.isfinite(p)
    p, y = p[ok], y[ok]
    if len(p) < 100:
        return None
    b = np.minimum((p * bins).astype(int), bins - 1)
    err = sum(abs(p[b == k].mean() - y[b == k].mean()) * (b == k).sum() for k in range(bins) if (b == k).any())
    return round(float(err / len(p)), 4)


# ---------------------------------------------------------------- registry and artifacts

def _registry(db_path: Path | None = None) -> sqlite3.Connection:
    db_path = Path(db_path or REGISTRY_DB)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("""CREATE TABLE IF NOT EXISTS models (
        model_id TEXT PRIMARY KEY, version INTEGER, kind TEXT, dataset TEXT, run_id TEXT, trained_at TEXT,
        train_start TEXT, train_end TEXT, dataset_version TEXT, feature_version TEXT, hyperparams TEXT, seed INTEGER,
        validation TEXT, stress TEXT, status TEXT, status_reason TEXT, artifact TEXT, sha256 TEXT, history TEXT)""")
    return con


def save_model(model: TradeModel, model_id: str, info: dict, *, model_dir: Path | None = None,
               db_path: Path | None = None) -> str:
    model_dir = Path(model_dir or MODEL_DIR)
    model_dir.mkdir(parents=True, exist_ok=True)
    path = model_dir / f"{model_id}.joblib"
    joblib.dump(model, path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    con = _registry(db_path)
    ver = con.execute("SELECT COUNT(*) FROM models WHERE kind=? AND dataset=?", (model.kind, info["dataset"])).fetchone()[0] + 1
    con.execute("INSERT OR REPLACE INTO models VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        model_id, ver, model.kind, info["dataset"], info["run_id"], iso(utcnow()), info["train_start"], info["train_end"],
        info["dataset_version"], FEATURE_VERSION, json.dumps(info.get("hyperparams", {})), model.meta.get("seed"),
        json.dumps(info.get("validation")), json.dumps(info.get("stress")), "EXPERIMENTAL", None,
        str(path.relative_to(PROJECT_ROOT)) if path.is_relative_to(PROJECT_ROOT) else str(path), digest,
        json.dumps([{"ts": iso(utcnow()), "status": "EXPERIMENTAL"}])))
    con.commit()
    con.close()
    return digest


def set_status(model_id: str, status: str, reason: str | None = None, db_path: Path | None = None) -> None:
    assert status in STATUSES
    con = _registry(db_path)
    row = con.execute("SELECT history FROM models WHERE model_id=?", (model_id,)).fetchone()
    if row:
        hist = json.loads(row[0] or "[]") + [{"ts": iso(utcnow()), "status": status, "reason": reason}]
        con.execute("UPDATE models SET status=?, status_reason=?, history=? WHERE model_id=?",
                    (status, reason, json.dumps(hist), model_id))
        con.commit()
    con.close()


_CACHE: dict[str, TradeModel] = {}


def load_model(model_id: str, db_path: Path | None = None) -> TradeModel:
    """Loads a registered artifact after verifying its checksum (a modified or swapped file is refused)."""
    if model_id in _CACHE:
        return _CACHE[model_id]
    con = _registry(db_path)
    row = con.execute("SELECT artifact, sha256, status FROM models WHERE model_id=?", (model_id,)).fetchone()
    con.close()
    if not row:
        raise KeyError(f"model {model_id} not registered")
    path = Path(row[0]) if Path(row[0]).is_absolute() else PROJECT_ROOT / row[0]
    if row[2] not in USABLE:
        raise ValueError(f"model {model_id}: registry status {row[2]} is not usable")
    data = path.read_bytes()   # hash and load the same bytes (no swap between check and use)
    if hashlib.sha256(data).hexdigest() != row[1]:
        raise ValueError(f"model {model_id}: artifact checksum mismatch")
    model = joblib.load(io.BytesIO(data))
    if model.meta.get("macro"):
        from forex_trader.ml.macro import MACRO_VERSION
        if model.meta.get("macro_version") != MACRO_VERSION:
            raise ValueError(f"model {model_id}: macro feature version {model.meta.get('macro_version')} != {MACRO_VERSION}")
    if model.meta.get("feature_version") != FEATURE_VERSION:
        raise ValueError(f"model {model_id}: feature version {model.meta.get('feature_version')} != {FEATURE_VERSION}")
    _CACHE[model_id] = model
    return model


def model_signals(df: pd.DataFrame, model_id: str) -> np.ndarray:
    model = load_model(model_id)
    feats = build_features(df)
    if model.meta.get("macro"):
        symbol, tf = model.meta.get("symbol"), model.meta.get("timeframe")
        if not symbol or not tf:                       # older artifacts: id = ml_<kind>_<SYMBOL>_<TF>_<run>
            symbol, tf = model_id.split("_")[-3], model_id.split("_")[-2]
        feats = pd.concat([feats, live_macro(df, symbol, tf)], axis=1)
    return model.predict(feats)[0]


def live_macro(df: pd.DataFrame, symbol: str, tf: str) -> pd.DataFrame:
    from forex_trader.execution.paper import TF_MINUTES
    from forex_trader.ml.macro import MACRO_COLUMNS, context, macro_features, rates_fresh
    from forex_trader.timeutil import utcnow
    s = _settings()
    rates, events = context(PROJECT_ROOT / "data" / "rates" / "policy_rates.parquet", s.path(s.app.db_path))
    if not rates_fresh(rates, utcnow()):   # stale/missing BIS data: unknown macro state -> the model does not trade
        return pd.DataFrame(np.nan, index=df.index, columns=MACRO_COLUMNS)
    return macro_features(df, symbol, rates, events, TF_MINUTES.get(tf, 60))


_SETTINGS = []


def _settings():
    from forex_trader.config import load_settings
    if not _SETTINGS:
        _SETTINGS.append(load_settings())
    return _SETTINGS[0]
