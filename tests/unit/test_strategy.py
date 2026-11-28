import pandas as pd
import pytest

from forex_trader.strategies.ma_crossover import MovingAverageCrossover


def frame(closes):
    return pd.DataFrame({"t": [f"2026-01-01T00:{i:02d}:00Z" for i in range(len(closes))], "c": closes})


def test_insufficient_bars_hold():
    assert MovingAverageCrossover(3, 5).evaluate(frame([1.0] * 5)).action == "HOLD"


def test_bullish_crossover_buy():
    closes = [1.10] * 10 + [1.09] * 4 + [1.12]
    assert MovingAverageCrossover(2, 5).evaluate(frame(closes)).action == "BUY"


def test_bearish_crossover_sell():
    closes = [1.10] * 10 + [1.11] * 4 + [1.08]
    assert MovingAverageCrossover(2, 5).evaluate(frame(closes)).action == "SELL"


def test_flat_hold():
    assert MovingAverageCrossover(2, 5).evaluate(frame([1.1] * 20)).action == "HOLD"


def test_uses_only_supplied_closed_bars():
    """No look-ahead: result depends only on the last supplied (closed) bar."""
    closes = [1.10] * 10 + [1.09] * 4 + [1.12]
    s = MovingAverageCrossover(2, 5)
    assert s.evaluate(frame(closes)).bar_time == frame(closes)["t"].iloc[-1]


def test_invalid_periods():
    with pytest.raises(ValueError):
        MovingAverageCrossover(5, 5)
