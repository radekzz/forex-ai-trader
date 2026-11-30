import json
import os
from datetime import datetime, timezone

import pandas as pd

from forex_trader.market_data.history import import_all, rule_offset_seconds, server_to_utc


def server_epoch(y, mo, d, h, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp())   # naive server clock as epoch


def test_ny_plus_7_rule_winter_and_summer():
    assert rule_offset_seconds("ny_plus_7", datetime(2026, 11, 30, tzinfo=timezone.utc)) == 7200
    assert rule_offset_seconds("ny_plus_7", datetime(2026, 7, 1, tzinfo=timezone.utc)) == 10800
    utc = server_to_utc(pd.Series([server_epoch(2026, 1, 5, 10), server_epoch(2026, 7, 6, 10)]), "ny_plus_7")
    assert utc.iloc[0] == pd.Timestamp("2026-01-05 08:00", tz="UTC")
    assert utc.iloc[1] == pd.Timestamp("2026-07-06 07:00", tz="UTC")


def write_export(d, name="EURUSD_M15", rows=None, offset=7200, exported="2026-11-30T08:00:00Z"):
    rows = rows if rows is not None else [
        (server_epoch(2026, 11, 26, 10, 0), 1.1, 1.101, 1.099, 1.1005),
        (server_epoch(2026, 11, 26, 10, 15), 1.1005, 1.102, 1.1, 1.101),
        (server_epoch(2026, 11, 26, 10, 30), 1.101, 1.1015, 1.1, 1.1012),
    ]
    csv = d / f"{name}.csv"
    csv.write_text("time_server,open,high,low,close,tick_volume,spread,real_volume\n" +
                   "".join(f"{t},{o},{h},{l},{c},100,5,0\n" for t, o, h, l, c in rows))
    meta = d / f"{name}.meta.json"
    meta.write_text(json.dumps({"symbol": "EURUSD", "timeframe": "M15", "rows": len(rows), "digits": 5,
                                "server_offset_seconds": offset, "exported_at": exported, "server": "MetaQuotes-Demo"}))
    st = csv.stat()
    os.utime(meta, (st.st_atime, st.st_mtime + 1))
    return csv


def test_import_converts_to_utc_parquet(tmp_path, settings, db):
    settings.history.output_dir = str(tmp_path / "out")
    settings.history.years = 0
    write_export(tmp_path)
    [r] = import_all(tmp_path, settings, db)
    assert r.status == "IMPORTED" and r.rows == 3 and r.issues == {}
    df = pd.read_parquet(tmp_path / "out" / "EURUSD_M15.parquet")
    assert df["time"].iloc[0] == pd.Timestamp("2026-11-26 08:00", tz="UTC")
    assert set(["open", "high", "low", "close", "tick_volume", "spread_points", "source"]) <= set(df.columns)
    assert import_all(tmp_path, settings, db)[0].status == "UNCHANGED"


def test_import_rejects_when_rule_disagrees_with_ea_offset(tmp_path, settings, db):
    settings.history.output_dir = str(tmp_path / "out")
    settings.history.years = 0
    write_export(tmp_path, offset=10800)
    [r] = import_all(tmp_path, settings, db)
    assert r.status == "REJECTED" and "server_time_rule_mismatch" in r.issues
    assert not (tmp_path / "out" / "EURUSD_M15.parquet").exists()


def test_import_flags_bad_data(tmp_path, settings, db):
    settings.history.output_dir = str(tmp_path / "out")
    settings.history.years = 0
    rows = [
        (server_epoch(2026, 11, 24, 10, 0), 1.1, 1.101, 1.099, 1.1005),
        (server_epoch(2026, 11, 24, 10, 0), 1.1, 1.101, 1.099, 1.1005),     # duplicate
        (server_epoch(2026, 11, 24, 10, 15), 1.1, 1.0990, 1.098, 1.1005),  # high < close
        (server_epoch(2026, 11, 25, 10, 15), 1.1, 1.101, 1.099, 1.1),      # weekday gap of 24 h
    ]
    write_export(tmp_path, rows=rows)
    [r] = import_all(tmp_path, settings, db)
    assert r.issues["duplicate_timestamps"] == 1 and r.issues["inconsistent_ohlc"] == 1
    assert r.issues["unexpected_gaps"] == 1
    assert r.rows == 3   # duplicates dropped, other rows kept and flagged


def test_weekend_gap_is_not_an_issue(tmp_path, settings, db):
    settings.history.output_dir = str(tmp_path / "out")
    settings.history.years = 0
    rows = [(server_epoch(2026, 11, 27, 23, 45), 1.1, 1.101, 1.099, 1.1),   # Fri 21:45 UTC
            (server_epoch(2026, 11, 30, 0, 0), 1.1, 1.101, 1.099, 1.1)]     # Sun 22:00 UTC
    write_export(tmp_path, rows=rows)
    assert import_all(tmp_path, settings, db)[0].issues == {}


def test_import_waits_for_metadata(tmp_path, settings, db):
    csv = write_export(tmp_path)
    (tmp_path / "EURUSD_M15.meta.json").unlink()
    assert import_all(tmp_path, settings, db)[0].status == "PENDING"
    assert csv.exists()


def test_rolling_export_is_merged_not_replaced(tmp_path, settings, db):
    settings.history.output_dir = str(tmp_path / "out")
    settings.history.years = 0
    write_export(tmp_path)
    assert import_all(tmp_path, settings, db)[0].status == "IMPORTED"
    # next day's export: window slid forward (oldest bar dropped), one new bar, revised close on overlap
    rows = [(server_epoch(2026, 11, 26, 10, 15), 1.1005, 1.102, 1.1, 1.1011),
            (server_epoch(2026, 11, 26, 10, 30), 1.101, 1.1015, 1.1, 1.1012),
            (server_epoch(2026, 11, 26, 10, 45), 1.1012, 1.1016, 1.1, 1.1013)]
    csv = write_export(tmp_path, rows=rows)
    st = csv.stat()
    os.utime(csv, (st.st_atime, st.st_mtime + 10))
    os.utime(tmp_path / "EURUSD_M15.meta.json", (st.st_atime, st.st_mtime + 11))
    [r] = import_all(tmp_path, settings, db)
    assert r.status == "IMPORTED" and r.rows == 4
    df = pd.read_parquet(tmp_path / "out" / "EURUSD_M15.parquet")
    assert df["time"].iloc[0] == pd.Timestamp("2026-11-26 08:00", tz="UTC")       # depth kept
    assert df["time"].iloc[-1] == pd.Timestamp("2026-11-26 08:45", tz="UTC")      # new bar appended
    assert df.loc[df["time"] == pd.Timestamp("2026-11-26 08:15", tz="UTC"), "close"].item() == 1.1011
