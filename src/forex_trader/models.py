"""Bridge message schemas (JSON over localhost HTTP). Validated strictly; unknown fields ignored."""
from __future__ import annotations

from pydantic import BaseModel, Field


class Bar(BaseModel):
    t: str            # bar open time, UTC ISO
    o: float
    h: float
    l: float
    c: float
    tv: int = 0       # tick volume
    sp: int = 0       # spread (points) as reported by broker


class MarketData(BaseModel):
    ea_id: str = ""
    symbol: str = Field(min_length=1, max_length=32)
    timeframe: str = "M15"
    server_time: str
    tick_time: str
    bid: float = Field(gt=0)
    ask: float = Field(gt=0)
    point: float = Field(gt=0)
    digits: int
    spread_points: float
    tick_size: float = Field(gt=0)
    tick_value: float = Field(gt=0)
    volume_min: float
    volume_max: float
    volume_step: float
    market_open: bool
    trade_allowed: bool
    bars: list[Bar] = Field(default_factory=list)


class PositionInfo(BaseModel):
    ticket: int
    symbol: str
    side: str
    volume: float
    price_open: float
    sl: float = 0.0
    tp: float = 0.0
    profit: float = 0.0
    magic: int = 0
    comment: str = ""
    time: str = ""


class AccountState(BaseModel):
    ea_id: str = ""
    login: int
    server: str
    company: str = ""
    name: str = ""
    currency: str
    trade_mode: str            # DEMO / CONTEST / REAL
    leverage: int = 0
    balance: float
    equity: float
    margin: float = 0.0
    margin_free: float
    trade_allowed: bool = False
    ea_trading_enabled: bool = False
    kill_switch: bool = False
    daily_loss_percent: float = 0.0
    drawdown_percent: float = 0.0
    positions: list[PositionInfo] = Field(default_factory=list)


class Heartbeat(BaseModel):
    ea_id: str = ""
    server_time: str = ""
    terminal_build: int = 0
    connected: bool = True
    logged_in: bool = False
    terminal_trade_allowed: bool = False   # "Algo Trading" button in the terminal toolbar
    mql_trade_allowed: bool = False        # "Allow Algo Trading" in EA properties
    status: str = ""


class ExecutionReport(BaseModel):
    report_id: str = Field(min_length=1, max_length=80)
    signal_id: str = Field(min_length=1, max_length=80)
    phase: str                 # OPEN / CLOSE / REJECT / PROTECT / VERIFY
    status: str                # OK / FAILED / REJECTED
    retcode: int = 0
    ticket: int = 0
    position_id: int = 0
    symbol: str = ""
    side: str = ""
    volume: float = 0.0
    price: float = 0.0
    sl: float = 0.0
    tp: float = 0.0
    profit: float = 0.0
    message: str = ""
    server_time: str = ""
