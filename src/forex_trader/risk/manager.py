"""Python-side risk checks. The Expert Advisor enforces its own limits independently;
this layer can only be *more* restrictive, never override the EA."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from forex_trader.config import TradingCfg
from forex_trader.models import AccountState, MarketData
from forex_trader.timeutil import parse_iso


@dataclass
class RiskResult:
    approved: bool
    reasons: list[str] = field(default_factory=list)
    volume: float = 0.0


def position_size(equity: float, risk_percent: float, sl_points: float, point: float,
                  tick_size: float, tick_value: float, vol_min: float, vol_max: float,
                  vol_step: float) -> tuple[float, str]:
    """Volume whose loss at SL does not exceed equity*risk%. Returns (0, reason) if impossible."""
    if min(equity, risk_percent, sl_points, point, tick_size, tick_value, vol_step) <= 0:
        return 0.0, "invalid sizing inputs"
    risk_money = equity * risk_percent / 100.0
    loss_per_lot = (sl_points * point / tick_size) * tick_value
    raw = risk_money / loss_per_lot
    vol = math.floor(raw / vol_step + 1e-9) * vol_step
    vol = min(vol, vol_max)
    vol = round(vol, 8)
    if vol < vol_min - 1e-12:
        return 0.0, f"minimum volume {vol_min} exceeds risk budget (max {raw:.4f} lots)"
    return vol, "ok"


class RiskManager:
    def __init__(self, cfg: TradingCfg, stale_seconds: int = 30):
        self.cfg = cfg
        self.stale_seconds = stale_seconds

    def check_entry(self, action: str, sl_points: int, tp_points: int, account: AccountState | None,
                    market: MarketData | None, now: datetime, own_positions: int,
                    kind: str = "STRATEGY") -> RiskResult:
        r: list[str] = []
        if action not in ("BUY", "SELL"):
            r.append(f"invalid action {action}")
        if kind == "STRATEGY" and not self.cfg.enabled:
            r.append("strategy trading disabled in config")
        if account is None:
            r.append("no account state")
        else:
            if account.trade_mode != "DEMO":
                r.append(f"account is not DEMO ({account.trade_mode})")
            if account.kill_switch:
                r.append("EA kill switch active")
            if account.daily_loss_percent >= self.cfg.max_daily_loss_percent:
                r.append("daily loss limit reached")
            if account.drawdown_percent >= self.cfg.max_total_drawdown_percent:
                r.append("total drawdown limit reached")
        if market is None:
            r.append("no market data")
        else:
            age = (now - parse_iso(market.server_time)).total_seconds()
            if age > self.stale_seconds:
                r.append(f"stale market data ({age:.0f}s)")
            if not market.market_open:
                r.append("market closed")
            if not market.trade_allowed:
                r.append("symbol trading not allowed")
            if market.spread_points > self.cfg.max_spread_points:
                r.append(f"spread {market.spread_points} > {self.cfg.max_spread_points}")
        if self.cfg.require_stop_loss and sl_points <= 0:
            r.append("stop loss required")
        if self.cfg.require_take_profit and tp_points <= 0:
            r.append("take profit required")
        if own_positions >= self.cfg.max_open_positions:
            r.append("max open positions reached")
        vol = 0.0
        if account is not None and market is not None and sl_points > 0:
            vol, why = position_size(account.equity, self.cfg.risk_per_trade_percent, sl_points,
                                     market.point, market.tick_size, market.tick_value,
                                     market.volume_min, market.volume_max, market.volume_step)
            if vol <= 0:
                r.append(why)
        return RiskResult(not r, r, vol)
