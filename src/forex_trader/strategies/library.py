"""Vectorised baseline strategies shared by the backtester and live/paper trading.

Every strategy maps a closed-bar OHLC frame (oldest first, columns open/high/low/close) to an int8 array:
+1 = BUY, -1 = SELL, 0 = no signal, decided at the close of bar i (entry at the next bar's open).
Only data up to bar i is used. These are technical baselines; no profitability is implied.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from forex_trader.features.indicators import atr, cross_down, cross_up, ema, rsi, sma


def _sig(buy: pd.Series, sell: pd.Series) -> np.ndarray:
    out = np.zeros(len(buy), dtype=np.int8)
    out[buy.fillna(False).to_numpy(bool)] = 1
    out[sell.fillna(False).to_numpy(bool)] = -1
    return out


def ma_crossover(df, fast=10, slow=30):
    f, s = sma(df["close"], fast), sma(df["close"], slow)
    return _sig(cross_up(f, s), cross_down(f, s))


def trend_pullback(df, fast=20, slow=100, level=40):
    """Trade RSI pullbacks in the direction of the EMA trend."""
    up, r = ema(df["close"], fast) > ema(df["close"], slow), rsi(df["close"], 14)
    return _sig(up & cross_up(r, level), ~up & cross_down(r, 100 - level))


def momentum(df, n=20, k=2.0):
    """Close-to-close change over n bars, in ATR units, crossing +-k."""
    z = (df["close"] - df["close"].shift(n)) / atr(df, 14)
    return _sig(cross_up(z, k), cross_down(z, -k))


def mean_reversion(df, n=20, k=2.0):
    """Close re-enters the Bollinger band from outside."""
    m, sd = sma(df["close"], n), df["close"].rolling(n, min_periods=n).std()
    return _sig(cross_up(df["close"], m - k * sd), cross_down(df["close"], m + k * sd))


def donchian_breakout(df, n=55):
    hi = df["high"].rolling(n, min_periods=n).max().shift(1)
    lo = df["low"].rolling(n, min_periods=n).min().shift(1)
    return _sig(cross_up(df["close"], hi), cross_down(df["close"], lo))


def volatility_breakout(df, k=1.5):
    """Unusually large bar body relative to ATR."""
    body, a = df["close"] - df["open"], atr(df, 14).shift(1)
    return _sig(body > k * a, body < -k * a)


def tsmom(df, n=60):
    """Time-series momentum: the sign of the n-bar return flips (classic trend following on H4/D1)."""
    r = df["close"] - df["close"].shift(n)
    return _sig(cross_up(r, 0.0), cross_down(r, 0.0))


STRATEGIES = {
    "ma_crossover": (ma_crossover, {"fast": [10, 20], "slow": [30, 50]}),
    "trend_pullback": (trend_pullback, {"fast": [20], "slow": [100], "level": [35, 40]}),
    "momentum": (momentum, {"n": [10, 20], "k": [1.5, 2.5]}),
    "mean_reversion": (mean_reversion, {"n": [20], "k": [2.0, 2.5]}),
    "donchian_breakout": (donchian_breakout, {"n": [20, 55]}),
    "volatility_breakout": (volatility_breakout, {"k": [1.5, 2.0]}),
    "tsmom": (tsmom, {"n": [20, 60, 120]}),
    "ma_trend": (ma_crossover, {"fast": [50], "slow": [200]}),
}
# Exit variants: stop / target in ATR(14) multiples of the signal bar, optional exit on an opposite signal.
EXITS = [{"sl_atr": 1.5, "tp_atr": 1.5, "opposite_exit": False},
         {"sl_atr": 1.5, "tp_atr": 3.0, "opposite_exit": False},
         {"sl_atr": 2.0, "tp_atr": 4.0, "opposite_exit": True},
         # trend riding: wide stop and target, exit on the opposite signal, 4x the usual time stop
         {"sl_atr": 3.0, "tp_atr": 9.0, "opposite_exit": True, "max_hold_mult": 4}]
MAX_LOOKBACK = 220   # bars needed before the first valid signal of any strategy above (SMA200)
MAX_HOLD = {"M1": 240, "M5": 288, "M15": 96, "M30": 96, "H1": 72, "H4": 30, "D1": 10}   # time stop, in bars


def max_hold_bars(tf: str, exits: dict | None = None) -> int:
    """Time stop of a candidate: the timeframe default times the exit variant's multiplier."""
    return int(MAX_HOLD.get(tf, 96) * ((exits or {}).get("max_hold_mult") or 1))


@dataclass(frozen=True)
class Candidate:
    strategy: str
    params: dict = field(default_factory=dict)
    exits: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        if self.strategy.startswith("ml_") and "model_id" in self.params:
            # stable identity across daily retraining (model id = <family>_<symbol>_<tf>_<run id>): paper results
            # and the one-position-per-candidate limit carry over to the retrained model
            p = "model=" + str(self.params["model_id"]).rsplit("_", 1)[0]
        else:
            p = ",".join(f"{k}={v}" for k, v in sorted(self.params.items()))
        e = ",".join(f"{k}={v}" for k, v in sorted(self.exits.items()))
        return f"{self.strategy}({p})[{e}]"

    def signals(self, df: pd.DataFrame) -> np.ndarray:
        if self.strategy.startswith("ml_"):   # registered, checksum-verified model artifact (forex_trader.ml)
            from forex_trader.ml.model import model_signals
            return model_signals(df, self.params["model_id"])
        return STRATEGIES[self.strategy][0](df, **self.params)


def candidate_grid() -> list[Candidate]:
    out = []
    for name, (_, grid) in STRATEGIES.items():
        keys = sorted(grid)
        for values in itertools.product(*(grid[k] for k in keys)):
            for ex in EXITS:
                out.append(Candidate(name, dict(zip(keys, values)), dict(ex)))
    return out
