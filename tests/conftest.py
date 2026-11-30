from datetime import datetime, timedelta, timezone

import pytest

from forex_trader.config import Settings
from forex_trader.execution.engine import Engine
from forex_trader.models import AccountState, Bar, MarketData, PositionInfo
from forex_trader.persistence.db import Database
from forex_trader.timeutil import iso

NOW = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
TOKEN = "t" * 32


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.app.bars_parquet_dir = str(tmp_path / "bars")
    s.paper.selection_file = str(tmp_path / "selection.json")   # no research run unless a test writes one
    s.news.enabled = False                                        # news rules are tested explicitly
    s.regimes.enabled = False                                     # regime rules are tested explicitly
    return s


@pytest.fixture
def db():
    return Database(":memory:")


@pytest.fixture
def engine(settings, db):
    return Engine(settings, db)


def make_account(trade_mode="DEMO", equity=10_000.0, positions=None, **kw) -> AccountState:
    return AccountState(login=123, server="MetaQuotes-Demo", currency="EUR", trade_mode=trade_mode,
                        balance=equity, equity=equity, margin_free=equity, trade_allowed=True,
                        ea_trading_enabled=True, positions=positions or [], **kw)


def make_market(now=NOW, spread=12.0, market_open=True, closes=None, symbol="EURUSD") -> MarketData:
    bars = []
    if closes:
        start = now - timedelta(minutes=15 * len(closes))
        bars = [Bar(t=iso(start + timedelta(minutes=15 * i)), o=c, h=c + 0.0005, l=c - 0.0005, c=c)
                for i, c in enumerate(closes)]
    return MarketData(symbol=symbol, server_time=iso(now), tick_time=iso(now), bid=1.1000, ask=1.10012,
                      point=0.00001, digits=5, spread_points=spread, tick_size=0.00001, tick_value=0.86,
                      volume_min=0.01, volume_max=100, volume_step=0.01, market_open=market_open,
                      trade_allowed=True, bars=bars)


def smoke_position(signal_id: str) -> PositionInfo:
    return PositionInfo(ticket=1, symbol="EURUSD", side="BUY", volume=0.01, price_open=1.1, sl=1.098, tp=1.102,
                        magic=26112701, comment=f"FAT-SMK-{signal_id}")
