"""GDELT 1.0 daily event files -> daily news-tone aggregates per currency zone (research + live features).

Source: https://data.gdeltproject.org/events/YYYYMMDD.export.CSV.zip (public, free; one file per day with the
events *added* that day). Each file is streamed, aggregated and discarded; only the small daily table is kept in
data/news/gdelt_daily.parquet. Content is untrusted data: only numeric columns are parsed, URLs/text never stored.

Per day and zone (event location = ActionGeo country, FIPS codes): number of events, mention-weighted mean tone,
mean Goldstein scale (-10 conflict .. +10 cooperation), share of verbal / material conflict events (QuadClass 3/4).
Availability: the file for day d is published on the morning (UTC) of d+1, so a feature for day d is used only for
decisions after the end of day d+1 (see `available_from`).

Run: python -m forex_trader.news.gdelt [start YYYYMMDD]   (resumable; already aggregated days are skipped)
"""
from __future__ import annotations

import io
import sys
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from forex_trader.config import PROJECT_ROOT

URL = "https://data.gdeltproject.org/events/{d}.export.CSV.zip"
OUT = PROJECT_ROOT / "data" / "news" / "gdelt_daily.parquet"
UA = {"User-Agent": "forex-research-bot/0.1"}
MAX_BYTES = 150 * 1024 * 1024
ZONES = {"USD": ["US"], "EUR": ["GM", "FR", "IT", "SP", "NL", "BE", "AU", "EI", "PO", "FI", "GR"],
         "GBP": ["UK"], "JPY": ["JA"], "CHF": ["SZ"], "AUD": ["AS"], "CAD": ["CA"], "NZD": ["NZ"]}
COLS = {29: "quad", 30: "goldstein", 31: "mentions", 34: "tone", 51: "geo"}
METRICS = ["n", "tone", "goldstein", "verbal_conflict", "material_conflict"]


def aggregate(raw: bytes) -> list[dict]:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        name = z.namelist()[0]
        with z.open(name) as f:
            df = pd.read_csv(f, sep="\t", header=None, usecols=list(COLS), names=None, dtype=str,
                             quoting=3, on_bad_lines="skip")
    df = df.rename(columns=COLS)
    for c in ("quad", "goldstein", "mentions", "tone"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["quad", "goldstein", "mentions", "tone", "geo"])
    out = []
    for ccy, codes in ZONES.items():
        z = df[df["geo"].isin(codes)]
        if z.empty:
            out.append({"currency": ccy, "n": 0, **{m: np.nan for m in METRICS[1:]}})
            continue
        w = z["mentions"].clip(lower=1)
        out.append({"currency": ccy, "n": int(len(z)),
                    "tone": float(np.average(z["tone"], weights=w)),
                    "goldstein": float(np.average(z["goldstein"], weights=w)),
                    "verbal_conflict": float((z["quad"] == 3).mean()),
                    "material_conflict": float((z["quad"] == 4).mean())})
    return out


def fetch_day(d: date) -> list[dict] | None:
    url = URL.format(d=d.strftime("%Y%m%d"))
    for attempt in range(3):
        try:
            with httpx.stream("GET", url, headers=UA, follow_redirects=True, timeout=120) as r:
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > MAX_BYTES:
                        raise ValueError("file too large")
            rows = aggregate(bytes(buf))
            return [{"date": pd.Timestamp(d), **row} for row in rows]
        except (httpx.HTTPError, zipfile.BadZipFile, ValueError):
            time.sleep(5 * (attempt + 1))
    return None


def available_from(day: pd.Series) -> pd.Series:
    """First decision time (UTC) at which the aggregate of `day` may be used: end of the publication day d+1."""
    return pd.to_datetime(day).dt.tz_localize("UTC") + pd.Timedelta(days=2)


def load(path: Path = OUT) -> pd.DataFrame:
    return pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=["date", "currency", *METRICS])


def update(start: date = date(2015, 1, 1), end: date | None = None, workers: int = 5) -> int:
    end = end or (datetime.now(timezone.utc).date() - timedelta(days=1))
    have = load()
    done = set(pd.to_datetime(have["date"]).dt.date) if len(have) else set()
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    todo = [d for d in days if d not in done]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    frames, n = [have] if len(have) else [], 0
    with ProcessPoolExecutor(workers) as ex:   # parsing is CPU-bound: one process per worker
        for i in range(0, len(todo), 60):
            batch = todo[i:i + 60]
            for rows in ex.map(fetch_day, batch):
                if rows:
                    frames.append(pd.DataFrame(rows))
                    n += 1
            if frames:
                pd.concat(frames, ignore_index=True).drop_duplicates(["date", "currency"]).sort_values(
                    ["date", "currency"]).to_parquet(OUT, index=False)
            print(f"gdelt: {min(i + 60, len(todo))}/{len(todo)} days processed", flush=True)
    return n


if __name__ == "__main__":
    s = datetime.strptime(sys.argv[1], "%Y%m%d").date() if len(sys.argv) > 1 else date(2015, 1, 1)
    print(f"gdelt: {update(s)} new days aggregated")
