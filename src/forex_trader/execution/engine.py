"""Trading engine: ingests EA messages, evaluates strategy, applies risk checks,
queues signals and runs the one-time demo smoke-test state machine."""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from forex_trader.config import Settings
from forex_trader.models import AccountState, ExecutionReport, Heartbeat, MarketData
from forex_trader.execution.paper import TF_MINUTES, PaperTrader
from forex_trader.persistence.db import Database
from forex_trader.risk.manager import RiskManager
from forex_trader.features.indicators import atr
from forex_trader.news.calendar import calendar_age_minutes, currencies, entry_block_reason, events_between, exit_reason
from forex_trader.news.feeds import headline_block_reason
from forex_trader.regimes.detector import detect_cfg, is_allowed
from forex_trader.risk.portfolio import portfolio_reasons
from forex_trader.strategies.library import Candidate, max_hold_bars
from forex_trader.timeutil import iso, parse_iso, utcnow

log = logging.getLogger("engine")

MIN_LIVE_BARS = 250   # >= MAX_LOOKBACK (220) plus warm-up; the EA sends 300 closed bars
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
        self.paper = PaperTrader(settings, db, self.risk)
        self.account: AccountState | None = None
        self.market: dict[str, MarketData] = {}
        self.last_heartbeat: datetime | None = None
        self._last_bar: dict[tuple[str, str], str] = {}
        self.regimes: dict[str, dict] = {}   # 'SYMBOL TF' -> current regime
        self._regime_refreshed: set[tuple[str, str]] = set()
        self._selection: dict = {}
        self._selection_mtime: float | None = None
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
            if a.trade_mode == "DEMO":
                self._reconcile_strategy_positions(a, now)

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
            if self._paper_active():
                try:   # paper trading must never interfere with the smoke-test / risk path
                    self.paper.on_market(m, now, exit_reason(self.db, m.symbol, now, self.s.news), self._news_exit_set())
                except Exception as e:
                    self.db.log_error("paper", f"on_market failed: {e!r}")
            try:
                self._manage_strategy_positions(m, now)
            except Exception as e:
                self.db.log_error("positions", f"manage failed: {e!r}")
            if m.bars:
                self._evaluate_strategy(m, now)
            self._smoke_step(m, now)

    # --------------------------------------------------------------- strategy
    def selection(self) -> dict:
        """Live candidates chosen by the research runner (reloaded when the file changes)."""
        f = self.s.path(self.s.paper.selection_file)
        try:
            mt = f.stat().st_mtime
            if mt != self._selection_mtime:
                self._selection = json.loads(f.read_text()).get("symbols", {})
                self._selection_mtime = mt
        except FileNotFoundError:
            self._selection, self._selection_mtime = {}, None
        except (ValueError, OSError) as e:
            self.db.log_error("selection", f"cannot read {f.name}: {e!r}")
        return self._selection

    def _news_exit_set(self) -> set[str] | None:
        """Candidates whose research showed a benefit from closing before high-impact news (None = all trades)."""
        sel = self.selection()
        if not sel:
            return None
        return {Candidate(**e["candidate"]).key for es in sel.values() for e in (es if isinstance(es, list) else [es])
                if e.get("news_exit")}

    def _update_regime(self, m: MarketData, df: pd.DataFrame, last_t: str) -> dict | None:
        if not self.s.regimes.enabled or len(df) < MIN_LIVE_BARS:
            return None
        try:
            r = detect_cfg(df, self.s.regimes.model_dump()).iloc[-1]
        except Exception as e:   # regime detection must never break the bridge
            self.db.log_error("regime", f"{m.symbol} {m.timeframe}: {e!r}")
            return None
        regime = {"trend": str(r["trend"]), "vol": str(r["vol"]), "bar_time": last_t}
        self.regimes[f"{m.symbol} {m.timeframe}"] = regime
        return regime

    def _regime_filters(self) -> dict[str, dict]:
        """Candidate key -> regimes it trades in (only where research showed the filter helped)."""
        sel = self.selection() or {}
        return {Candidate(**e["candidate"]).key: e["regime_filter"] for es in sel.values()
                for e in (es if isinstance(es, list) else [es]) if e.get("regime_filter")}

    def _regime_block(self, cand: Candidate, regime: dict | None) -> str | None:
        if not regime or not self.s.regimes.enabled:
            return None
        if regime["vol"] == "ABNORMAL_VOL" and self.s.regimes.block_abnormal_volatility:
            return "regime block: abnormal volatility bar"
        allowed = self._regime_filters().get(cand.key)
        if allowed and not is_allowed(regime["trend"], regime["vol"], allowed):
            return f"regime filter: {regime['trend']}/{regime['vol']} not traded by this candidate"
        return None

    def _active(self, symbol: str, tf: str) -> list[tuple[Candidate, str, dict]]:
        sel = self.selection()
        if sel:
            entries = sel.get(symbol) or []
            entries = entries if isinstance(entries, list) else [entries]
            return [(Candidate(**e["candidate"]), e["status"], e) for e in entries if e["timeframe"] == tf]
        # before the first research run: the configured MA baseline on the chart symbol
        if tf == self.s.strategy.timeframe and symbol == self.s.smoke_test.symbol:
            return [(Candidate("ma_crossover", {"fast": self.s.strategy.fast_period, "slow": self.s.strategy.slow_period}),
                     "BASELINE", {})]
        return []

    def _evaluate_strategy(self, m: MarketData, now: datetime) -> None:
        last_t = m.bars[-1].t
        key = (m.symbol, m.timeframe)
        state_key = f"last_evaluated_bar:{m.symbol}:{m.timeframe}"
        if key not in self._last_bar:   # survives restarts: a bar already decided on is never traded twice
            self._last_bar[key] = self.db.get_state(state_key)
        decided = self._last_bar.get(key) == last_t
        if decided and key in self._regime_refreshed:
            return
        self._regime_refreshed.add(key)   # after a restart the regime is refreshed once per symbol/timeframe
        bars = pd.DataFrame([b.model_dump() for b in m.bars])
        df = bars.rename(columns={"t": "time", "o": "open", "h": "high", "l": "low", "c": "close", "sp": "spread_points",
                                   "tv": "tick_volume"})
        regime = self._update_regime(m, df, last_t)
        if decided:   # after a restart: show the current regime, but never decide on the same bar twice
            return
        self._last_bar[key] = last_t
        self.db.set_state(state_key, last_t)
        self._persist_bars(m.symbol, m.timeframe, bars)
        try:
            active = self._active(m.symbol, m.timeframe)
        except (KeyError, TypeError, ValueError) as e:   # malformed selection file must not break the bridge
            self.db.log_error("selection", f"invalid selection entry: {e!r}")
            active = []
        for cand, status, entry in active:
            try:
                self._evaluate_candidate(m, df, cand, status, now, regime, entry)
            except Exception as e:   # one broken candidate must not stop the others or the bridge
                self.db.log_error("strategy", f"{cand.key}: {e!r}")

    def _evaluate_candidate(self, m: MarketData, df: pd.DataFrame, cand: Candidate, status: str, now: datetime,
                            regime: dict | None = None, entry: dict | None = None) -> None:
        last_t = m.bars[-1].t
        if cand.exits and len(df) < MIN_LIVE_BARS:
            # indicators (e.g. EMA100) must be warmed up like in the backtest, otherwise live != backtested signals
            sig, reason = 0, f"{status}: insufficient bars ({len(df)} < {MIN_LIVE_BARS})"
        else:
            sig = int(cand.signals(df)[-1]) if len(df) > 2 else 0
            reason = f"{status}: {'signal' if sig else 'no signal'}"
        action = {1: "BUY", -1: "SELL"}.get(sig, "HOLD")
        sl_pts, tp_pts = self.s.strategy.sl_points, self.s.strategy.tp_points
        if cand.exits:
            a = atr(df, 14).iloc[-1]
            if not (a > 0):
                action, reason = "HOLD", f"{status}: ATR unavailable"
            else:
                sl_pts = max(1, round(cand.exits["sl_atr"] * a / m.point))
                tp_pts = max(1, round(cand.exits["tp_atr"] * a / m.point))
        emitted = 0
        if action in ("BUY", "SELL"):
            news_block = entry_block_reason(self.db, m.symbol, now, self.s.news)
            if not news_block and self.s.news_feeds.enabled:
                news_block = headline_block_reason(self.db, m.symbol, now, self.s.news_feeds.block_minutes)
            regime_block = self._regime_block(cand, regime)
            degraded = self._degraded(cand, entry)
            entry_block = "; ".join(x for x in (news_block, regime_block, degraded) if x) or None
            if cand.exits.get("opposite_exit"):
                for pos in self._open_strategy_positions(m.symbol, cand.key):
                    if pos["side"] != action:
                        self._request_close(pos, f"OPPOSITE: {action} signal", now)
            if self._paper_active() and cand.exits.get("opposite_exit"):
                for t in self.paper.open_trades(m.symbol, cand.key):
                    if t["side"] != action:
                        self.paper.close_at_market(t, m, now, "OPPOSITE", f"{action} signal")
            sid = new_signal_id()
            res = self.risk.check_entry(action, sl_pts, tp_pts, self.account, m, now, len(self._own_position_list()),
                                        kind="STRATEGY")
            if status != "VALIDATED":
                res.approved = False
                res.reasons.append(f"strategy status {status} (not validated)")
            if m.symbol not in self.s.symbols:
                res.approved = False
                res.reasons.append("symbol not in the configured trading symbols")
            if self._open_strategy_positions(m.symbol, cand.key):
                res.approved = False
                res.reasons.append("candidate already has an open broker position")
            if entry_block:
                res.approved = False
                res.reasons.append(entry_block)
            port = portfolio_reasons(m.symbol, action, self._own_position_list(), self.s.trading.risk_per_trade_percent,
                                     self.s.trading.max_portfolio_risk_percent, self.s.trading.max_currency_exposure_percent)
            if port:
                res.approved = False
                res.reasons.extend(port)
            self.db.insert("risk_decisions", {"ts": iso(now), "signal_id": sid, "approved": int(res.approved),
                                              "reasons": res.reasons, "payload": {"volume": res.volume, "kind": "STRATEGY"}})
            if res.approved:
                self._create_signal(sid, m.symbol, action, "STRATEGY", sl_pts, tp_pts, 0, reason, now, cand.key,
                                    m.timeframe, max_hold_bars(m.timeframe, cand.exits))
                emitted = 1
            elif self._paper_active():
                try:
                    _, why = self.paper.on_signal(action, m, self.account, now, cand.key, reason, sl_pts, tp_pts,
                                                  m.timeframe, max_hold_bars(m.timeframe, cand.exits), entry_block)
                except Exception as e:
                    self.db.log_error("paper", f"on_signal failed: {e!r}")
                    why = "paper error (see errors)"
                reason += " | " + why
            else:
                reason += " | blocked: " + "; ".join(res.reasons)
        self.db.insert("decisions", {"ts": iso(now), "symbol": m.symbol, "strategy": cand.key,
                                     "bar_time": last_t, "action": action, "reason": reason,
                                     "emitted": emitted, "payload": {"bars": len(df), "timeframe": m.timeframe, "regime": regime}})

    def _paper_active(self) -> bool:
        return self.s.paper.enabled and not self.s.trading.enabled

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

    def _own_position_list(self, prefix: str = "FAT-") -> list[tuple[str, str]]:
        """Own broker positions plus strategy entry signals not executed yet (they may still open)."""
        held = [(p.symbol, p.side) for p in self.account.positions if p.comment.startswith(prefix)] if self.account else []
        pending = [(r["symbol"], r["action"]) for r in self.db.query(
            "SELECT symbol, action FROM signals WHERE kind='STRATEGY' AND status IN ('PENDING','DELIVERED')")]
        return held + pending

    def _degraded(self, cand: Candidate, entry: dict | None) -> str | None:
        """Champion-challenger safety: a candidate whose forward results are significantly worse than its backtest
        is suspended (no new paper or broker entries); the state is kept for the research runner."""
        oos = ((entry or {}).get("oos") or {}).get("expectancy_r")
        why = self.paper.degradation(cand.key, oos)
        key = f"degraded:{cand.key}"
        if why and not self.db.get_state(key):
            self.db.set_state(key, {"since": iso(utcnow()), "reason": why})
            log.warning("candidate %s suspended: %s", cand.key, why)
        return why

    def _own_positions(self, prefix: str = "FAT-") -> int:
        if not self.account:
            return 0
        return sum(1 for p in self.account.positions if p.comment.startswith(prefix))

    # ---------------------------------------------------------------- signals
    def _create_signal(self, sid: str, symbol: str, action: str, kind: str, sl: int, tp: int,
                       hold: int, reason: str, now: datetime, candidate: str | None = None,
                       timeframe: str | None = None, max_hold_bars: int | None = None, target: str | None = None) -> None:
        self.db.insert("signals", {
            "signal_id": sid, "created_at": iso(now),
            "expires_at": iso(now + timedelta(seconds=self.s.api.signal_ttl_seconds)),
            "symbol": symbol, "action": action, "kind": kind, "sl_points": sl, "tp_points": tp,
            "hold_seconds": hold, "reason": reason, "status": "PENDING", "updated_at": iso(now),
            "candidate": candidate, "timeframe": timeframe, "max_hold_bars": max_hold_bars, "target": target})

    # ------------------------------------------------- broker strategy positions (same exits as backtest / paper)
    def _open_strategy_positions(self, symbol: str | None = None, candidate: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM positions WHERE status='OPEN' AND candidate IS NOT NULL", []
        if symbol:
            q, args = q + " AND symbol=?", args + [symbol]
        if candidate:
            q, args = q + " AND candidate=?", args + [candidate]
        return self.db.query(q, tuple(args))

    def _request_close(self, pos: dict, why: str, now: datetime) -> bool:
        """Ask the EA to close one own strategy position (at most one pending close request per position)."""
        if pos.get("close_requested_at"):
            last = parse_iso(pos["close_requested_at"])
            if now - last < timedelta(seconds=self.s.api.signal_ttl_seconds + 30):
                return False
        sid = new_signal_id()
        self._create_signal(sid, pos["symbol"], "CLOSE", "CLOSE", 0, 0, 0, why, now, pos.get("candidate"),
                            pos.get("timeframe"), None, pos.get("comment") or STRATEGY_PREFIX + pos["signal_id"])
        self.db.execute("UPDATE positions SET close_requested_at=?, close_request_reason=?, updated_at=? WHERE position_id=?",
                        (iso(now), why, iso(now), pos["position_id"]))
        log.info("close requested for position %s (%s)", pos["position_id"], why)
        return True

    def _manage_strategy_positions(self, m: MarketData, now: datetime) -> None:
        """Time stop and pre-news exit for broker positions opened by strategies. SL/TP stay server-side."""
        news_why = exit_reason(self.db, m.symbol, now, self.s.news)
        news_set = self._news_exit_set()
        for pos in self._open_strategy_positions(m.symbol):
            tf = pos.get("timeframe") or self.s.strategy.timeframe
            bars = pos.get("max_hold_bars") or self.s.paper.max_hold_bars
            if m.market_open and now - parse_iso(pos["open_time"]) >= timedelta(minutes=TF_MINUTES.get(tf, 15) * bars):
                self._request_close(pos, "MAX_HOLD", now)
            elif news_why and (news_set is None or pos["candidate"] in news_set):
                self._request_close(pos, "NEWS: " + news_why, now)

    def _reconcile_strategy_positions(self, a: AccountState, now: datetime) -> None:
        """A DB-open strategy position continuously absent from every account snapshot for > 5 min without an EA
        close report (e.g. closed while the EA was offline) is marked closed with an unknown result. A single snapshot
        without it (terminal still syncing after a reconnect) only starts the timer; seeing it again resets it."""
        live = {p.comment for p in a.positions}
        for pos in self._open_strategy_positions():
            comment = pos.get("comment") or STRATEGY_PREFIX + pos["signal_id"]
            if comment in live:
                if pos.get("first_absent_at"):
                    self.db.execute("UPDATE positions SET first_absent_at=NULL WHERE position_id=?", (pos["position_id"],))
                continue
            if not pos.get("first_absent_at"):
                self.db.execute("UPDATE positions SET first_absent_at=? WHERE position_id=?", (iso(now), pos["position_id"]))
                continue
            if now - parse_iso(pos["first_absent_at"]) > timedelta(minutes=5):
                self.db.execute("UPDATE positions SET status='CLOSED', close_time=?, exit_reason=?, updated_at=? "
                                "WHERE position_id=? AND status='OPEN'",
                                (iso(now), "BROKER (closed without EA report, result unknown)", iso(now), pos["position_id"]))
                self.db.log_error("reconcile", f"strategy position {pos['position_id']} closed without EA report")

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
                "target": r.get("target") or "",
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
                sig = self.db.one("SELECT kind, candidate, timeframe, max_hold_bars FROM signals WHERE signal_id=?",
                                  (rep.signal_id,)) or {}
                prefix = SMOKE_PREFIX if sig.get("kind") == "SMOKE_TEST" else STRATEGY_PREFIX
                self.db.execute(
                    "INSERT OR REPLACE INTO positions(position_id,signal_id,symbol,side,volume,open_time,open_price,"
                    "sl,tp,status,updated_at,candidate,timeframe,max_hold_bars,comment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rep.position_id, rep.signal_id, rep.symbol, rep.side, rep.volume, rep.server_time or iso(now),
                     rep.price, rep.sl, rep.tp, "OPEN", iso(now), sig.get("candidate"), sig.get("timeframe"),
                     sig.get("max_hold_bars"), prefix + rep.signal_id))
            elif rep.phase == "CLOSE" and ok:
                # exit reason from the report itself: a close requested by a CLOSE signal carries that signal's
                # reason (MAX_HOLD / NEWS / OPPOSITE); a broker-side close carries the EA's message (SL/TP hit ...)
                req = self.db.one("SELECT kind, reason FROM signals WHERE signal_id=?", (rep.signal_id,)) or {}
                why = req.get("reason") if req.get("kind") == "CLOSE" else rep.message
                self.db.execute("UPDATE positions SET close_time=?, close_price=?, profit=?, status='CLOSED', updated_at=?, "
                                "exit_reason=? WHERE position_id=? AND status='OPEN'",
                                (rep.server_time or iso(now), rep.price, rep.profit, iso(now), (why or "")[:120],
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
            "regimes": self.regimes,
            "mode": "DEMO_ORDERS" if self.s.trading.enabled else ("PAPER" if self.s.paper.enabled else "OBSERVE"),
            "last_decision": self.db.one("SELECT ts, symbol, bar_time, action, reason FROM decisions ORDER BY id DESC LIMIT 1"),
            "strategies": [{"symbol": k, "timeframe": v["timeframe"], "status": v["status"],
                            "candidate": Candidate(**v["candidate"]).key, "oos_expectancy_r": v["oos"]["expectancy_r"],
                            "oos_trades": v["oos"]["trades"], "paper": self.paper.candidate_stats(Candidate(**v["candidate"]).key),
                            "degraded": self.paper.degradation(Candidate(**v["candidate"]).key, v["oos"]["expectancy_r"]),
                            "role": v.get("role")}
                           for k, vs in self.selection().items() for v in (vs if isinstance(vs, list) else [vs])],
            "news": {"calendar_age_minutes": calendar_age_minutes(self.db),
                     "upcoming": events_between(self.db, tuple(sorted({c for sym in self.s.symbols for c in currencies(sym)})),
                                                utcnow(), utcnow() + timedelta(hours=24), self.s.news.min_importance)[:8]},
            "paper": {**self.paper.stats(), "open": [
                {**t, **self.paper.unrealized(t, self.market.get(t["symbol"]))} for t in self.paper.open_trades()]},
            "smoke_test": self.smoke_state(),
        }
