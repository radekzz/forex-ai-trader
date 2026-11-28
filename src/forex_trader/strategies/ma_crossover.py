"""Simple moving-average crossover. A technical baseline only; profitability is NOT claimed."""
from __future__ import annotations

import pandas as pd

from forex_trader.strategies.base import CandidateSignal


class MovingAverageCrossover:
    name = "ma_crossover"

    def __init__(self, fast: int = 10, slow: int = 30):
        if not 0 < fast < slow:
            raise ValueError("require 0 < fast < slow")
        self.fast, self.slow = fast, slow

    def evaluate(self, bars: pd.DataFrame) -> CandidateSignal:
        if len(bars) < self.slow + 1:
            return CandidateSignal("HOLD", f"insufficient bars ({len(bars)} < {self.slow + 1})")
        close = bars["c"].astype(float)
        fast = close.rolling(self.fast).mean()
        slow = close.rolling(self.slow).mean()
        prev_diff = fast.iloc[-2] - slow.iloc[-2]
        diff = fast.iloc[-1] - slow.iloc[-1]
        bar_time = str(bars["t"].iloc[-1])
        if prev_diff <= 0 < diff:
            return CandidateSignal("BUY", "fast SMA crossed above slow SMA", bar_time)
        if prev_diff >= 0 > diff:
            return CandidateSignal("SELL", "fast SMA crossed below slow SMA", bar_time)
        return CandidateSignal("HOLD", "no crossover", bar_time)
