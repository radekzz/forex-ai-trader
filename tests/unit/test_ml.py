import numpy as np
import pandas as pd
import pytest

from forex_trader.backtesting.engine import Costs, run_backtest
from forex_trader.ml import model as ml
from forex_trader.ml.features import FEATURE_LOOKBACK, build_features
from forex_trader.ml.labels import triple_barrier
from forex_trader.research.runner import gate
from forex_trader.strategies.library import Candidate

COSTS = Costs(5, 1, 0)


def walk(n, seed=1, freq="1h"):
    rng = np.random.default_rng(seed)
    c = 1.1 + np.cumsum(rng.normal(0, 0.0008, n))
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) + rng.uniform(0, 0.0005, n)
    l = np.minimum(o, c) - rng.uniform(0, 0.0005, n)
    t = pd.date_range("2021-01-04", periods=n, freq=freq, tz="UTC")
    return pd.DataFrame({"time": t, "open": o, "high": h, "low": l, "close": c, "spread_points": 3,
                         "tick_volume": rng.integers(50, 500, n)})


def test_features_are_causal_and_warmed_up():
    df = walk(800)
    full, cut = build_features(df), build_features(df.iloc[:500].copy())
    pd.testing.assert_frame_equal(full.iloc[:500], cut)          # future bars never change past features
    assert full.iloc[:FEATURE_LOOKBACK].drop(columns="tick_vol_ratio").isna().all().all()
    assert np.isfinite(full.iloc[FEATURE_LOOKBACK:].to_numpy()).all()


@pytest.mark.parametrize("side", [1, -1])
def test_labels_equal_the_backtester_trade(side):
    df = walk(600, seed=3)
    lab = triple_barrier(df, point=1e-5, costs=COSTS, sl_atr=1.5, tp_atr=3.0, max_hold=30)
    for i in (150, 260, 400, 555):
        sig = np.zeros(len(df), np.int8)
        sig[i] = side
        tr = run_backtest(df, sig, point=1e-5, costs=COSTS, sl_atr=1.5, tp_atr=3.0, max_hold_bars=30)
        col = "r_long" if side == 1 else "r_short"
        assert len(tr) == 1 and abs(tr.r[0] - lab[col][i]) < 1e-9, (i, tr.reason[0])
    assert lab["r_long"].iloc[-30:].isna().all()                  # outcome unknown at the end of the data


def test_model_trains_predicts_and_never_trades_on_undefined_features(tmp_path):
    df = walk(3000, seed=7)
    feats = build_features(df)
    lab = triple_barrier(df, point=1e-5, costs=COSTS, sl_atr=1.5, tp_atr=3.0, max_hold=30)
    rows = np.zeros(len(df), bool)
    rows[:2500] = True
    m = ml.fit_trade_model("logreg", feats, lab, rows, cfg={"min_edge_r": -5.0}, max_hold=30)   # trade everything
    sig, pl, ps = m.predict(feats)
    assert (sig[:FEATURE_LOOKBACK] == 0).all() and np.isnan(pl[:FEATURE_LOOKBACK]).all()
    assert (sig[FEATURE_LOOKBACK:] != 0).all() and ((pl[FEATURE_LOOKBACK:] >= 0) & (pl[FEATURE_LOOKBACK:] <= 1)).all()
    strict = ml.fit_trade_model("logreg", feats, lab, rows, cfg={"min_edge_r": 5.0}, max_hold=30)
    assert (strict.predict(feats)[0] == 0).all()                  # NO_TRADE when the edge is not there


def test_registry_checksum_and_candidate_signals(tmp_path, monkeypatch):
    monkeypatch.setattr(ml, "REGISTRY_DB", tmp_path / "reg.db")
    monkeypatch.setattr(ml, "MODEL_DIR", tmp_path / "models")
    df = walk(2000, seed=9)
    feats = build_features(df)
    lab = triple_barrier(df, point=1e-5, costs=COSTS, sl_atr=1.5, tp_atr=3.0, max_hold=30)
    m = ml.fit_trade_model("lgbm", feats, lab, np.ones(len(df), bool), cfg={"min_edge_r": -5.0}, max_hold=30)
    info = {"dataset": "EURUSD_H1", "run_id": "t", "train_start": "a", "train_end": "b", "dataset_version": "v"}
    ml.save_model(m, "ml_lgbm_test_ok", info)
    cand = Candidate("ml_lgbm", {"model_id": "ml_lgbm_test_ok"}, {"sl_atr": 1.5, "tp_atr": 3.0, "opposite_exit": False})
    live = cand.signals(df.iloc[-300:].reset_index(drop=True))
    assert len(live) == 300 and live[-1] != 0
    ml.save_model(m, "ml_lgbm_test_bad", info)
    (tmp_path / "models" / "ml_lgbm_test_bad.joblib").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="checksum"):
        ml.load_model("ml_lgbm_test_bad")
    ml.set_status("ml_lgbm_test_ok", "REJECTED", "x")
    con = ml._registry()
    assert con.execute("SELECT status, version FROM models WHERE model_id='ml_lgbm_test_ok'").fetchone() == ("REJECTED", 1)


