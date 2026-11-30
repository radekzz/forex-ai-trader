import json

import numpy as np
import pandas as pd

from forex_trader.features.indicators import adx
from forex_trader.regimes.detector import allowed_regimes, at_decisions, detect, is_allowed
from tests.conftest import NOW, make_account, make_market
from tests.unit.test_news_selection import UP_CROSS, sel_entry, write_selection


def frame(close, rng_=0.0004):
    c = np.asarray(close, float)
    o = np.r_[c[0], c[:-1]]
    t = pd.date_range("2025-01-06", periods=len(c), freq="1h", tz="UTC")
    return pd.DataFrame({"time": t, "open": o, "high": np.maximum(o, c) + rng_, "low": np.minimum(o, c) - rng_, "close": c})


def test_trend_volatility_and_abnormal_bar():
    rng = np.random.default_rng(2)
    up = frame(1.1 + np.arange(400) * 0.0005 + rng.normal(0, 0.0001, 400))
    r = detect(up)
    assert r["trend"].iloc[:20].eq("UNKNOWN").all() and r["trend"].iloc[-1] == "UPTREND"
    assert detect(frame(1.3 - np.arange(400) * 0.0005))["trend"].iloc[-1] == "DOWNTREND"
    side = frame(1.1 + 0.002 * np.sin(np.arange(400) / 3) + rng.normal(0, 0.0003, 400))
    assert detect(side)["trend"].iloc[-1] == "SIDEWAYS"
    shock = list(1.1 + rng.normal(0, 0.0003, 399)) + [1.13]
    assert detect(frame(shock))["vol"].iloc[-1] == "ABNORMAL_VOL"
    calm = frame(list(1.1 + rng.normal(0, 0.001, 300)) + list(1.1 + rng.normal(0, 0.00002, 100)), rng_=0.00001)
    assert detect(calm)["vol"].iloc[-1] == "LOW_VOL"


def test_detection_is_causal_and_matches_on_the_live_window():
    rng = np.random.default_rng(4)
    df = frame(1.1 + np.cumsum(rng.normal(0, 0.0006, 1500)))
    full, cut = detect(df), detect(df.iloc[:900].copy())
    assert (full.iloc[:900] == cut).all().all()
    live = detect(df.iloc[-300:].reset_index(drop=True))     # EA streams 300 bars
    agree = (live.iloc[-50:].to_numpy() == full.iloc[-50:].to_numpy()).all(axis=1).mean()
    assert agree >= 0.95
    assert adx(df).iloc[-1] > 0


def test_allowed_regimes_need_evidence_to_exclude():
    tr = pd.DataFrame({"r": [-1.0] * 12 + [1.0] * 12 + [-1.0] * 3})
    regs = pd.DataFrame({"trend": ["UPTREND"] * 12 + ["DOWNTREND"] * 12 + ["SIDEWAYS"] * 3,
                         "vol": ["LOW_VOL", "NORMAL_VOL", "HIGH_VOL"] * 9})   # 9 per vol regime: no evidence
    a = allowed_regimes(tr, regs, 10)
    assert a["trend"] == ["DOWNTREND", "SIDEWAYS"]                # SIDEWAYS: only 3 trades -> not excluded
    assert is_allowed("DOWNTREND", "NORMAL_VOL", a) and not is_allowed("UPTREND", "NORMAL_VOL", a)
    assert not is_allowed("DOWNTREND", "ABNORMAL_VOL", a) and is_allowed("UPTREND", "HIGH_VOL", None)


def test_regime_at_decision_bar_not_entry_bar():
    df = frame(np.linspace(1.1, 1.2, 10))
    reg = pd.DataFrame({"trend": list("abcdefghij"), "vol": list("ABCDEFGHIJ")})
    trades = pd.DataFrame({"entry_time": [df["time"].iloc[5]], "r": [1.0]})
    assert at_decisions(trades, df, reg)["trend"].iloc[0] == "e"


def test_live_abnormal_bar_blocks_entries_and_regime_is_reported(engine, db, settings):
    settings.regimes.enabled = True
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)    # last bar jumps 600 points: abnormal
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 0
    assert "abnormal volatility" in db.one("SELECT reason FROM decisions ORDER BY id DESC")["reason"]
    assert engine.status()["regimes"]["EURUSD M15"]["vol"] == "ABNORMAL_VOL"


def test_live_regime_filter_only_for_candidates_that_have_one(engine, db, settings):
    settings.regimes.enabled = True
    settings.regimes.block_abnormal_volatility = False
    entry = sel_entry("ma_crossover", {"fast": 10, "slow": 30})
    entry["regime_filter"] = {"trend": ["DOWNTREND"], "vol": ["LOW_VOL", "NORMAL_VOL", "HIGH_VOL"]}
    write_selection(settings, {"EURUSD": [entry]})
    engine.on_account_state(make_account(), NOW)
    engine.on_market_data(make_market(closes=UP_CROSS), NOW)
    assert db.one("SELECT COUNT(*) n FROM paper_trades")["n"] == 0
    assert "regime filter" in db.one("SELECT reason FROM decisions ORDER BY id DESC")["reason"]
    payload = json.loads(db.one("SELECT payload FROM decisions ORDER BY id DESC")["payload"])
    assert payload["regime"]["trend"] == "UNKNOWN"     # flat fixture: ADX undefined -> a filtered candidate stays out
