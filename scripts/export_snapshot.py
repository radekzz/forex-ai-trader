"""Build snapshot/: a sanitized copy of the local data, models and reports that is safe to commit.

The live files stay git-ignored (they change constantly and contain the broker account number). Databases are copied
with the SQLite backup API, the account login and the home directory path are masked in every column, the file is
rebuilt with VACUUM INTO (no leftover pages) and gzipped. At the end every file is scanned, including inside gzip,
Parquet and zlib content; any secret from .env (except the public server name) removes the snapshot and fails.

Run:     .venv/bin/python scripts/export_snapshot.py
Restore: see snapshot/README.md
"""
from __future__ import annotations

import gzip
import shutil
import sqlite3
import sys
import tempfile
import zlib
from pathlib import Path

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "snapshot"
TREES = ["data/historical", "data/live/bars", "data/news", "data/rates", "data/research", "models", "reports"]
DATABASES = ["data/live/trader.db", "data/research/research.db"]
TEXT = {".html", ".htm", ".json", ".log", ".md", ".txt", ".csv", ".yaml"}
PUBLIC_KEYS = {"FAT_MT5_SERVER"}          # name of the public MetaQuotes demo server
MAX_MB = 95                              # GitHub rejects files over 100 MB
README = """# Data snapshot

Sanitized copy of the git-ignored local data (account login masked as 0, home directory as ~), created by
`scripts/export_snapshot.py`. Logs and `.env` are not included.

Restore into a fresh clone (from the repository root; overwrites local data, so stop the system first):

```bash
cp -R snapshot/data snapshot/models snapshot/reports .
gunzip -f data/live/trader.db.gz data/research/research.db.gz
```
"""


def secrets() -> dict[str, str]:
    out = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            v = v.strip().strip("\"'")
            if len(v) >= 5 and k.strip() not in PUBLIC_KEYS:
                out[k.strip()] = v
    if not out.get("FAT_MT5_LOGIN"):
        raise SystemExit("FAT_MT5_LOGIN missing in .env: cannot mask the account number")
    return out


def export_db(src: Path, dst: Path, masks: list[tuple[str, str]]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work, clean = Path(tmp) / "work.db", Path(tmp) / "clean.db"
        a, b = sqlite3.connect(f"file:{src}?mode=ro", uri=True), sqlite3.connect(work)
        a.backup(b)
        a.close()
        tables = [r[0] for r in b.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for t in tables:
            for col in [r[1] for r in b.execute(f'PRAGMA table_info("{t}")')]:
                for old, new in masks:
                    b.execute(f'UPDATE "{t}" SET "{col}" = replace("{col}", ?, ?) WHERE instr("{col}", ?)', (old, new, old))
        b.commit()
        b.execute("VACUUM INTO ?", (str(clean),))
        b.close()
        dst.parent.mkdir(parents=True, exist_ok=True)
        with clean.open("rb") as f, gzip.GzipFile(dst, "wb", mtime=0) as g:
            shutil.copyfileobj(f, g)


def contents(f: Path) -> bytes:
    """Raw bytes plus decompressed content, so compression cannot hide a value from the scan."""
    raw = f.read_bytes()
    if f.suffix == ".gz":
        return raw + gzip.decompress(raw)
    if f.suffix == ".parquet":
        t = pq.read_table(f)
        texts = {str(v) for c in t.columns if "string" in str(c.type) or "dictionary" in str(c.type)
                 for v in c.unique().to_pylist()}
        return raw + "\n".join(texts).encode() + str(t.schema.metadata).encode()
    if raw[:1] == b"\x78":
        try:
            return raw + zlib.decompress(raw)
        except zlib.error:
            pass
    return raw


def main() -> int:
    sec, home = secrets(), str(Path.home())
    masks = [(sec["FAT_MT5_LOGIN"], "0"), (home, "~")]
    shutil.rmtree(OUT, ignore_errors=True)
    for tree in TREES:
        for f in sorted((ROOT / tree).rglob("*")):
            if not f.is_file() or f.name.startswith(".") or ".db" in f.name:
                continue
            dst = OUT / f.relative_to(ROOT)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if f.suffix in TEXT:
                raw = f.read_bytes()
                enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
                s = raw.decode(enc)
                for old, new in masks:
                    s = s.replace(old, new)
                dst.write_bytes(s.encode(enc))
            else:
                shutil.copy2(f, dst)
    for db in DATABASES:
        export_db(ROOT / db, OUT / (db + ".gz"), masks)
    (OUT / "README.md").write_text(README)

    needles = {**sec, "home directory": home, "user name": Path.home().name}
    bad, total, n = [], 0, 0
    for f in OUT.rglob("*"):
        if f.is_file():
            n, total = n + 1, total + f.stat().st_size
            data = contents(f).lower()
            bad += [f"{f.relative_to(ROOT)}: {k}" for k, v in needles.items()
                    if v.lower().encode() in data or v.lower().encode("utf-16-le") in data]
            if f.stat().st_size > MAX_MB * 1e6:
                bad.append(f"{f.relative_to(ROOT)}: larger than {MAX_MB} MB")
    if bad:
        shutil.rmtree(OUT)
        print("snapshot REMOVED, problems found:", *bad, sep="\n  ")
        return 1
    print(f"snapshot ok: {n} files, {total / 1e6:.1f} MB, no secrets found")
    return 0


if __name__ == "__main__":
    sys.exit(main())
