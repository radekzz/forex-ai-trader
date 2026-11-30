"""Import broker history exported by the EA (CSV in MT5 Common Files) into validated Parquet datasets.

Source files (written by the EA, see HistoryStep in ForexAITrader.mq5):
  <common>/ForexAITrader/history/<SYMBOL>_<TF>.csv        time_server (epoch, broker clock),OHLC (bid),
                                                            tick_volume, spread (points), real_volume
  <common>/ForexAITrader/history/<SYMBOL>_<TF>.meta.json   rows, digits, server offset at export, server

Output: <output_dir>/<SYMBOL>_<TF>.parquet with UTC `time`, merged with earlier imports (`--force` rebuilds
from the current export only). Only fields the broker provides are stored;
ask prices and tick data are NOT available from this export and are not fabricated.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from forex_trader.config import Settings
from forex_trader.persistence.db import Database
from forex_trader.timeutil import iso, utcnow

TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
NY = "America/New_York"


@dataclass
class ImportResult:
    dataset: str
    status: str                    # IMPORTED / UNCHANGED / REJECTED / PENDING
    rows: int = 0
    first_bar: str | None = None
    last_bar: str | None = None
    issues: dict = field(default_factory=dict)


def rule_offset_seconds(rule: str, at_utc: datetime) -> int:
    """Broker server-clock offset from UTC at a given instant, according to the configured rule."""
    if rule == "ny_plus_7":
        ny = pd.Timestamp(at_utc).tz_convert(NY)
        return int(ny.utcoffset().total_seconds()) + 7 * 3600
    if rule.startswith("fixed:"):   # e.g. fixed:7200
        return int(rule.split(":", 1)[1])
    raise ValueError(f"unknown server_time_rule {rule!r}")


def server_to_utc(server_epoch: pd.Series, rule: str) -> pd.Series:
    """Convert naive broker-clock epochs to UTC timestamps."""
    naive = pd.to_datetime(server_epoch, unit="s")
    if rule == "ny_plus_7":
        ny_local = naive - pd.Timedelta(hours=7)
        # DST transitions happen at 02:00 New York = Sunday 09:00 server time, when FX is closed.
        return ny_local.dt.tz_localize(NY, ambiguous="NaT", nonexistent="NaT").dt.tz_convert("UTC")
    return (naive - pd.Timedelta(seconds=rule_offset_seconds(rule, utcnow()))).dt.tz_localize("UTC")


def validate(df: pd.DataFrame, tf: str) -> dict:
    """Data-quality summary. Weekend closures are not counted as gaps."""
    issues: dict = {}
    dup = int(df["time"].duplicated().sum())
    if dup:
        issues["duplicate_timestamps"] = dup
    if not df["time"].is_monotonic_increasing:
        issues["out_of_order"] = True
    bad = (df[["open", "high", "low", "close"]] <= 0).any(axis=1) | \
          (df["high"] < df[["open", "close"]].max(axis=1)) | (df["low"] > df[["open", "close"]].min(axis=1))
    if int(bad.sum()):
        issues["inconsistent_ohlc"] = int(bad.sum())
    nat = int(df["time"].isna().sum())
    if nat:
        issues["unconvertible_timestamps"] = nat
    step = pd.Timedelta(minutes=TF_MINUTES[tf])
    t = df["time"].dropna()
    gaps = t.diff()
    big = gaps[gaps > step * 4]
    # a gap is a weekend closure when it starts Friday/Saturday and ends Sunday/Monday (UTC)
    prev = t.shift(1)[big.index]
    weekend = prev.dt.day_of_week.isin([4, 5]) & t[big.index].dt.day_of_week.isin([6, 0])
    weekday_gaps = int((~weekend).sum())
    if weekday_gaps:
        issues["unexpected_gaps"] = weekday_gaps
        issues["largest_gap_hours"] = round(big[~weekend].max().total_seconds() / 3600, 1)
    return issues


def import_dataset(csv: Path, s: Settings, db: Database, force: bool = False) -> ImportResult:
    name = csv.stem                                   # e.g. EURUSD_M15
    symbol, tf = name.rsplit("_", 1)
    meta_f = csv.with_name(name + ".meta.json")
    if tf not in TF_MINUTES or not meta_f.exists() or meta_f.stat().st_mtime < csv.stat().st_mtime:
        return ImportResult(name, "PENDING", issues={"reason": "metadata missing or older than CSV"})
    prev = db.one("SELECT source_mtime FROM history_imports WHERE dataset=?", (name,))
    if prev and not force and prev["source_mtime"] == csv.stat().st_mtime:
        return ImportResult(name, "UNCHANGED")
    meta = json.loads(meta_f.read_text(encoding="utf-8", errors="replace"))
    rule = s.history.server_time_rule
    exported = datetime.fromisoformat(meta["exported_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
    expected = rule_offset_seconds(rule, exported)
    if int(meta.get("server_offset_seconds", expected)) != expected:
        res = ImportResult(name, "REJECTED", issues={
            "server_time_rule_mismatch": f"EA measured {meta['server_offset_seconds']} s, rule {rule!r} gives {expected} s"})
        _record(db, res, csv, None)
        return res
    raw = pd.read_csv(csv)
    out = s.path(s.history.output_dir) / f"{name}.parquet"
    df = pd.DataFrame({
        "time": server_to_utc(raw["time_server"], rule),
        "time_server": pd.to_datetime(raw["time_server"], unit="s"),
        "open": raw["open"].astype(float), "high": raw["high"].astype(float),
        "low": raw["low"].astype(float), "close": raw["close"].astype(float),
        "tick_volume": raw["tick_volume"].astype("int64"),
        "spread_points": raw["spread"].astype("int64"),
        "real_volume": raw["real_volume"].astype("int64"),
    })
    df["symbol"], df["timeframe"] = symbol, tf
    df["source"] = f"mt5:{meta.get('server', '')}:bid"
    issues = validate(df, tf)
    if int(meta.get("rows", len(df))) != len(df):
        issues["row_count_mismatch"] = f"meta {meta.get('rows')} vs csv {len(df)}"
    max_bars = int(meta.get("terminal_max_bars") or 0)
    if max_bars and len(df) >= max_bars - 1:
        issues["truncated_by_terminal_max_bars"] = max_bars
    df = df.dropna(subset=["time"])
    if out.exists() and not force:
        # The EA exports a rolling window (and M15 is capped by the terminal's max bars), so merge instead of
        # replacing: the dataset never loses depth and new bars are appended. Fresh export wins on overlap.
        df = pd.concat([pd.read_parquet(out), df], ignore_index=True)
    df = df.drop_duplicates("time", keep="last").sort_values("time").reset_index(drop=True)
    wanted = pd.Timestamp(exported) - pd.Timedelta(days=365 * s.history.years)
    if len(df) and df["time"].iloc[0] > wanted + pd.Timedelta(days=7):
        issues["coverage_shorter_than_requested_years"] = s.history.years
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(out)
    res = ImportResult(name, "IMPORTED", len(df), iso(df["time"].iloc[0].to_pydatetime()) if len(df) else None,
                       iso(df["time"].iloc[-1].to_pydatetime()) if len(df) else None, issues)
    _record(db, res, csv, out)
    return res


def _record(db: Database, r: ImportResult, csv: Path, out: Path | None) -> None:
    db.execute(
        "INSERT INTO history_imports(dataset,ts,source_mtime,rows,first_bar,last_bar,issues,path) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(dataset) DO UPDATE SET ts=excluded.ts, source_mtime=excluded.source_mtime, "
        "rows=COALESCE(excluded.rows, rows), first_bar=COALESCE(excluded.first_bar, first_bar), "
        "last_bar=COALESCE(excluded.last_bar, last_bar), issues=excluded.issues, path=COALESCE(excluded.path, path)",
        # a rejected export keeps the description of the Parquet dataset that is still in place
        (r.dataset, iso(utcnow()), csv.stat().st_mtime, r.rows if r.status == "IMPORTED" else None, r.first_bar,
         r.last_bar, json.dumps({"status": r.status, **r.issues}), str(out) if out and r.status == "IMPORTED" else None))


def import_all(src_dir: Path, s: Settings, db: Database, force: bool = False) -> list[ImportResult]:
    results = []
    for csv in sorted(Path(src_dir).glob("*_*.csv")):
        try:
            results.append(import_dataset(csv, s, db, force))
        except Exception as e:  # one broken file must not stop the others
            db.log_error("history_import", f"{csv.name}: {e!r}")
            results.append(ImportResult(csv.stem, "REJECTED", issues={"error": repr(e)[:300]}))
    return results
