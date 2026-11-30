"""SQLite operational store. Every row carries a UTC ISO-8601 timestamp."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from forex_trader.timeutil import iso, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS heartbeats (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, source TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS account_snapshots (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, login INTEGER, server TEXT, trade_mode TEXT,
  currency TEXT, balance REAL, equity REAL, margin_free REAL, payload TEXT);
CREATE TABLE IF NOT EXISTS market_snapshots (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, symbol TEXT, tick_time TEXT, bid REAL, ask REAL,
  spread_points REAL, market_open INTEGER, payload TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, symbol TEXT, strategy TEXT, bar_time TEXT,
  action TEXT, reason TEXT, emitted INTEGER, payload TEXT);
CREATE TABLE IF NOT EXISTS risk_decisions (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, signal_id TEXT, approved INTEGER, reasons TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS signals (
  signal_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, symbol TEXT,
  action TEXT, kind TEXT, sl_points INTEGER, tp_points INTEGER, hold_seconds INTEGER,
  reason TEXT, status TEXT NOT NULL, delivered_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS execution_reports (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, report_id TEXT UNIQUE, signal_id TEXT, phase TEXT,
  status TEXT, retcode INTEGER, ticket INTEGER, position_id INTEGER, symbol TEXT, side TEXT,
  volume REAL, price REAL, sl REAL, tp REAL, profit REAL, message TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS positions (
  position_id INTEGER PRIMARY KEY, signal_id TEXT, symbol TEXT, side TEXT, volume REAL,
  open_time TEXT, open_price REAL, sl REAL, tp REAL, close_time TEXT, close_price REAL,
  profit REAL, status TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS errors (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, source TEXT, message TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS config_versions (version TEXT PRIMARY KEY, ts TEXT NOT NULL, payload TEXT);
CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS news_items (uid TEXT PRIMARY KEY, source TEXT, currency TEXT, title TEXT, link TEXT,
  published_at TEXT, received_at TEXT, category TEXT, impact TEXT);
CREATE INDEX IF NOT EXISTS news_by_time ON news_items(impact, currency, published_at);
CREATE INDEX IF NOT EXISTS market_by_symbol_ts ON market_snapshots(symbol, ts);
CREATE INDEX IF NOT EXISTS decisions_by_symbol_strategy ON decisions(symbol, strategy, id);
CREATE TABLE IF NOT EXISTS smoke_tests (
  id INTEGER PRIMARY KEY, armed_at TEXT, signal_id TEXT, status TEXT, finished_at TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS paper_trades (
  id INTEGER PRIMARY KEY, paper_id TEXT UNIQUE, symbol TEXT, side TEXT, strategy TEXT, reason TEXT,
  open_time TEXT NOT NULL, open_price REAL, sl REAL, tp REAL, sl_points INTEGER, point REAL,
  spread_at_open REAL, volume REAL, equity_at_open REAL, risk_amount REAL, close_time TEXT,
  close_price REAL, exit_reason TEXT, pnl_points REAL, r_multiple REAL, est_pnl REAL,
  status TEXT NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS calendar_events (
  value_id INTEGER PRIMARY KEY, event_id INTEGER, time_utc TEXT, time_server INTEGER, currency TEXT,
  importance INTEGER, time_mode INTEGER, name TEXT, actual REAL, forecast REAL, previous REAL,
  revised_previous REAL, received_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS calendar_by_time ON calendar_events(currency, time_utc);
CREATE TABLE IF NOT EXISTS history_imports (
  dataset TEXT PRIMARY KEY, ts TEXT NOT NULL, source_mtime REAL, rows INTEGER, first_bar TEXT,
  last_bar TEXT, issues TEXT, path TEXT);
"""


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Additive column migrations for databases created by earlier versions."""
        add = {"paper_trades": (("timeframe", "TEXT"), ("candidate", "TEXT"), ("max_hold_bars", "INTEGER"),
                                ("exit_detail", "TEXT")),
               # strategy positions at the broker: which candidate opened them and how they are managed / closed
               "signals": (("candidate", "TEXT"), ("timeframe", "TEXT"), ("max_hold_bars", "INTEGER"), ("target", "TEXT")),
               "positions": (("candidate", "TEXT"), ("timeframe", "TEXT"), ("max_hold_bars", "INTEGER"),
                             ("comment", "TEXT"), ("exit_reason", "TEXT"), ("close_requested_at", "TEXT"),
                             ("close_request_reason", "TEXT"), ("first_absent_at", "TEXT"))}
        for table, columns in add.items():
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, typ in columns:
                if name not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")

    @contextmanager
    def transaction(self):
        """Atomic multi-statement unit (re-entrant within the same thread via the RLock)."""
        with self._lock:
            if self.conn.in_transaction:
                yield
                return
            self.conn.execute("BEGIN")
            try:
                yield
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    # -- generic helpers -------------------------------------------------
    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def insert(self, table: str, row: dict[str, Any], or_ignore: bool = False) -> int:
        row = {k: (json.dumps(v, default=str) if isinstance(v, (dict, list)) else v) for k, v in row.items()}
        cols = ",".join(row)
        qs = ",".join("?" for _ in row)
        verb = "INSERT OR IGNORE" if or_ignore else "INSERT"
        cur = self.execute(f"{verb} INTO {table} ({cols}) VALUES ({qs})", tuple(row.values()))
        return cur.rowcount

    # -- state -----------------------------------------------------------
    def get_state(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM app_state WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def set_state(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO app_state(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value, default=str), iso(utcnow())),
        )

    def log_error(self, source: str, message: str, payload: Any = None) -> None:
        self.insert("errors", {"ts": iso(utcnow()), "source": source, "message": message, "payload": payload})

    def record_config(self, version: str, payload: dict) -> None:
        self.insert("config_versions", {"version": version, "ts": iso(utcnow()), "payload": payload}, or_ignore=True)
