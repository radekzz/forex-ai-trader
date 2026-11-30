"""Paper trading: virtual positions driven by live MT5 prices. No order ever reaches the broker.

Execution model (conservative, documented):
- Entry at the current ask (BUY) / bid (SELL) of the snapshot that delivered the signal bar.
- Exits are checked on every price snapshot (BUY exits on bid, SELL exits on ask) and on every
  closed bar that started strictly after the entry time (bars are bid-based; for SELL the bar's
  reported spread is added to approximate ask). If SL and TP are both inside the same bar,
  the Stop Loss is assumed to have been hit first.
- A Stop Loss that is gapped through fills at the worse observed price; a Take Profit fills at
  the TP level (never better).
- Positions still open after `max_hold_bars` are closed at market, but only while the market is open, so a
  position held over a weekend is closed at the first real price after the reopening gap.
- Known optimistic biases: inside the entry bar exits are only checked on sampled snapshots (the bar's
  high/low also contains pre-entry prices); MT5 bar spread is usually the bar's minimum spread, so the
  ask approximation for SELL exits on bars can underestimate Stop Loss hits.
- P&L is recorded in points and in R (multiples of the initial risk). The money estimate assumes
  `risk_per_trade_percent` of equity at entry was at risk, i.e. est_pnl = R * risk amount.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from forex_trader.config import Settings
from forex_trader.models import AccountState, MarketData
from forex_trader.persistence.db import Database
from forex_trader.risk.manager import RiskManager
from forex_trader.timeutil import iso, parse_iso

TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}


def paper_stats(db: Database) -> dict:
    closed = db.query("SELECT r_multiple, est_pnl FROM paper_trades WHERE status='CLOSED'")
    rs = [c["r_multiple"] for c in closed]
    gross_win, gross_loss = sum(r for r in rs if r > 0), -sum(r for r in rs if r <= 0)
    return {
        "closed_trades": len(rs),
        "win_rate": round(sum(r > 0 for r in rs) / len(rs), 3) if rs else None,
        "total_r": round(sum(rs), 2),
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "est_pnl": round(sum(c["est_pnl"] or 0 for c in closed), 2),
    }


class PaperTrader:
    def __init__(self, settings: Settings, db: Database, risk: RiskManager):
        self.s, self.db, self.risk = settings, db, risk

    # ---------------------------------------------------------------- queries
    def open_trades(self, symbol: str | None = None, candidate: str | None = None) -> list[dict]:
        if symbol and candidate:
            return self.db.query("SELECT * FROM paper_trades WHERE status='OPEN' AND symbol=? AND candidate=? ORDER BY id",
                                 (symbol, candidate))
        if symbol:
            return self.db.query("SELECT * FROM paper_trades WHERE status='OPEN' AND symbol=? ORDER BY id", (symbol,))
        return self.db.query("SELECT * FROM paper_trades WHERE status='OPEN' ORDER BY id")

    def candidate_stats(self, candidate: str) -> dict:
        r = self.db.one("SELECT COUNT(*) n, COALESCE(SUM(r_multiple),0) r, SUM(r_multiple > 0) w FROM paper_trades "
                        "WHERE status='CLOSED' AND candidate=?", (candidate,))
        o = self.db.one("SELECT COUNT(*) n FROM paper_trades WHERE status='OPEN' AND candidate=?", (candidate,))
        return {"closed": r["n"], "total_r": round(r["r"], 2), "wins": r["w"] or 0, "open": o["n"]}

    def degradation(self, candidate: str, oos_expectancy_r: float | None) -> str | None:
        """Forward results significantly worse than the backtest OOS expectancy -> reason (candidate is suspended).
        One-sided t-test of the closed paper trades' mean R against the OOS expectancy."""
        if oos_expectancy_r is None:
            return None
        rs = [r["r_multiple"] for r in self.db.query("SELECT r_multiple FROM paper_trades WHERE status='CLOSED' "
                                                     "AND candidate=? AND r_multiple IS NOT NULL", (candidate,))]
        n = len(rs)
        if n < self.s.paper.degradation_min_trades:
            return None
        mean = sum(rs) / n
        sd = (sum((x - mean) ** 2 for x in rs) / (n - 1)) ** 0.5
        t = (mean - oos_expectancy_r) / (sd / n ** 0.5) if sd > 0 else (0.0 if mean >= oos_expectancy_r else -99.0)
        if t < self.s.paper.degradation_t:
            return (f"degraded: paper {mean:+.3f} R over {n} trades vs backtest OOS {oos_expectancy_r:+.3f} R "
                    f"(t={t:.1f})")
        return None

    def stats(self) -> dict:
        return {**paper_stats(self.db), "open_trades": len(self.open_trades())}

    # ---------------------------------------------------------------- entries
    def on_signal(self, action: str, m: MarketData, account: AccountState | None, now: datetime,
                  strategy: str, reason: str, sl_points: int | None = None, tp_points: int | None = None,
                  timeframe: str | None = None, max_hold_bars: int | None = None,
                  extra_block: str | None = None) -> tuple[bool, str]:
        """Open a virtual position if risk checks pass. Returns (opened, explanation)."""
        cfg = self.s.strategy
        sl_points, tp_points = sl_points or cfg.sl_points, tp_points or cfg.tp_points
        # every forward-tested candidate is an independent virtual account (one position per symbol each)
        res = self.risk.check_entry(action, sl_points, tp_points, account, m, now,
                                    len(self.open_trades(m.symbol, strategy)), kind="PAPER")
        if extra_block:
            res.approved = False
            res.reasons.append(extra_block)
        if not res.approved:
            return False, "paper blocked: " + "; ".join(res.reasons)
        entry = m.ask if action == "BUY" else m.bid
        sign = 1 if action == "BUY" else -1
        sl = round(entry - sign * sl_points * m.point, m.digits)
        tp = round(entry + sign * tp_points * m.point, m.digits)
        equity = account.equity if account else 0.0
        self.db.insert("paper_trades", {
            "paper_id": uuid.uuid4().hex[:16], "symbol": m.symbol, "side": action, "strategy": strategy,
            "reason": reason, "open_time": iso(now), "open_price": entry, "sl": sl, "tp": tp,
            "sl_points": sl_points, "point": m.point, "timeframe": timeframe or m.timeframe,
            "candidate": strategy, "max_hold_bars": max_hold_bars or self.s.paper.max_hold_bars, "spread_at_open": m.spread_points,
            "volume": res.volume, "equity_at_open": equity,
            "risk_amount": round(equity * self.s.trading.risk_per_trade_percent / 100.0, 2),
            "status": "OPEN", "updated_at": iso(now)})
        return True, f"paper {action} opened at {entry} (SL {sl}, TP {tp})"

    # ------------------------------------------------------------------ exits
    def on_market(self, m: MarketData, now: datetime, news_exit: str | None = None,
                  news_exit_candidates: set[str] | None = None) -> None:
        """news_exit: reason text when a high-impact event for this symbol is imminent (close at market).
        news_exit_candidates: if given, only trades of these candidates are closed for news."""
        for t in self.open_trades(m.symbol):
            exit_ = self._check_bars(t, m) or self._check_tick(t, m)
            detail = None
            if exit_ is None and m.market_open and self._expired(t, m, now):
                exit_ = (self._market_exit(t, m), "MAX_HOLD")
            if exit_ is None and m.market_open and news_exit and (
                    news_exit_candidates is None or t.get("candidate") in news_exit_candidates):
                exit_, detail = (self._market_exit(t, m), "NEWS"), news_exit
            if exit_:
                self._close(t, exit_[0], exit_[1], now, detail)

    def close_at_market(self, t: dict, m: MarketData, now: datetime, why: str, detail: str | None = None) -> None:
        self._close(t, self._market_exit(t, m), why, now, detail)

    @staticmethod
    def _market_exit(t: dict, m: MarketData) -> float:
        return m.bid if t["side"] == "BUY" else m.ask

    def _check_tick(self, t: dict, m: MarketData) -> tuple[float, str] | None:
        if t["side"] == "BUY":
            if m.bid <= t["sl"]:
                return min(m.bid, t["sl"]), "SL"
            if m.bid >= t["tp"]:
                return t["tp"], "TP"
        else:
            if m.ask >= t["sl"]:
                return max(m.ask, t["sl"]), "SL"
            if m.ask <= t["tp"]:
                return t["tp"], "TP"
        return None

    def _check_bars(self, t: dict, m: MarketData) -> tuple[float, str] | None:
        opened = parse_iso(t["open_time"])
        for b in m.bars:
            if parse_iso(b.t) <= opened:   # bar contains prices from before the entry
                continue
            if t["side"] == "BUY":
                hit_sl, hit_tp = b.l <= t["sl"], b.h >= t["tp"]
                gap_fill = min(b.o, t["sl"])
            else:
                spread = b.sp * m.point
                hit_sl, hit_tp = b.h + spread >= t["sl"], b.l + spread <= t["tp"]
                gap_fill = max(b.o + spread, t["sl"])
            if hit_sl:                     # SL first when both are inside the same bar (conservative)
                return gap_fill, "SL"
            if hit_tp:
                return t["tp"], "TP"
        return None

    def _expired(self, t: dict, m: MarketData, now: datetime) -> bool:
        tf = t.get("timeframe") or self.s.strategy.timeframe
        bars = t.get("max_hold_bars") or self.s.paper.max_hold_bars
        return now - parse_iso(t["open_time"]) >= timedelta(minutes=TF_MINUTES.get(tf, 15) * bars)

    def _close(self, t: dict, price: float, why: str, now: datetime, detail: str | None = None) -> None:
        sign = 1 if t["side"] == "BUY" else -1
        pnl_points = round(sign * (price - t["open_price"]) / t["point"], 1)
        r = round(pnl_points / t["sl_points"], 3) if t["sl_points"] else 0.0
        self.db.execute(
            "UPDATE paper_trades SET status='CLOSED', close_time=?, close_price=?, exit_reason=?, exit_detail=?, "
            "pnl_points=?, r_multiple=?, est_pnl=?, updated_at=? WHERE id=? AND status='OPEN'",
            (iso(now), price, why, detail, pnl_points, r, round(r * (t["risk_amount"] or 0), 2), iso(now), t["id"]))

    def unrealized(self, t: dict, m: MarketData | None) -> dict:
        if m is None:
            return {}
        sign = 1 if t["side"] == "BUY" else -1
        px = m.bid if t["side"] == "BUY" else m.ask
        pts = round(sign * (px - t["open_price"]) / t["point"], 1)
        r = pts / t["sl_points"] if t["sl_points"] else 0.0
        return {"price": px, "pnl_points": pts, "r_multiple": round(r, 3), "est_pnl": round(r * (t["risk_amount"] or 0), 2)}
