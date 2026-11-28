"""Trading engine: ingests EA messages, evaluates strategy, applies risk checks,
queues signals and runs the one-time demo smoke-test state machine."""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from forex_trader.config import Settings
from forex_trader.models import AccountState, ExecutionReport, Heartbeat, MarketData
from forex_trader.persistence.db import Database
from forex_trader.risk.manager import RiskManager
from forex_trader.strategies.ma_crossover import MovingAverageCrossover
from forex_trader.timeutil import iso, parse_iso, utcnow

log = logging.getLogger("engine")

SMOKE_PREFIX = "FAT-SMK-"
STRATEGY_PREFIX = "FAT-STR-"
ACTIVE_SMOKE = ("ARMED", "SIGNAL_ISSUED", "OPENED")
SMOKE_MAX_ATTEMPTS = 10
SMOKE_RETRY_SECONDS = 60
SMOKE_CLOSE_GRACE_SECONDS = 180   # OPENED but position gone and no CLOSE report -> closed externally


def new_signal_id() -> str:
    return uuid.uuid4().hex[:16]


class Engine:
    def __init__(self, settings: Settings, db: Database):
        self.s = settings
        self.db = db
        self.risk = RiskManager(settings.trading, settings.api.stale_market_data_seconds)
        self.strategy = MovingAverageCrossover(settings.strategy.fast_period, settings.strategy.slow_period)
        self.account: AccountState | None = None
        self.market: dict[str, MarketData] = {}
        self.last_heartbeat: datetime | None = None
        self._last_bar: dict[str, str] = {}
        self._last_smoke_block: str | None = None
        self._lock = threading.RLock()
        db.record_config(settings.version_hash(), settings.model_dump())

    # ------------------------------------------------------------------ ingest
    def on_heartbeat(self, hb: Heartbeat, now: datetime | None = None) -> None:
        now = now or utcnow()
        self.last_heartbeat = now
        self.db.insert("heartbeats", {"ts": iso(now), "source": hb.ea_id or "ea", "payload": hb.model_dump()})

    def on_account_state(self, a: AccountState, now: datetime | None = None) -> None:
        now = now or utcnow()
        with self._lock:
            self.account = a
            self.db.insert("account_snapshots", {
                "ts": iso(now), "login": a.login, "server": a.server, "trade_mode": a.trade_mode,
                "currency": a.currency, "balance": a.balance, "equity": a.equity,
                "margin_free": a.margin_free, "payload": a.model_dump()})
            if (a.trade_mode == "DEMO" and self.s.smoke_test.auto_arm_on_first_demo_account
                    and self.smoke_state().get("status") == "IDLE"
                    and self.db.one("SELECT COUNT(*) n FROM smoke_tests")["n"] == 0):
                self.arm_smoke_test(now)
            self._reconcile_smoke(now)

    def on_market_data(self, m: MarketData, now: datetime | None = None) -> None:
        now = now or utcnow()
        with self._lock:
            prev = self.market.get(m.symbol)
            self.market[m.symbol] = m
            if prev is None or prev.tick_time != m.tick_time:
                self.db.insert("market_snapshots", {
                    "ts": iso(now), "symbol": m.symbol, "tick_time": m.tick_time, "bid": m.bid,
                    "ask": m.ask, "spread_points": m.spread_points, "market_open": int(m.market_open),
                    "payload": {k: v for k, v in m.model_dump().items() if k != "bars"}})
            if m.bars:
                self._evaluate_strategy(m, now)
            self._smoke_step(m, now)

    # --------------------------------------------------------------- strategy
    def _evaluate_strategy(self, m: MarketData, now: datetime) -> None:
        last_t = m.bars[-1].t
        if self._last_bar.get(m.symbol) == last_t:
            return
        self._last_bar[m.symbol] = last_t
        bars = pd.DataFrame([b.model_dump() for b in m.bars])
        self._persist_bars(m.symbol, m.timeframe, bars)
        cand = self.strategy.evaluate(bars)
        emitted = 0
        reason = cand.reason
        if cand.action in ("BUY", "SELL"):
            sid = new_signal_id()
            res = self.risk.check_entry(cand.action, self.s.strategy.sl_points, self.s.strategy.tp_points,
                                        self.account, m, now, self._own_positions(), kind="STRATEGY")
            self.db.insert("risk_decisions", {"ts": iso(now), "signal_id": sid, "approved": int(res.approved),
                                              "reasons": res.reasons, "payload": {"volume": res.volume, "kind": "STRATEGY"}})
            if res.approved:
                self._create_signal(sid, m.symbol, cand.action, "STRATEGY", self.s.strategy.sl_points,
                                    self.s.strategy.tp_points, 0, cand.reason, now)
                emitted = 1
            else:
                reason += " | blocked: " + "; ".join(res.reasons)
        self.db.insert("decisions", {"ts": iso(now), "symbol": m.symbol, "strategy": self.strategy.name,
                                     "bar_time": cand.bar_time, "action": cand.action, "reason": reason,
                                     "emitted": emitted, "payload": {"bars": len(bars)}})

    def _persist_bars(self, symbol: str, timeframe: str, bars: pd.DataFrame) -> None:
        try:
            d = self.s.path(self.s.app.bars_parquet_dir)
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"{symbol}_{timeframe}.parquet"
            df = bars.copy()
            df["source"] = "mt5_bridge"
            if f.exists():
                df = pd.concat([pd.read_parquet(f), df])
            df = df.drop_duplicates("t", keep="last").sort_values("t")
            df.to_parquet(f, index=False)
        except Exception as e:  # persistence failure must not break the bridge
            self.db.log_error("persist_bars", str(e))

    def _own_positions(self, prefix: str = "FAT-") -> int:
        if not self.account:
            return 0
        return sum(1 for p in self.account.positions if p.comment.startswith(prefix))

    # ---------------------------------------------------------------- signals
    def _create_signal(self, sid: str, symbol: str, action: str, kind: str, sl: int, tp: int,
                       hold: int, reason: str, now: datetime) -> None:
        self.db.insert("signals", {
            "signal_id": sid, "created_at": iso(now),
            "expires_at": iso(now + timedelta(seconds=self.s.api.signal_ttl_seconds)),
            "symbol": symbol, "action": action, "kind": kind, "sl_points": sl, "tp_points": tp,
            "hold_seconds": hold, "reason": reason, "status": "PENDING", "updated_at": iso(now)})

    def pending_signals(self, symbol: str, now: datetime | None = None) -> list[dict]:
        now = now or utcnow()
        with self._lock:
            self.db.execute("UPDATE signals SET status='EXPIRED', updated_at=? WHERE status IN ('PENDING','DELIVERED') "
                            "AND expires_at < ?", (iso(now), iso(now)))
            rows = self.db.query("SELECT * FROM signals WHERE symbol=? AND status IN ('PENDING','DELIVERED') "
                                 "ORDER BY created_at", (symbol,))
            for r in rows:
                if r["status"] == "PENDING":
                    self.db.execute("UPDATE signals SET status='DELIVERED', delivered_at=?, updated_at=? WHERE signal_id=?",
                                    (iso(now), iso(now), r["signal_id"]))
            return [{
                "signal_id": r["signal_id"], "symbol": r["symbol"], "action": r["action"], "kind": r["kind"],
                "sl_points": r["sl_points"], "tp_points": r["tp_points"], "hold_seconds": r["hold_seconds"],
                "created_ts": int(parse_iso(r["created_at"]).timestamp()),
                "expires_ts": int(parse_iso(r["expires_at"]).timestamp()),
                "comment": (SMOKE_PREFIX if r["kind"] == "SMOKE_TEST" else STRATEGY_PREFIX) + r["signal_id"],
            } for r in rows]

    # ------------------------------------------------------------- execution
    def on_execution_report(self, rep: ExecutionReport, now: datetime | None = None) -> bool:
        """Returns False when the report was a duplicate (idempotent handling)."""
        now = now or utcnow()
        with self._lock, self.db.transaction():
            inserted = self.db.insert("execution_reports", {
                "ts": iso(now), "report_id": rep.report_id, "signal_id": rep.signal_id, "phase": rep.phase,
                "status": rep.status, "retcode": rep.retcode, "ticket": rep.ticket, "position_id": rep.position_id,
                "symbol": rep.symbol, "side": rep.side, "volume": rep.volume, "price": rep.price, "sl": rep.sl,
                "tp": rep.tp, "profit": rep.profit, "message": rep.message, "payload": rep.model_dump()},
                or_ignore=True)
            if not inserted:
                return False
            ok = rep.status == "OK"
            if rep.phase == "OPEN" and ok:
                self.db.execute(
                    "INSERT OR REPLACE INTO positions(position_id,signal_id,symbol,side,volume,open_time,open_price,"
                    "sl,tp,status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (rep.position_id, rep.signal_id, rep.symbol, rep.side, rep.volume, rep.server_time or iso(now),
                     rep.price, rep.sl, rep.tp, "OPEN", iso(now)))
            elif rep.phase == "CLOSE" and ok:
                self.db.execute("UPDATE positions SET close_time=?, close_price=?, profit=?, status='CLOSED', updated_at=? "
                                "WHERE position_id=?", (rep.server_time or iso(now), rep.price, rep.profit, iso(now),
                                                        rep.position_id))
            new_status = {"OPEN": "EXECUTED", "CLOSE": "CLOSED"}.get(rep.phase, "EXECUTED") if ok else "REJECTED"
            self.db.execute("UPDATE signals SET status=?, updated_at=? WHERE signal_id=?", (new_status, iso(now), rep.signal_id))
            if not ok:
                self.db.log_error("execution", f"{rep.phase} {rep.status} retcode={rep.retcode}: {rep.message}", rep.model_dump())
            self._smoke_on_report(rep, now)
            return True

    # ------------------------------------------------------------- smoke test
    def smoke_state(self) -> dict:
        return self.db.get_state("smoke_test", {"status": "IDLE"})

    def arm_smoke_test(self, now: datetime | None = None) -> dict:
        now = now or utcnow()
        with self._lock:
            st = self.smoke_state()
            if st.get("status") in ACTIVE_SMOKE:
                return st
            st = {"status": "ARMED", "armed_at": iso(now), "signal_id": None, "history": []}
            self.db.insert("smoke_tests", {"armed_at": iso(now), "status": "ARMED"})
            self.db.set_state("smoke_test", st)
            self._last_smoke_block = None
            return st

    def disarm_smoke_test(self, status: str, summary: str, now: datetime) -> None:
        st = self.smoke_state()
        st.update(status=status, finished_at=iso(now), summary=summary)
        self.db.set_state("smoke_test", st)
        self.db.execute("UPDATE smoke_tests SET status=?, finished_at=?, summary=?, signal_id=? "
                        "WHERE id=(SELECT MAX(id) FROM smoke_tests)", (status, iso(now), summary, st.get("signal_id")))

    def _smoke_step(self, m: MarketData, now: datetime) -> None:
        st = self.smoke_state()
        cfg = self.s.smoke_test
        if st.get("status") != "ARMED" or m.symbol != cfg.symbol:
            return
        if st.get("retry_after") and now < parse_iso(st["retry_after"]):
            return
        res = self.risk.check_entry(cfg.direction, cfg.sl_points, cfg.tp_points, self.account, m, now,
                                    self._own_positions(), kind="SMOKE_TEST")
        if self._own_positions(SMOKE_PREFIX):
            res.approved = False
            res.reasons.append("previous smoke-test position still open")
        if not res.approved:
            key = "; ".join(res.reasons)
            if key != self._last_smoke_block:  # record only changes to avoid log spam
                self._last_smoke_block = key
                self.db.insert("risk_decisions", {"ts": iso(now), "signal_id": None, "approved": 0,
                                                  "reasons": res.reasons, "payload": {"kind": "SMOKE_TEST"}})
            return
        sid = new_signal_id()
        self.db.insert("risk_decisions", {"ts": iso(now), "signal_id": sid, "approved": 1, "reasons": [],
                                          "payload": {"kind": "SMOKE_TEST", "python_volume": res.volume}})
        self._create_signal(sid, m.symbol, cfg.direction, "SMOKE_TEST", cfg.sl_points, cfg.tp_points,
                            cfg.hold_seconds, "one-time demo smoke test", now)
        st.update(status="SIGNAL_ISSUED", signal_id=sid, issued_at=iso(now))
        self.db.set_state("smoke_test", st)

    def _reconcile_smoke(self, now: datetime) -> None:
        """Recover from lost messages using broker state reported in account snapshots."""
        st = self.smoke_state()
        positions = self.account.positions if self.account else []
        if st.get("status") == "OPENED":
            # Position gone (SL/TP hit, closed while EA was down) and no CLOSE report within the grace period.
            gone = not any(st["signal_id"] in p.comment for p in positions)
            since = parse_iso(st.get("opened_at") or st.get("issued_at") or iso(now))
            if gone and (now - since).total_seconds() > SMOKE_CLOSE_GRACE_SECONDS + self.s.smoke_test.hold_seconds:
                self.disarm_smoke_test("COMPLETED_UNVERIFIED",
                                       "position no longer open but no CLOSE report received; check terminal history", now)
            return
        if st.get("status") != "SIGNAL_ISSUED":
            return
        sig = self.db.one("SELECT status, expires_at FROM signals WHERE signal_id=?", (st["signal_id"],))
        reports = self.db.one("SELECT COUNT(*) n FROM execution_reports WHERE signal_id=?", (st["signal_id"],))["n"]
        open_pos = any(st["signal_id"] in p.comment for p in positions)
        # Grace period well beyond the TTL so that a late OPEN report is not mistaken for "never executed".
        grace = 2 * self.s.api.signal_ttl_seconds + self.s.smoke_test.hold_seconds + 30
        expired = sig is None or parse_iso(sig["expires_at"]) + timedelta(seconds=grace) < now
        if expired and reports == 0 and not open_pos:
            st.setdefault("history", []).append({"signal_id": st["signal_id"], "result": "expired_unexecuted"})
            st.update(status="ARMED", signal_id=None)
            self.db.set_state("smoke_test", st)

    def _smoke_on_report(self, rep: ExecutionReport, now: datetime) -> None:
        st = self.smoke_state()
        if st.get("status") not in ACTIVE_SMOKE:
            return
        if st.get("signal_id") != rep.signal_id:
            # Late report for an earlier smoke signal that was re-armed as "expired_unexecuted": adopt it.
            earlier = [h["signal_id"] for h in st.get("history", []) if h.get("result") == "expired_unexecuted"]
            if rep.signal_id not in earlier or rep.status != "OK" or rep.phase not in ("OPEN", "CLOSE"):
                return
            st["signal_id"] = rep.signal_id
        if rep.phase == "REJECT" and "already done" in rep.message:
            # EA one-time latch: retrying is pointless until the owner clears it deliberately.
            self.disarm_smoke_test("FAILED", "EA smoke latch set for this login (see docs/MT5_SETUP.md)", now)
        elif rep.phase == "REJECT":
            # EA refused before sending any order: retry later, bounded number of attempts.
            st.setdefault("history", []).append({"signal_id": rep.signal_id, "result": "rejected", "why": rep.message})
            attempts = len([h for h in st["history"] if h.get("result") == "rejected"])
            if attempts >= SMOKE_MAX_ATTEMPTS:
                self.db.set_state("smoke_test", st)
                self.disarm_smoke_test("FAILED", f"EA rejected {attempts} attempts; last: {rep.message}", now)
                return
            st.update(status="ARMED", signal_id=None, retry_after=iso(now + timedelta(seconds=SMOKE_RETRY_SECONDS)))
            self.db.set_state("smoke_test", st)
        elif rep.status != "OK":
            self.disarm_smoke_test("FAILED", f"{rep.phase} {rep.status} retcode={rep.retcode}: {rep.message}", now)
        elif rep.phase == "OPEN":
            st.update(status="OPENED", position_id=rep.position_id, open_price=rep.price, sl=rep.sl, tp=rep.tp,
                      volume=rep.volume, opened_at=iso(now))
            self.db.set_state("smoke_test", st)
        elif rep.phase == "CLOSE":
            self.disarm_smoke_test("COMPLETED", f"position {rep.position_id} closed at {rep.price}, profit {rep.profit}", now)

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        return {
            "last_heartbeat": iso(self.last_heartbeat) if self.last_heartbeat else None,
            "account": self.account.model_dump(exclude={"positions"}) if self.account else None,
            "positions": [p.model_dump() for p in self.account.positions] if self.account else [],
            "symbols": {k: {"bid": v.bid, "ask": v.ask, "spread_points": v.spread_points,
                            "market_open": v.market_open, "server_time": v.server_time}
                        for k, v in self.market.items()},
            "trading_enabled": self.s.trading.enabled,
            "smoke_test": self.smoke_state(),
        }
