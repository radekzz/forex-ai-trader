"""Central-bank policy rates from the BIS (Bank for International Settlements) - official, free bulk data.

Source: https://data.bis.org/static/bulk/WS_CBPOL_csv_flat.zip (dataset WS_CBPOL, daily policy rates).
The archive is treated as untrusted input: downloaded with a size cap, only the one expected CSV is read (never
extracted to disk), only numeric values for the needed reference areas are kept. Result: data/rates/policy_rates.parquet
with columns date (UTC day), currency, rate (% p.a.).
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

BIS_URL = "https://data.bis.org/static/bulk/WS_CBPOL_csv_flat.zip"
AREAS = {"US": "USD", "XM": "EUR", "GB": "GBP", "JP": "JPY", "CH": "CHF", "AU": "AUD", "CA": "CAD", "NZ": "NZD"}
MAX_ZIP = 50_000_000
MAX_CSV = 1_500_000_000
USER_AGENT = "forex-research-bot/0.1 (weekly download)"


def download(dest_zip: Path, client: httpx.Client | None = None) -> Path:
    own = client is None
    client = client or httpx.Client(timeout=120, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
    try:
        buf = bytearray()
        with client.stream("GET", BIS_URL) as r:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > MAX_ZIP:
                    raise ValueError("BIS archive larger than expected")
    finally:
        if own:
            client.close()
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_zip.with_suffix(".tmp")
    tmp.write_bytes(bytes(buf))
    tmp.replace(dest_zip)
    return dest_zip


def parse(zip_path: Path) -> pd.DataFrame:
    with zipfile.ZipFile(zip_path) as z:
        names = [n for n in z.namelist() if n.endswith(".csv") and "/" not in n and ".." not in n]
        if len(names) != 1 or z.getinfo(names[0]).file_size > MAX_CSV:
            raise ValueError(f"unexpected BIS archive content: {z.namelist()[:5]}")
        out = []
        with z.open(names[0]) as fh:
            reader = pd.read_csv(io.TextIOWrapper(fh, encoding="utf-8"), chunksize=500_000, dtype=str,
                                 usecols=lambda c: c.split(":")[0] in ("FREQ", "REF_AREA", "TIME_PERIOD", "OBS_VALUE"))
            for chunk in reader:
                chunk.columns = [c.split(":")[0] for c in chunk.columns]
                area = chunk["REF_AREA"].str.split(":").str[0].str.strip()
                keep = (chunk["FREQ"].str.split(":").str[0].str.strip() == "D") & area.isin(AREAS)
                if keep.any():
                    c = chunk[keep]
                    out.append(pd.DataFrame({"date": pd.to_datetime(c["TIME_PERIOD"], errors="coerce", utc=True),
                                             "currency": area[keep].map(AREAS),
                                             "rate": pd.to_numeric(c["OBS_VALUE"], errors="coerce")}))
    df = pd.concat(out, ignore_index=True).dropna()
    df = df[(df["rate"] > -5) & (df["rate"] < 100)]
    return df.sort_values(["currency", "date"]).drop_duplicates(["currency", "date"], keep="last").reset_index(drop=True)


def refresh(out_dir: Path, client: httpx.Client | None = None) -> Path:
    z = download(out_dir / "WS_CBPOL_csv_flat.zip", client)
    df = parse(z)
    missing = set(AREAS.values()) - set(df["currency"])
    if missing:
        raise ValueError(f"BIS data lacks {sorted(missing)}")
    out = out_dir / "policy_rates.parquet"
    tmp = out.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(out)
    z.unlink(missing_ok=True)
    return out


def rates_on(rates: pd.DataFrame, times: pd.Series, currency: str, lag_days: int = 1) -> np.ndarray:
    """Policy rate of `currency` known at each time (last published value at least `lag_days` before; NaN if none)."""
    r = rates[rates["currency"] == currency].sort_values("date")
    if r.empty:
        return np.full(len(times), np.nan)
    asof = pd.Series(pd.to_datetime(times, utc=True)) - pd.Timedelta(days=lag_days)
    known = r["date"].dt.tz_convert(None).to_numpy(dtype="datetime64[ns]")
    idx = np.searchsorted(known, asof.dt.tz_convert(None).to_numpy(dtype="datetime64[ns]"), side="right") - 1
    vals = r["rate"].to_numpy(float)
    return np.where(idx >= 0, vals[np.clip(idx, 0, len(vals) - 1)], np.nan)


if __name__ == "__main__":   # run by the bridge as a low-priority subprocess (keeps parsing out of the bridge process)
    import sys
    from forex_trader.config import PROJECT_ROOT
    print(refresh(PROJECT_ROOT / "data" / "rates"))
    sys.exit(0)
