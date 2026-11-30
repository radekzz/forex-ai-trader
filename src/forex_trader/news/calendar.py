"""Economic calendar from the MetaTrader 5 built-in calendar (exported by the EA) and news-risk rules.

Source files (EA CalendarStep): <common>/ForexAITrader/calendar/hist_<CUR>.tsv (history, once per EA start)
and recent.tsv (-2 d .. +8 d, every 10 minutes). Event times are broker server time and are converted to UTC
with the same server-time rule as the price history. Values are untrusted data: only parsed as numbers/text.

Rules (deterministic, configurable in `news:`):
- no new entries from `block_before_minutes` before to `block_after_minutes` after a high-impact event of
  either currency of the symbol;
- open positions are closed `close_before_minutes` before such an event (if enabled);
- if the calendar is older than `stale_after_minutes`, news risk is unknown and new entries are blocked.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from forex_trader.config import NewsCfg, Settings
from forex_trader.market_data.history import server_to_utc
from forex_trader.persistence.db import Database
from forex_trader.timeutil import iso, parse_iso, utcnow

COLS = ["value_id", "event_id", "time_server", "currency", "importance", "time_mode", "name", "actual",
        "forecast", "previous", "revised_previous"]


def currencies(symbol: str) -> tuple[str, str]:
    return symbol[:3].upper(), symbol[3:6].upper()


def import_calendar(src: Path, s: Settings, db: Database) -> int:
    """Upserts all exported calendar files that changed since the last import. Returns rows upserted."""
    n = 0
    seen = db.get_state("calendar_files", {})
    for f in sorted(Path(src).glob("*.tsv")):
        mt = f.stat().st_mtime
        if seen.get(f.name) == mt:
            continue
        raw = pd.read_csv(f, sep="\t", dtype={"name": str}, keep_default_na=False, quoting=3)
        if len(raw):
            t = server_to_utc(raw["time_server"].astype("int64"), s.history.server_time_rule)
            now = iso(utcnow())
            num = lambda col: [float(x) if str(x).strip() not in ("", "nan") else None for x in raw[col]]
            rows = list(zip(raw["value_id"].astype("int64"), raw["event_id"].astype("int64"),
                            [iso(x.to_pydatetime()) if pd.notna(x) else None for x in t], raw["time_server"].astype("int64"),
                            raw["currency"].astype(str).str[:3], raw["importance"].astype(int), raw["time_mode"].astype(int),
                            raw["name"].astype(str).str[:200], num("actual"), num("forecast"), num("previous"),
                            num("revised_previous"), [now] * len(raw)))
            with db.transaction():
                db.conn.executemany(
                    "INSERT INTO calendar_events(value_id,event_id,time_utc,time_server,currency,importance,time_mode,name,"
                    "actual,forecast,previous,revised_previous,received_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(value_id) DO UPDATE SET time_utc=excluded.time_utc, time_server=excluded.time_server, "
                    "importance=excluded.importance, name=excluded.name, actual=excluded.actual, forecast=excluded.forecast, "
                    "previous=excluded.previous, revised_previous=excluded.revised_previous, updated_at=excluded.updated_at",
                    [r + (r[-1],) for r in rows])
            n += len(rows)
        seen[f.name] = mt
        if f.name == "recent.tsv":   # freshness of the upcoming-events window = time the EA wrote it
            db.set_state("calendar_recent_exported_at", iso(datetime.fromtimestamp(mt, tz=timezone.utc)))
    db.set_state("calendar_files", seen)
    return n


def calendar_age_minutes(db: Database, now: datetime | None = None) -> float | None:
    """Age of the most recent `recent.tsv` export (what tells us about upcoming events)."""
    p = db.get_state("calendar_recent_exported_at")
    if not p:
        return None
    return ((now or utcnow()) - parse_iso(p)).total_seconds() / 60


def events_between(db: Database, ccys: tuple[str, ...], a: datetime, b: datetime, min_importance: int) -> list[dict]:
    q = ",".join("?" for _ in ccys)
    return db.query(f"SELECT time_utc, currency, importance, name, actual, forecast, previous FROM calendar_events "
                    f"WHERE currency IN ({q}) AND importance >= ? AND time_mode = 0 AND time_utc >= ? AND time_utc <= ? "
                    f"ORDER BY time_utc", (*ccys, min_importance, iso(a), iso(b)))


def entry_block_reason(db: Database, symbol: str, now: datetime, cfg: NewsCfg) -> str | None:
    if not cfg.enabled:
        return None
    age = calendar_age_minutes(db, now)
    if cfg.block_when_stale and (age is None or age > cfg.stale_after_minutes):
        return "economic calendar unavailable or stale - news risk unknown"
    ev = events_between(db, currencies(symbol), now - timedelta(minutes=cfg.block_after_minutes),
                        now + timedelta(minutes=cfg.block_before_minutes), cfg.min_importance)
    return f"news blackout: {ev[0]['currency']} {ev[0]['name']} at {ev[0]['time_utc']}" if ev else None


def exit_reason(db: Database, symbol: str, now: datetime, cfg: NewsCfg) -> str | None:
    if not (cfg.enabled and cfg.close_positions_before_high_impact):
        return None
    ev = events_between(db, currencies(symbol), now, now + timedelta(minutes=cfg.close_before_minutes), cfg.min_importance)
    return f"{ev[0]['currency']} {ev[0]['name']} at {ev[0]['time_utc']}" if ev else None


def news_arrays(df: pd.DataFrame, symbol: str, db_path: str, cfg: dict):
    """Per-bar news flags for backtests. Decision at the close of bar i = open time of bar i+1.
    Returns (blackout, pre_event, coverage) or (None, None, None) when no calendar history exists."""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        ccys = currencies(symbol)
        ev = pd.read_sql_query("SELECT time_utc FROM calendar_events WHERE currency IN (?,?) AND importance >= ? "
                               "AND time_mode = 0 ORDER BY time_utc", con, params=(*ccys, cfg["min_importance"]))
        con.close()
    except Exception:
        return None, None, None
    if ev.empty:
        return None, None, None
    et = pd.to_datetime(ev["time_utc"], utc=True).to_numpy("datetime64[ns]")
    t = df["time"].to_numpy("datetime64[ns]")
    decide = np.append(t[1:], t[-1] + (t[-1] - t[-2]))           # close of bar i
    bar = np.append(np.diff(t), t[-1] - t[-2])
    def any_in(a, b):
        return np.searchsorted(et, b, side="right") - np.searchsorted(et, a, side="left") > 0
    blackout = any_in(decide - np.timedelta64(cfg["block_after_minutes"], "m"), decide + np.timedelta64(cfg["block_before_minutes"], "m"))
    horizon = np.maximum(bar, np.timedelta64(cfg["close_before_minutes"], "m"))
    pre_event = any_in(decide + np.timedelta64(1, "s"), decide + horizon) if cfg["close_positions_before_high_impact"] \
        else np.zeros(len(t), bool)
    covered = (t >= et[0]) & (t <= et[-1])
    return blackout & covered, pre_event & covered, [str(pd.Timestamp(et[0])), str(pd.Timestamp(et[-1]))]
