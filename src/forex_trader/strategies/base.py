from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import pandas as pd


@dataclass(frozen=True)
class CandidateSignal:
    action: str          # BUY / SELL / HOLD
    reason: str
    bar_time: str | None = None


class Strategy(Protocol):
    name: str

    def evaluate(self, bars: pd.DataFrame) -> CandidateSignal:
        """bars: closed candles only, oldest first, columns t,o,h,l,c."""
        ...