def test_calibration_error_and_gate():
    rng = np.random.default_rng(0)
    p = rng.uniform(0, 1, 5000)
    y = (rng.uniform(0, 1, 5000) < p).astype(float)
    assert ml.calibration_error(p, y) < 0.03
    assert ml.calibration_error(np.full(5000, 0.9), y) > 0.3
    m = {"trades": 400, "expectancy_r": 0.3, "return_percent": 10, "profit_factor": 2.0, "max_dd_percent": 1,
         "ci95_expectancy": [0.1, 0.5]}
    cfg = {"stress_cost_multiplier": 2, "validation": {"require_positive_net_expectancy": True,
           "require_positive_out_of_sample_return": True, "require_stress_testing": True,
           "require_baseline_comparison": True, "min_profit_factor": 1.2, "max_drawdown_percent": 5.0,
           "min_trade_count_target": 300, "require_statistical_uncertainty_report": True,
           "require_probability_calibration": True, "max_calibration_error": 0.05}}
    assert gate(m, m, 0.0, cfg) == []
    assert gate(m, m, 0.0, cfg, {"ece_long": 0.01, "ece_short": 0.02}) == []
    assert any("calibration (short)" in f for f in gate(m, m, 0.0, cfg, {"ece_long": 0.01, "ece_short": 0.2}))


def test_research_ml_end_to_end(tmp_path):
    from forex_trader.research.ml_research import research_ml, update_registry
    from forex_trader.research.runner import windows
    df = walk(5 * 365 * 6, seed=11, freq="4h")
    df = df[df["time"].dt.day_of_week < 5].reset_index(drop=True)
    wins = windows(df["time"].iloc[FEATURE_LOOKBACK], df["time"].iloc[-1], 24, 6)
    cfg = {"ml": {"models": ["logreg"], "ensemble": False, "exits": {"sl_atr": 1.5, "tp_atr": 3.0, "opposite_exit": False},
                  "min_edge_r": 0.0}, "walk_forward": {"train_months": 24}, "risk_percent": 0.25, "run_id": "T",
           "_model_dir": tmp_path / "m", "_registry_db": tmp_path / "r.db"}
    out = research_ml(df, "EURUSD", "H4", wins, cfg, COSTS, COSTS.scaled(2), 1e-5, 30, None, None,
                      oos_years=1.0, dataset_version="v")
    r = out[0]
    assert r["family"] == "ml_logreg" and len(r["windows"]) == len(wins) and r["calibration"]["ece_long"] is not None
    assert r["model_id"] == "ml_logreg_EURUSD_H4_T" and (tmp_path / "m" / "ml_logreg_EURUSD_H4_T.joblib").exists()
    assert all(w["candidate"] == "ml_logreg" for w in r["windows"])
    r["passed"], r["gate_failures"] = False, ["random walk"]
    update_registry(out, {"EURUSD": []}, cfg)
    assert not (tmp_path / "m" / "ml_logreg_EURUSD_H4_T.joblib").exists()   # rejected artifact removed


def test_live_window_features_match_full_history_within_tolerance():
    df = walk(3000, seed=13)
    full = build_features(df).iloc[-1]
    live = build_features(df.iloc[-300:].reset_index(drop=True)).iloc[-1]   # the EA streams 300 closed bars
    assert np.allclose(full.to_numpy(), live.to_numpy(), atol=0.02), (full - live).abs().sort_values().tail(3)


def test_retired_or_rejected_models_are_never_loaded(tmp_path, monkeypatch):
    monkeypatch.setattr(ml, "REGISTRY_DB", tmp_path / "reg.db")
    monkeypatch.setattr(ml, "MODEL_DIR", tmp_path / "models")
    df = walk(2000, seed=9)
    feats = build_features(df)
    lab = triple_barrier(df, point=1e-5, costs=COSTS, sl_atr=1.5, tp_atr=3.0, max_hold=30)
    m = ml.fit_trade_model("logreg", feats, lab, np.ones(len(df), bool), cfg={}, max_hold=30)
    ml.save_model(m, "ml_logreg_retired", {"dataset": "X", "run_id": "t", "train_start": "a", "train_end": "b",
                                           "dataset_version": "v"})
    ml.set_status("ml_logreg_retired", "RETIRED")
    with pytest.raises(ValueError, match="not usable"):
        ml.load_model("ml_logreg_retired")


def test_ml_candidate_key_is_stable_across_retraining():
    ex = {"sl_atr": 1.5, "tp_atr": 3.0, "opposite_exit": False}
    a = Candidate("ml_lgbm", {"model_id": "ml_lgbm_EURUSD_H1_20261130T100000Z"}, ex)
    b = Candidate("ml_lgbm", {"model_id": "ml_lgbm_EURUSD_H1_20261201T100000Z"}, ex)
    c = Candidate("ml_lgbm", {"model_id": "ml_lgbm_GBPUSD_H1_20261201T100000Z"}, ex)
    assert a.key == b.key != c.key
