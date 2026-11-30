import numpy as np
import pandas as pd

from forex_trader.ml.macro import macro_features

RATES = pd.DataFrame({"date": pd.to_datetime(["2020-01-01", "2020-01-01", "2020-03-10"], utc=True),
                      "currency": ["USD", "EUR", "USD"], "rate": [2.0, 0.0, 0.5]})
EVENTS = pd.DataFrame({"currency": ["USD", "EUR", "USD", "EUR", "JPY"],   # first two: calendar coverage starts 2019
                       "time": pd.to_datetime(["2019-01-02 13:30", "2019-01-02 09:00", "2020-03-10 12:30",
                                               "2020-03-10 15:00", "2020-03-10 13:00"], utc=True)})


def frame(start, n, freq="1h"):
    t = pd.date_range(start, periods=n, freq=freq, tz="UTC")
    return pd.DataFrame({"time": t, "open": 1.1, "high": 1.1, "low": 1.1, "close": 1.1})


def test_rate_differential_uses_only_published_rates():
    f = macro_features(frame("2020-03-10 00:00", 48), "EURUSD", RATES, EVENTS, 60)
    # USD cut published 03-10 is used only after 7 days (BIS publication delay); EURUSD diff = EUR - USD
    assert f["rate_diff"].iloc[0] == -2.0 and f["rate_diff"].iloc[-1] == -2.0   # 7-day publication lag


def test_calendar_timing_relative_to_bar_close():
    f = macro_features(frame("2020-03-10 10:00", 8), "EURUSD", RATES, EVENTS, 60)
    # bar 10:00-11:00 closes 11:00 -> next USD/EUR release 12:30 in 1.5 h; JPY event ignored for EURUSD
    assert f["hours_to_next_high"].iloc[0] == 1.5 and f["n_high_24h"].iloc[0] == 0
    # bar 12:00-13:00 closes 13:00 -> the 12:30 release is past (0.5 h ago), next 15:00 in 2 h
    row = f.iloc[2]
    assert row["hours_since_high"] == 0.5 and row["hours_to_next_high"] == 2.0 and row["n_high_24h"] == 1


def test_features_are_causal():
    big = frame("2020-03-01", 400)
    full, cut = macro_features(big, "EURUSD", RATES, EVENTS, 60), macro_features(big.iloc[:200], "EURUSD", RATES, EVENTS, 60)
    np.testing.assert_allclose(full.iloc[:200].to_numpy(), cut.to_numpy())


def test_rate_change_after_lag_and_missing_calendar_currency_is_unknown():
    f = macro_features(frame("2020-03-16 00:00", 72), "EURUSD", RATES, EVENTS, 60)
    assert f["rate_diff"].iloc[-1] == -0.5                     # 03-10 cut usable from 03-17
    g = macro_features(frame("2020-03-10 10:00", 4), "AUDUSD", RATES, EVENTS, 60)
    assert g["hours_to_next_high"].isna().all()                # AUD has no calendar history -> NaN, not "quiet"
