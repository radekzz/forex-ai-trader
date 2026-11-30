"""Data for the live dashboard (GET /api/dashboard). Read-only, served on localhost only; contains no secrets.

Backtest numbers (research, walk-forward OOS) and forward numbers (paper / demo) are returned in separate keys
and shown in separate panels - never combined.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

from forex_trader.config import PROJECT_ROOT
from forex_trader.execution.paper import TF_MINUTES, paper_stats
from forex_trader.news.calendar import entry_block_reason
from forex_trader.news.feeds import headline_block_reason
from forex_trader.news.feeds import recent as recent_headlines
from forex_trader.strategies.library import Candidate, max_hold_bars
from forex_trader.timeutil import iso, parse_iso, utcnow


def _research_summary() -> dict:
    f = PROJECT_ROOT / "data" / "research" / "research.db"
    out = {"runs": 0, "trials": 0, "last": None, "passed": 0, "models": {}}
    if not f.exists():
        return out
    con = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
    try:
        out["runs"], out["trials"] = con.execute("SELECT COUNT(*), COALESCE(SUM(trials),0) FROM research_runs").fetchone()
        last = con.execute("SELECT ts, payload FROM research_runs ORDER BY ts DESC LIMIT 1").fetchone()
        if last:
            meta = json.loads(last[1])
            out.update(last=last[0], passed=len(meta.get("passed", [])), last_trials=meta.get("trials_total"),
                       duration_s=meta.get("duration_s"))
        out["models"] = dict(con.execute("SELECT status, COUNT(*) FROM models GROUP BY status").fetchall())
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()
    return out


RULES = {   # plain-language description of each strategy family (Czech, shown to the owner)
    "ma_crossover": "KUPUJE, když SMA{fast} překříží SMA{slow} zdola; PRODÁVÁ, když shora",
    "ma_trend": "KUPUJE při zlatém kříži (SMA{fast} nad SMA{slow}); PRODÁVÁ při křížení dolů",
    "trend_pullback": "V trendu EMA{fast}/EMA{slow} čeká na konec korekce: RSI(14) se vrátí přes {level} (resp. pod {inv})",
    "momentum": "KUPUJE, když změna za {n} svíček překročí +{k}× ATR; PRODÁVÁ pod -{k}× ATR",
    "mean_reversion": "KUPUJE, když se cena vrátí do Bollingerova pásma ({n}, {k}σ) zdola; PRODÁVÁ shora",
    "donchian_breakout": "KUPUJE při zavření nad maximem {n} svíček; PRODÁVÁ pod minimem",
    "volatility_breakout": "KUPUJE po silné rostoucí svíčce (tělo > {k}× ATR); PRODÁVÁ po silné klesající",
    "tsmom": "KUPUJE, když se výnos za {n} svíček otočí do plusu; PRODÁVÁ, když do minusu",
}


def _cz(reason: str) -> str:
    """Czech wording of the engine's English entry-block reasons for the owner's dashboard."""
    r = reason
    for en, cz in (("economic calendar unavailable or stale", "ekonomický kalendář chybí nebo je zastaralý"),
                   ("news blackout", "zákaz vstupu kolem důležité zprávy"), ("new entries blocked", "nové vstupy blokované")):
        r = r.replace(en, cz)
    return r


def rule_text(c: Candidate) -> str:
    if c.strategy.startswith("ml_"):
        return f"ML model ({c.strategy[3:]}): obchoduje, jen když kalibrovaná očekávaná hodnota obchodu > 0.05 R"
    p = dict(c.params)
    if "level" in p:
        p["inv"] = 100 - p["level"]
    try:
        return RULES.get(c.strategy, c.strategy).format(**p)
    except (KeyError, IndexError):
        return c.key


def exit_text(c: Candidate, tf: str, news_exit: bool) -> str:
    e = c.exits or {}
    parts = [f"SL {e.get('sl_atr')}× ATR", f"TP {e.get('tp_atr')}× ATR", f"časový stop {max_hold_bars(tf, e)} svíček"]
    if e.get("opposite_exit"):
        parts.append("zavře při opačném signálu")
    if news_exit:
        parts.append("zavře před důležitou zprávou")
    return " · ".join(parts)


def dashboard_data(engine) -> dict:
    s, db = engine.s, engine.db
    now = utcnow()
    with engine._lock:
        st = engine.status()
        market = dict(engine.market)
    hb = st.get("last_heartbeat")
    hb_age = (now - parse_iso(hb)).total_seconds() if hb else None
    # ---------------------------------------------------------------- markets (+ 3 h mid-price history)
    since = iso(now - timedelta(hours=3))
    markets = []
    for sym in s.symbols:
        m = market.get(sym)
        hist = db.query("SELECT tick_time t, (bid+ask)/2 p FROM market_snapshots WHERE symbol=? AND ts>=? ORDER BY id", (sym, since))
        step = max(1, len(hist) // 180)
        markets.append({
            "symbol": sym, "bid": m.bid if m else None, "ask": m.ask if m else None,
            "spread": m.spread_points if m else None, "open": m.market_open if m else None,
            "age_s": round((now - parse_iso(m.server_time)).total_seconds()) if m else None,
            "digits": m.digits if m else 5,
            "regimes": {k.split()[1]: v for k, v in (st.get("regimes") or {}).items() if k.split()[0] == sym},
            "history": [[h["t"], round(h["p"], 6)] for h in hist[::step]]})
    # ---------------------------------------------------------------- paper trading
    open_trades = []
    for t in st["paper"]["open"]:
        m = market.get(t["symbol"])
        pos = None
        if m and t["sl"] and t["tp"] and t["tp"] != t["sl"]:
            px = m.bid if t["side"] == "BUY" else m.ask
            pos = max(0.0, min(1.0, (px - t["sl"]) / (t["tp"] - t["sl"])))   # 0 = at SL, 1 = at TP
        tf = t.get("timeframe") or "M15"
        hold = (t.get("max_hold_bars") or 96) * TF_MINUTES.get(tf, 15)
        open_trades.append({k: t.get(k) for k in ("id", "symbol", "side", "timeframe", "open_time", "open_price", "sl", "tp",
                                                  "candidate", "pnl_points", "r_multiple", "est_pnl", "sl_points")}
                           | {"sl_tp_position": pos, "max_hold_minutes": hold,
                              "age_minutes": round((now - parse_iso(t["open_time"])).total_seconds() / 60)})
    closed = db.query("SELECT id, symbol, side, timeframe, candidate, open_time, close_time, open_price, close_price, "
                      "exit_reason, exit_detail, pnl_points, r_multiple, est_pnl FROM paper_trades WHERE status='CLOSED' "
                      "ORDER BY close_time")
    cum, curve = 0.0, []
    for t in closed:
        cum += t["r_multiple"] or 0
        curve.append([t["close_time"], round(cum, 3)])
    # ---------------------------------------------------------------- strategies (backtest OOS vs paper)
    sel = engine.selection() or {}   # mtime-cached, malformed files handled by the engine
    curves = {}
    for sym, entries in sel.items():
        for e in entries:
            try:
                curves[(sym, Candidate(**e["candidate"]).key)] = (e.get("oos_curve") or [], e.get("dataset"), e.get("family"))
            except (KeyError, TypeError):
                continue
    strategies = []
    for v in st["strategies"]:
        c = curves.get((v["symbol"], v["candidate"]), ([], None, None))
        strategies.append(v | {"oos_curve": c[0], "dataset": c[1], "family": c[2]})
    # ---------------------------------------------------------------- watch list: what the bot waits for
    entries = {}
    for sym, es in sel.items():
        for e in es:
            try:
                entries[(sym, Candidate(**e["candidate"]).key)] = e
            except (KeyError, TypeError):
                continue
    open_by_cand = {(t["symbol"], t.get("candidate")): t for t in st["paper"]["open"]}
    watch = []
    for v in st["strategies"]:
        sym, tf, key = v["symbol"], v["timeframe"], v["candidate"]
        e = entries.get((sym, key), {})
        try:
            cand = Candidate(**e["candidate"])
        except (KeyError, TypeError):
            continue
        mins = TF_MINUTES.get(tf, 15)
        last_bar = engine._last_bar.get((sym, tf))
        next_close = (parse_iso(last_bar) + timedelta(minutes=2 * mins)) if last_bar else None
        m = market.get(sym)
        blocks = []
        if m is not None and not m.market_open:
            blocks.append("trh zavřený")
        nb = entry_block_reason(db, sym, now, s.news)
        if nb:
            blocks.append(_cz(nb))
        hb_block = headline_block_reason(db, sym, now, s.news_feeds.block_minutes) if s.news_feeds.enabled else None
        if hb_block:
            blocks.append(hb_block.replace("central bank headline", "zpráva centrální banky"))
        reg = (st.get("regimes") or {}).get(f"{sym} {tf}")
        if reg and reg.get("vol") == "ABNORMAL_VOL" and s.regimes.block_abnormal_volatility:
            blocks.append("abnormální volatilita: nové vstupy blokované")
        if v.get("degraded"):
            blocks.append("pozastaveno: " + v["degraded"])
        last_dec = db.one("SELECT ts, action, reason FROM decisions WHERE symbol=? AND strategy=? ORDER BY id DESC LIMIT 1",
                          (sym, key))
        trade = open_by_cand.get((sym, key))
        if trade:
            state = f"V OBCHODĚ ({trade['side']}): hlídá výstup - " + exit_text(cand, tf, bool(e.get("news_exit")))
        elif blocks:
            state = "ČEKÁ, vstup blokovaný: " + "; ".join(blocks)
        else:
            state = "ČEKÁ na signál při zavření další svíčky"
        watch.append({"symbol": sym, "timeframe": tf, "candidate": key, "rule": rule_text(cand),
                      "exits": exit_text(cand, tf, bool(e.get("news_exit"))), "state": state,
                      "in_trade": bool(trade), "blocked": bool(blocks) and not trade,
                      "regime_filter": e.get("regime_filter"), "regime": reg,
                      "next_bar_close": iso(next_close) if next_close else None,
                      "seconds_to_next": round((next_close - now).total_seconds()) if next_close else None,
                      "last_decision": last_dec})
    # per open trade: the decisions that opened it and the rules managing it
    for o in open_trades:
        e = entries.get((o["symbol"], o.get("candidate")), {})
        try:
            cand = Candidate(**e["candidate"]) if e else None
        except (KeyError, TypeError):
            cand = None
        o["manage"] = exit_text(cand, o["timeframe"] or "M15", bool(e.get("news_exit"))) if cand else \
            "kandidát už není ve výběru - obchod se dál řídí SL/TP a časovým stopem"
        o["opened_because"] = (db.one("SELECT reason FROM decisions WHERE symbol=? AND strategy=? AND ts<=? AND action!='HOLD' "
                                      "ORDER BY id DESC LIMIT 1", (o["symbol"], o.get("candidate"), o["open_time"])) or {}).get("reason")
    # ---------------------------------------------------------------- broker positions (validated strategies only)
    broker = db.query("SELECT position_id, symbol, side, volume, open_time, open_price, sl, tp, close_time, close_price, "
                      "profit, status, candidate, exit_reason FROM positions WHERE candidate IS NOT NULL "
                      "ORDER BY open_time DESC LIMIT 20")
    decisions = db.query("SELECT ts, symbol, json_extract(payload,'$.timeframe') tf, action, reason, strategy FROM decisions "
                         "ORDER BY id DESC LIMIT 40")
    errors = db.query("SELECT ts, source, message FROM errors WHERE ts>=? ORDER BY id DESC LIMIT 10",
                      (iso(now - timedelta(hours=24)),))
    news = st.get("news") or {}
    upcoming = [e | {"minutes": round((parse_iso(e["time_utc"]) - now).total_seconds() / 60)} for e in news.get("upcoming", [])]
    problems = []
    if hb_age is None or hb_age > 60:
        problems.append("chybí heartbeat z EA - běží MT5? (make start)")
    for mk in markets:
        if mk["open"] and (mk["age_s"] or 0) > 60:
            problems.append(f"{mk['symbol']}: zastaralá tržní data")
    acct = st.get("account") or {}
    if acct and acct.get("trade_mode") != "DEMO":
        problems.append(f"účet není DEMO ({acct.get('trade_mode')})")
    if acct.get("kill_switch"):
        problems.append("aktivní kill switch")
    age = news.get("calendar_age_minutes")
    if age is None or age > s.news.stale_after_minutes:
        problems.append("ekonomický kalendář je zastaralý - nové vstupy blokované")
    return {
        "now": iso(now), "mode": st["mode"], "heartbeat_age_s": round(hb_age) if hb_age is not None else None,
        "health": "OK" if not problems else "ATTENTION", "problems": problems,
        "account": {k: acct.get(k) for k in ("login", "server", "trade_mode", "currency", "balance", "equity",
                                             "daily_loss_percent", "drawdown_percent", "kill_switch")},
        "markets": markets,
        "paper": {"stats": paper_stats(db), "open": open_trades, "closed": closed[-30:][::-1], "curve": curve},
        "strategies": strategies, "watch": watch, "broker_positions": broker, "decisions": decisions,
        "news": {"age_minutes": age, "upcoming": upcoming},
        "learning": _research_summary(), "errors": errors, "headlines": recent_headlines(db, now),
    }
