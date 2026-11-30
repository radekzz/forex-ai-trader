"""Official central-bank news feeds (Fed, ECB, Bank of England, Bank of Japan press RSS).

Content is UNTRUSTED data: titles are stored and shown (escaped) and classified by fixed keyword rules; nothing in
a feed can change configuration, risk limits or commands. Used for (1) the owner's dashboard and (2) a risk rule:
after a HIGH-impact headline (rate decision, intervention, emergency/unscheduled action) new entries in the
affected currency are blocked for `block_minutes`. News-driven trading itself stays in observation mode.
"""
from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

from forex_trader.persistence.db import Database
from forex_trader.timeutil import iso, parse_iso

MAX_BYTES = 2_000_000
USER_AGENT = "forex-research-bot/0.1 (local research, polls every 10 min)"

RULES = [   # (category, impact, pattern) - first match wins
    ("INTERVENTION", "HIGH", r"\bintervention|intervened|foreign exchange (market )?operation"),
    ("EMERGENCY", "HIGH", r"\bemergency\b|\bunscheduled\b|extraordinary (meeting|measures)"),
    ("RATE_DECISION", "HIGH", r"monetary policy (decision|summary|statement)|fomc statement|policy rate|"
                              r"interest rates?\b.*\b(decision|unchanged|raise|cut|lower)|statement on monetary policy|"
                              r"changes? (in|to) the bank rate|federal funds"),
    ("MINUTES", "MEDIUM", r"\bminutes\b|summary of opinions|account of the monetary policy"),
    ("SPEECH", "MEDIUM", r"\bspeech\b|testimony|remarks|press conference|interview"),
    ("FINANCIAL_STABILITY", "MEDIUM", r"financial stability|stress test"),
]


def classify(title: str) -> tuple[str, str]:
    t = (title or "").lower()
    for cat, impact, pat in RULES:
        if re.search(pat, t):
            return cat, impact
    return "OTHER", "LOW"


def _text(el, *names) -> str:
    for n in names:
        for child in el:
            if child.tag.split("}")[-1] == n and (child.text or child.attrib.get("href")):
                return (child.text or child.attrib.get("href")).strip()
    return ""


def _when(s: str) -> datetime | None:
    """Publication time in UTC; None when missing or date-only (no time of day -> cannot be placed in a 30 min window)."""
    if not s or re.fullmatch(r"\d{4}-\d{2}-\d{2}", s.strip()):
        return None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def parse(xml: bytes) -> list[dict]:
    """RSS 2.0, RSS 1.0 (RDF) and Atom items -> [{title, link, published}]."""
    root = ET.fromstring(xml)
    items = [e for e in root.iter() if e.tag.split("}")[-1] in ("item", "entry")]
    out = []
    for it in items:
        title = re.sub(r"\s+", " ", _text(it, "title"))[:300]
        if not title:
            continue
        out.append({"title": title, "link": _text(it, "link")[:500],
                    "published": _when(_text(it, "pubDate", "date", "updated", "published"))})
    return out


def fetch(db: Database, feeds: list[dict], now: datetime, client: httpx.Client | None = None) -> int:
    """Polls every feed once; returns the number of new items. A failing feed is logged and skipped."""
    own = client is None
    client = client or httpx.Client(timeout=15, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
    new = 0
    try:
        for f in feeds:
            try:
                buf = bytearray()
                with client.stream("GET", f["url"]) as r:
                    r.raise_for_status()
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > MAX_BYTES:   # abort while downloading, never hold a huge body in memory
                            raise ValueError("feed too large")
                for it in parse(bytes(buf)):
                    cat, impact = classify(it["title"])
                    uid = hashlib.sha256((f["name"] + it["link"] + it["title"]).encode()).hexdigest()[:24]
                    new += db.insert("news_items", {
                        "uid": uid, "source": f["name"], "currency": f["currency"], "title": it["title"],
                        "link": it["link"], "published_at": iso(it["published"]) if it["published"] else None,
                        "received_at": iso(now), "category": cat, "impact": impact}, or_ignore=True)
            except Exception as e:   # network / parse problems must never affect trading
                db.log_error("news_feed", f"{f.get('name')}: {e!r}"[:300])
    finally:
        if own:
            client.close()
    return new


def headline_block_reason(db: Database, symbol: str, now: datetime, block_minutes: int) -> str | None:
    """HIGH-impact central-bank headline for one of the pair's currencies within the last `block_minutes`."""
    if block_minutes <= 0:
        return None
    since = iso(now - timedelta(minutes=block_minutes))
    # only items with a real publication time can block (undated items could be old news seen for the first time)
    r = db.one("SELECT source, title, published_at FROM news_items WHERE impact='HIGH' AND currency IN (?,?) "
               "AND published_at IS NOT NULL AND published_at >= ? AND published_at <= ? "
               "ORDER BY published_at DESC LIMIT 1",
               (symbol[:3], symbol[3:6], since, iso(now)))
    if not r:
        return None
    return f"central bank headline ({r['source']}): {r['title'][:80]}"


def recent(db: Database, now: datetime, hours: int = 48, limit: int = 30) -> list[dict]:
    rows = db.query("SELECT source, currency, title, link, published_at, received_at, category, impact FROM news_items "
                    "WHERE COALESCE(published_at, received_at) >= ? ORDER BY COALESCE(published_at, received_at) DESC LIMIT ?",
                    (iso(now - timedelta(hours=hours)), limit))
    for r in rows:
        when = r["published_at"] or r["received_at"]
        r["age_minutes"] = round((now - parse_iso(when)).total_seconds() / 60) if when else None
    return rows
