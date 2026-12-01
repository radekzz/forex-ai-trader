import io
import zipfile

import numpy as np
import pandas as pd

from forex_trader.ml.news_features import NEWS_COLUMNS, news_features
from forex_trader.news.gdelt import aggregate


def _gdelt(days=150, seed=0):
    rng = np.random.default_rng(seed)
    d = pd.date_range("2020-01-01", periods=days, freq="D")
    rows = []
    for ccy in ("EUR", "USD"):
        for x in d:
            rows.append({"date": x, "currency": ccy, "n": int(rng.integers(500, 900)), "tone": rng.normal(-2, 0.3),
                         "goldstein": rng.normal(0.5, 0.2), "verbal_conflict": 0.1, "material_conflict": rng.uniform(0.1, 0.2)})
    return pd.DataFrame(rows)


def _bars(start="2020-01-01", n=150 * 6, freq="4h"):
    t = pd.date_range(start, periods=n, freq=freq, tz="UTC")
    return pd.DataFrame({"time": t, "open": 1.1, "high": 1.1, "low": 1.1, "close": 1.1, "spread_points": 5})


def test_news_features_use_only_published_days():
    g, bars = _gdelt(), _bars()
    f = news_features(bars, "EURUSD", g, 240)
    # change the aggregate of one day: only bars closing at least 2 days after that day may change
    g2 = g.copy()
    day = pd.Timestamp("2020-04-01")
    g2.loc[g2["date"] == day, "tone"] += 5
    f2 = news_features(bars, "EURUSD", g2, 240)
    close = bars["time"] + pd.Timedelta(minutes=240)
    before = (close < pd.Timestamp(day, tz="UTC") + pd.Timedelta(days=2)).to_numpy()
    pd.testing.assert_frame_equal(f[before], f2[before])
    assert not f.loc[~before, "news_tone_z"].equals(f2.loc[~before, "news_tone_z"])


def test_news_features_unknown_without_coverage_or_after_a_gap():
    g, bars = _gdelt(), _bars()
    assert news_features(bars, "GBPJPY", g, 240).isna().all().all()          # zones not in the data
    f = news_features(bars, "EURUSD", g, 240)
    assert f.iloc[:6 * 30]["news_tone_z"].isna().all()                     # warm-up of the trailing z-scores
    late = _bars("2020-06-15", 60)                                          # > 5 days after the last day
    assert news_features(late, "EURUSD", g, 240)[NEWS_COLUMNS].isna().all().all()


def test_aggregate_parses_numeric_columns_only():
    line = ["x"] * 58
    line[29], line[30], line[31], line[34], line[51] = "4", "-10", "3", "-5.5", "US"
    other = list(line); other[51] = "UK"; other[29] = "1"; other[34] = "2.0"
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr("d.export.CSV", "\t".join(line) + "\n" + "\t".join(other) + "\n")
    rows = {r["currency"]: r for r in aggregate(raw.getvalue())}
    assert rows["USD"]["n"] == 1 and rows["USD"]["tone"] == -5.5 and rows["USD"]["material_conflict"] == 1.0
    assert rows["GBP"]["tone"] == 2.0 and rows["JPY"]["n"] == 0
