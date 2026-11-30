import numpy as np
import pandas as pd

from forex_trader.backtesting.engine import Costs
from forex_trader.market_data.rates import rates_on
from forex_trader.research.carry import carry_trades

RATES = pd.DataFrame({"date": pd.to_datetime(["2020-01-01", "2020-01-01", "2020-06-01"], utc=True),
                      "currency": ["AUD", "JPY", "AUD"], "rate": [5.0, 0.0, 1.0]})


def test_rate_is_used_only_from_the_day_after_publication():
    t = pd.Series(pd.to_datetime(["2019-12-31", "2020-01-01", "2020-01-02", "2020-06-01", "2020-06-02"], utc=True))
    r = rates_on(RATES, t, "AUD")
    assert np.isnan(r[0]) and np.isnan(r[1]) and r[2] == 5.0 and r[3] == 5.0 and r[4] == 1.0


def test_carry_is_earned_by_the_high_yielder_and_reduced_by_markup():
    t = pd.date_range("2020-01-02", periods=300, freq="1D", tz="UTC")
    px = np.full(300, 100.0)
    f = pd.DataFrame({"time": t, "open": px, "high": px + 0.5, "low": px - 0.5, "close": px, "spread_points": 0})
    zero = Costs(0, 0, 0)
    tr = carry_trades(f, "AUDJPY", RATES, thr=0.5, hold=21, costs=zero, markup=0.0)
    spot = carry_trades(f, "AUDJPY", RATES, thr=0.5, hold=21, costs=zero, markup=0.0, with_carry=False)
    assert len(tr) and (tr["r"].iloc[:3] > 0).all() and (spot["r"].abs() < 1e-9).all()   # flat prices: pure carry
    worse = carry_trades(f, "AUDJPY", RATES, thr=0.5, hold=21, costs=zero, markup=2.0)
    assert (worse["r"].iloc[:3] < tr["r"].iloc[:3]).all()
