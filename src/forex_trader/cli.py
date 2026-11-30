"""Command-line interface: doctor, status, smoke-test, report, configure-mt5, kill."""
from __future__ import annotations

import argparse
import json
import os
import platform
import secrets
import shutil
import sys
from pathlib import Path

import httpx

from forex_trader import mt5
from forex_trader.config import PROJECT_ROOT, load_env, load_settings
from forex_trader.persistence.db import Database
from forex_trader.reporting.report import build_report
from datetime import timedelta

from forex_trader.timeutil import iso, parse_iso, utcnow


def _db(s) -> Database:
    return Database(s.path(s.app.db_path))


def _token(s) -> str:
    load_env()
    return os.environ.get(s.api.token_env, "")


def cmd_init_env(args) -> int:
    env = PROJECT_ROOT / ".env"
    lines = env.read_text().splitlines() if env.exists() else []
    tok = next((l.split("=", 1)[1].strip() for l in lines if l.startswith("FAT_API_TOKEN=")), "")
    if len(tok) >= 16 and tok != "change-me":
        print(".env already present (token kept)")
    else:
        lines = [l for l in lines if not l.startswith("FAT_API_TOKEN=")]  # keep any other settings
        lines.insert(0, f"FAT_API_TOKEN={secrets.token_hex(24)}")
        env.write_text("\n".join(lines) + "\n")
        print("generated bridge token in .env")
    os.chmod(env, 0o600)
    return 0


def cmd_configure_mt5(args) -> int:
    s = load_settings()
    tok = _token(s)
    if len(tok) < 16:
        print("missing token, run `make setup`")
        return 1
    if not mt5.MT5_DIR.exists():
        print(f"MetaTrader 5 not found at {mt5.MT5_DIR}")
        return 1
    for k, v in mt5.configure_terminal(s, tok, with_credentials=args.with_credentials).items():
        print(f"wrote {k}: {v}")
    return 0


def cmd_doctor(args) -> int:
    s = load_settings()
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= cond
        print(f"[{'OK' if cond else 'FAIL'}] {name}{' - ' + detail if detail else ''}")

    check("python >= 3.12", sys.version_info >= (3, 12), platform.python_version())
    check("config invariants (demo-only, SL/TP mandatory)", True, f"config version {s.version_hash()}")
    check("bridge token", len(_token(s)) >= 16)
    check("MT5 installed", (mt5.MT5_DIR / "terminal64.exe").exists(), str(mt5.MT5_DIR))
    check("EA compiled", (mt5.MQL5_DIR / "Experts/ForexAITrader/ForexAITrader.ex5").exists())
    check("EA preset", (mt5.MQL5_DIR / "Presets/ForexAITrader.set").exists())
    check("disk free > 5 GB", shutil.disk_usage("/").free > 5e9, f"{shutil.disk_usage('/').free / 1e9:.1f} GB")
    try:
        r = httpx.get(f"http://{s.api.host}:{s.api.port}/health", timeout=2)
        check("bridge API", r.status_code == 200)
    except httpx.HTTPError as e:
        check("bridge API", False, f"not running ({e.__class__.__name__}); run `make start`")
    db = _db(s)
    hb = db.one("SELECT ts, payload FROM heartbeats ORDER BY id DESC LIMIT 1")
    age = (utcnow() - parse_iso(hb["ts"])).total_seconds() if hb else None
    check("EA heartbeat < 60 s", age is not None and age < 60, f"last {hb['ts'] if hb else 'never'}")
    hp = json.loads(hb["payload"]) if hb else {}
    check("terminal logged in to an account", bool(hp.get("logged_in")))
    check("terminal Algo Trading enabled", bool(hp.get("terminal_trade_allowed")), "toolbar button 'Algo Trading'")
    check("EA allowed to trade", bool(hp.get("mql_trade_allowed")), "EA properties > Common > Allow Algo Trading")
    acct = db.one("SELECT login, server, trade_mode FROM account_snapshots ORDER BY id DESC LIMIT 1")
    check("demo account connected", bool(acct) and acct["trade_mode"] == "DEMO",
          f"{acct['login']}@{acct['server']} {acct['trade_mode']}" if acct else "no account state received")
    check("kill switch file absent", not mt5.KILL_FILE.exists())
    return 0 if ok else 1


def cmd_status(args) -> int:
    s = load_settings()
    try:
        r = httpx.get(f"http://{s.api.host}:{s.api.port}/status", headers={"X-Auth-Token": _token(s)}, timeout=3)
        print(json.dumps(r.json(), indent=2))
        return 0
    except httpx.HTTPError:
        db = _db(s)
        print("bridge API not running; last persisted state:")
        print(json.dumps({
            "last_heartbeat": db.one("SELECT ts FROM heartbeats ORDER BY id DESC LIMIT 1"),
            "last_account": db.one("SELECT ts,login,server,trade_mode,balance,equity FROM account_snapshots ORDER BY id DESC LIMIT 1"),
            "smoke_test": db.get_state("smoke_test", {"status": "IDLE"}),
        }, indent=2, default=str))
        return 1


def cmd_smoke_test(args) -> int:
    from forex_trader.execution.engine import Engine
    s = load_settings()
    db = _db(s)
    eng = Engine(s, db)
    if args.reset:
        st = eng.smoke_state()
        if st.get("status") == "OPENED" and not args.force:
            print("refusing to reset while state is OPENED; verify in the terminal that the position is closed, "
                  "then use --reset --force")
            return 1
        db.set_state("smoke_test", {"status": "IDLE"})
        print("smoke test state reset to IDLE")
        return 0
    acct = db.one("SELECT trade_mode, login, server FROM account_snapshots ORDER BY id DESC LIMIT 1")
    if not acct:
        print("no account state received yet - start the bridge and MT5 first (make start)")
        return 1
    if acct["trade_mode"] != "DEMO":
        print(f"REFUSED: last known account {acct['login']} is {acct['trade_mode']}, not DEMO")
        return 1
    st = eng.smoke_state()
    if st.get("status") == "COMPLETED" and not args.force:
        print(f"smoke test already COMPLETED: {st.get('summary')} (use --force to run once more)")
        return 0
    if args.force:
        print("NOTE: the EA enforces one smoke test per login. Before re-running, delete the terminal global "
              "variable FAT_<login>_SMOKE_DONE (F3) and the file Common/Files/ForexAITrader/latch_<login>_SMOKE_DONE.")
    st = eng.arm_smoke_test()
    print(f"smoke test {st['status']} for demo account {acct['login']}@{acct['server']}. "
          "It runs automatically once the market is open and all checks pass; watch `make status`.")
    return 0


def cmd_report(args) -> int:
    s = load_settings()
    out = build_report(_db(s), PROJECT_ROOT / "reports" / "report.html")
    print(f"report written: {out}")
    return 0


def cmd_paper_close_all(args) -> int:
    """Close every open paper trade at the latest live bid/ask (owner request, e.g. before shutting down)."""
    from forex_trader.execution.paper import PaperTrader
    from forex_trader.risk.manager import RiskManager
    from forex_trader.timeutil import parse_iso, utcnow
    s = load_settings()
    db = _db(s)
    paper = PaperTrader(s, db, RiskManager(s.trading))
    now, closed = utcnow(), 0
    for t in paper.open_trades():
        m = db.one("SELECT ts, bid, ask FROM market_snapshots WHERE symbol=? ORDER BY id DESC LIMIT 1", (t["symbol"],))
        if not m or (now - parse_iso(m["ts"])).total_seconds() > 120:
            print(f"{t['symbol']} #{t['id']}: no live price in the last 2 min - not closed (is the system running?)")
            continue
        px = m["bid"] if t["side"] == "BUY" else m["ask"]
        paper._close(t, px, "MANUAL", now, "closed by owner (paper-close-all)")
        r = db.one("SELECT r_multiple, pnl_points FROM paper_trades WHERE id=?", (t["id"],))
        print(f"closed #{t['id']} {t['side']} {t['symbol']} @ {px}: {r['pnl_points']:+.1f} pts, {r['r_multiple']:+.2f} R")
        closed += 1
    print(f"{closed} paper trade(s) closed")
    return 0


def cmd_dashboard(args) -> int:
    import subprocess
    from forex_trader.reporting.dashboard import build_dashboard
    import httpx
    s = load_settings()
    url = f"http://127.0.0.1:{s.api.port}/dashboard"
    try:
        live = httpx.get(f"http://127.0.0.1:{s.api.port}/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        live = False
    if live:   # interactive real-time dashboard served by the running bridge
        print(f"live dashboard: {url}")
        target = url
    else:      # bridge not running: static snapshot from the database
        target = str(build_dashboard(_db(s), s))
        print(f"bridge not running - static snapshot written: {target} (make start for the live dashboard)")
    if not args.no_open:
        subprocess.run(["open", target], check=False)
    return 0


def _fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min" if seconds < 7200 else f"{seconds / 3600:.1f} h"


def _monitor_screen(s, db: Database) -> tuple[str, bool]:
    """Render one monitor frame. Returns (text, healthy)."""
    import subprocess
    now = utcnow()
    lines, problems = [], []
    st = None
    try:
        r = httpx.get(f"http://{s.api.host}:{s.api.port}/status", headers={"X-Auth-Token": _token(s)}, timeout=3)
        st = r.json() if r.status_code == 200 else None
    except httpx.HTTPError:
        pass
    terminal = subprocess.run(["pgrep", "-f", "terminal64.exe"], capture_output=True).returncode == 0
    hb_age = (now - parse_iso(st["last_heartbeat"])).total_seconds() if st and st.get("last_heartbeat") else None
    if not st:
        problems.append("bridge API not running -> make start")
    if not terminal:
        problems.append("MT5 terminal not running -> make start")
    if hb_age is None or hb_age > 60:
        problems.append("no EA heartbeat (EA loading ~1 min after start, or EA removed from chart)")
    mode = (st or {}).get("mode", "?")
    lines.append(f"FOREX AI TRADER   {now:%Y-%m-%d %H:%M:%S} UTC   mode: {mode}"
                 + ("  (virtual trades only, no broker orders)" if mode == "PAPER" else ""))
    lines.append(f"SERVICES  API {'OK' if st else 'DOWN'} | MT5 terminal {'running' if terminal else 'DOWN'} | "
                 "EA heartbeat " + (f"{_fmt_age(hb_age)} ago" if hb_age is not None else "not received yet"))
    a = (st or {}).get("account")
    if a:
        lines.append(f"ACCOUNT   {a['login']}@{a['server']} {a['trade_mode']} | balance {a['balance']:,.2f} {a['currency']} | "
                     f"equity {a['equity']:,.2f} | daily loss {a['daily_loss_percent']:.2f}% | DD {a['drawdown_percent']:.2f}% | "
                     f"kill switch {'ON' if a['kill_switch'] else 'off'}")
        if a["kill_switch"]:
            problems.append("EA kill switch active")
    for sym, m in ((st or {}).get("symbols") or {}).items():
        age = (now - parse_iso(m["server_time"])).total_seconds()
        lines.append(f"MARKET    {sym} bid {m['bid']} ask {m['ask']} spread {m['spread_points']:.0f} pts | "
                     f"{'OPEN' if m['market_open'] else 'CLOSED'} | data {_fmt_age(age)} old")
        if m["market_open"] and age > 60:
            problems.append(f"{sym} market data stale")
    regs = (st or {}).get("regimes") or {}
    for sym in sorted({k.split()[0] for k in regs}):
        parts = [f"{k.split()[1]} {v['trend']}/{v['vol']}" for k, v in sorted(regs.items()) if k.split()[0] == sym]
        lines.append(f"REGIME    {sym} " + " | ".join(parts))
    strategies = (st or {}).get("strategies") or []
    if strategies:
        lines.append(f"STRATEGIES forward-tested on paper ({len(strategies)}): backtest OOS vs live paper")
        for v in strategies:
            pp = v["paper"]
            lines.append(f"  {v['symbol']} {v['timeframe']:3} {v['candidate'][:62]:62} OOS {v['oos_trades']:3}tr "
                         f"{v['oos_expectancy_r']:+.3f}R | paper {pp['closed']} closed {pp['total_r']:+.2f}R"
                         f"{' +1 open' if pp['open'] else ''} | {'VALIDATED' if v['status'] == 'VALIDATED' else 'not validated'}"
                         f"{' | ' + v['role'] if v.get('role') else ''}{' | SUSPENDED (' + v['degraded'] + ')' if v.get('degraded') else ''}")
    else:
        lines.append(f"STRATEGY  baseline {s.strategy.name} {s.strategy.timeframe} on {s.smoke_test.symbol} (no research run yet)")
    for d in db.query("SELECT ts, symbol, action, reason, payload FROM decisions ORDER BY id DESC LIMIT 3"):
        tf = json.loads(d["payload"] or "{}").get("timeframe", "")
        lines.append(f"  decided {d['ts'][11:19]} {d['symbol']} {tf:3} -> {d['action']:4} {d['reason'][:110]}")
    rs = _research_summary(s)
    lines.append("LEARNING  " + rs)
    news = (st or {}).get("news") or {}
    age = news.get("calendar_age_minutes")
    lines.append("NEWS      economic calendar " + (f"updated {age:.0f} min ago" if age is not None else "not received yet")
                 + (" - STALE: new entries blocked" if (age is None or age > s.news.stale_after_minutes) and s.news.block_when_stale else ""))
    for e in news.get("upcoming", [])[:5]:
        lines.append(f"          {e['time_utc'][5:16]} {e['currency']} {'HIGH' if e['importance'] >= 3 else 'MED '} {e['name'][:60]}"
                     + (f" (fcst {e['forecast']:g}, prev {e['previous']:g})" if e['forecast'] is not None and e['previous'] is not None else ""))
    p = (st or {}).get("paper")
    if p:
        for t in p["open"]:
            lines.append(f"PAPER     OPEN {t['side']} {t['symbol']} @ {t['open_price']} SL {t['sl']} TP {t['tp']} since {t['open_time']} | "
                         f"now {t.get('pnl_points', 0):+.1f} pts ({t.get('r_multiple', 0):+.2f} R, ~{t.get('est_pnl', 0):+.2f})")
        lines.append(f"PAPER     closed {p['closed_trades']} | win rate {p['win_rate'] if p['win_rate'] is not None else '-'} | "
                     f"total {p['total_r']:+.2f} R | PF {p['profit_factor'] or '-'} | est. P&L {p['est_pnl']:+.2f}")
    recent = db.query("SELECT side, symbol, timeframe, open_time, close_time, exit_reason, exit_detail, pnl_points, r_multiple "
                      "FROM paper_trades WHERE status='CLOSED' ORDER BY id DESC LIMIT 5")
    for t in recent:
        lines.append(f"          {t['close_time'][5:16]} {t['side']:4} {t['symbol']} {t['timeframe'] or '':3} {t['exit_reason']:8} "
                     f"{t['pnl_points']:+7.1f} pts {t['r_multiple']:+.2f} R {(t['exit_detail'] or '')[:50]}")
    hist = db.query("SELECT dataset, rows, first_bar, last_bar, issues FROM history_imports ORDER BY dataset")
    if hist:
        bad = [h["dataset"] for h in hist if json.loads(h["issues"] or "{}").get("status") not in ("IMPORTED", None)]
        lines.append(f"HISTORY   {len(hist)} datasets, {sum(h['rows'] or 0 for h in hist):,} bars, "
                     f"{min(h['first_bar'] or 'z' for h in hist)[:10]} -> {max(h['last_bar'] or '' for h in hist)[:16]}"
                     + (f" | not imported: {', '.join(bad)}" if bad else "") + " (details: make history)")
    else:
        lines.append("HISTORY   no export imported yet (EA exports ~30 s after start, importer runs every 60 s)")
    since = iso(now - timedelta(hours=24))
    errs = db.query("SELECT ts, source, message FROM errors WHERE ts > ? ORDER BY id DESC LIMIT 3", (since,))
    n_err = db.one("SELECT COUNT(*) n FROM errors WHERE ts > ?", (since,))["n"]
    lines.append(f"ERRORS    last 24 h: {n_err}" + "".join(f"\n          {e['ts']} {e['source']}: {e['message'][:100]}" for e in errs))
    lines.append("HEALTH    " + ("OK" if not problems else "PROBLEM: " + " | ".join(problems)))
    return "\n".join(lines), not problems


def _research_summary(s) -> str:
    import sqlite3
    f = PROJECT_ROOT / "data" / "research" / "research.db"
    if not f.exists():
        return "no research run yet (starts automatically once history is imported)"
    con = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
    runs, trials = con.execute("SELECT COUNT(*), COALESCE(SUM(trials),0) FROM research_runs").fetchone()
    last = con.execute("SELECT ts, trials, payload FROM research_runs ORDER BY ts DESC LIMIT 1").fetchone()
    try:
        models = dict(con.execute("SELECT status, COUNT(*) FROM models GROUP BY status").fetchall())
    except sqlite3.OperationalError:   # no ML model trained yet
        models = {}
    con.close()
    meta = json.loads(last[2])
    ml = (f"\n          ML models trained {sum(models.values())} (walk-forward models not counted): "
          + ", ".join(f"{k} {v}" for k, v in sorted(models.items()))) if models else ""
    return (f"{runs} research runs, {trials} strategy configurations tested in total; last {last[0][:16]} "
            f"({last[1]} trials, {len(meta.get('passed', []))} passed validation) - reports/research.html" + ml)


def cmd_monitor(args) -> int:
    import time
    s = load_settings()
    db = _db(s)
    while True:
        text, healthy = _monitor_screen(s, db)
        if args.once:
            print(text)
            return 0 if healthy else 1
        print("\033[2J\033[H" + text + f"\n\nrefresh every {args.interval} s, Ctrl+C to quit", flush=True)
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0


def cmd_history(args) -> int:
    from forex_trader.market_data.history import import_all
    s = load_settings()
    if args.export_now:
        mt5.HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        (mt5.HISTORY_DIR / "EXPORT_NOW").write_text("1\n")
        print("export requested; the running EA picks it up within seconds, the API imports it within 60 s")
        return 0
    if not mt5.HISTORY_DIR.exists():
        print(f"no EA export yet in {mt5.HISTORY_DIR} (the EA exports ~30 s after `make start`)")
        return 1
    for r in import_all(mt5.HISTORY_DIR, s, _db(s), force=args.force):
        print(f"{r.dataset:12} {r.status:10} rows={r.rows} {r.first_bar or ''} -> {r.last_bar or ''} {r.issues or ''}")
    return 0


def cmd_wait_ready(args) -> int:
    """Used by `make start`: wait until the EA reports in, then print the monitor once."""
    import time
    s = load_settings()
    db = _db(s)
    started = utcnow()
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        # only a heartbeat received after this command started proves the (re)started EA is alive
        hb = db.one("SELECT ts FROM heartbeats ORDER BY id DESC LIMIT 1")
        if hb and parse_iso(hb["ts"]) > started:
            time.sleep(6)   # let account state and market data arrive too
            break
        time.sleep(2)
    text, healthy = _monitor_screen(s, db)
    print(text)
    return 0 if healthy else 1


def cmd_backtest(args) -> int:
    import pandas as pd
    from forex_trader.backtesting.engine import Costs, point_size, run_backtest
    from forex_trader.backtesting.metrics import summarize
    from forex_trader.strategies.library import MAX_LOOKBACK, STRATEGIES
    s = load_settings()
    f = s.path(s.history.output_dir) / f"{args.symbol}_{args.timeframe}.parquet"
    if not f.exists():
        print(f"missing {f} - run `make start` and wait for the history export")
        return 1
    df = pd.read_parquet(f)
    df = df[df["time"] < pd.Timestamp(args.end, tz="UTC")].reset_index(drop=True)
    params = json.loads(args.params)
    sig = STRATEGIES[args.strategy][0](df, **params)
    sig[(df["time"] < pd.Timestamp(args.start, tz="UTC")).to_numpy()] = 0
    sig[:MAX_LOOKBACK] = 0
    kw = dict(sl_points=args.sl_points, tp_points=args.tp_points) if args.sl_points else dict(sl_atr=args.sl_atr, tp_atr=args.tp_atr)
    tr = run_backtest(df, sig, point=point_size(args.symbol), costs=Costs(args.spread, args.slippage, 0), **kw)
    years = (pd.Timestamp(args.end) - pd.Timestamp(args.start)).days / 365.25
    print(json.dumps({"strategy": args.strategy, "params": params, "symbol": args.symbol, "timeframe": args.timeframe,
                      "period": [args.start, args.end], **summarize(tr, s.trading.risk_per_trade_percent, years)}, indent=1))
    print("BACKTEST result (historical simulation, not validation, not demo performance)")
    return 0


def cmd_news(args) -> int:
    from forex_trader.news.calendar import calendar_age_minutes, currencies, events_between
    s = load_settings()
    db = _db(s)
    age = calendar_age_minutes(db)
    print(f"calendar updated: {f'{age:.0f} min ago' if age is not None else 'never'}")
    ccys = tuple(sorted({c for sym in s.symbols for c in currencies(sym)}))
    for e in events_between(db, ccys, utcnow() - timedelta(hours=2), utcnow() + timedelta(days=args.days), args.importance):
        print(f"{e['time_utc'][:16]} {e['currency']} {'HIGH' if e['importance'] >= 3 else 'MED '} {e['name'][:70]:70} "
              f"actual={e['actual']} forecast={e['forecast']} previous={e['previous']}")
    return 0


def cmd_kill(args) -> int:
    mt5.EA_FILES_DIR.mkdir(parents=True, exist_ok=True)
    if args.off:
        mt5.KILL_FILE.unlink(missing_ok=True)
        print("kill switch file removed (EA drawdown latch, if any, is NOT reset)")
    else:
        mt5.KILL_FILE.write_text("kill\n")
        print(f"kill switch ACTIVE: {mt5.KILL_FILE}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="forex-trader")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-env").set_defaults(fn=cmd_init_env)
    cp = sub.add_parser("configure-mt5")
    cp.add_argument("--with-credentials", action="store_true")
    cp.set_defaults(fn=cmd_configure_mt5)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sp = sub.add_parser("smoke-test")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--reset", action="store_true")
    sp.set_defaults(fn=cmd_smoke_test)
    sub.add_parser("report").set_defaults(fn=cmd_report)
    sub.add_parser("paper-close-all").set_defaults(fn=cmd_paper_close_all)
    d = sub.add_parser("dashboard")
    d.add_argument("--no-open", action="store_true")
    d.set_defaults(fn=cmd_dashboard)
    mp = sub.add_parser("monitor")
    mp.add_argument("--once", action="store_true")
    mp.add_argument("--interval", type=int, default=5)
    mp.set_defaults(fn=cmd_monitor)
    hp = sub.add_parser("history")
    hp.add_argument("--export-now", action="store_true", help="ask the running EA to export history immediately")
    hp.add_argument("--force", action="store_true", help="re-import even unchanged exports")
    hp.set_defaults(fn=cmd_history)
    bp = sub.add_parser("backtest")
    bp.add_argument("--strategy", default="ma_crossover")
    bp.add_argument("--params", default='{"fast": 10, "slow": 30}')
    bp.add_argument("--symbol", default="EURUSD")
    bp.add_argument("--timeframe", default="M15")
    bp.add_argument("--start", default="2025-01-01")
    bp.add_argument("--end", default="2026-01-01")
    bp.add_argument("--sl-points", type=float, default=200)
    bp.add_argument("--tp-points", type=float, default=300)
    bp.add_argument("--sl-atr", type=float, default=1.5)
    bp.add_argument("--tp-atr", type=float, default=3.0)
    bp.add_argument("--spread", type=float, default=5)
    bp.add_argument("--slippage", type=float, default=1)
    bp.set_defaults(fn=cmd_backtest)
    np_ = sub.add_parser("news")
    np_.add_argument("--days", type=int, default=2)
    np_.add_argument("--importance", type=int, default=2)
    np_.set_defaults(fn=cmd_news)
    wp = sub.add_parser("wait-ready")
    wp.add_argument("--timeout", type=int, default=120)
    wp.set_defaults(fn=cmd_wait_ready)
    kp = sub.add_parser("kill")
    kp.add_argument("--off", action="store_true")
    kp.set_defaults(fn=cmd_kill)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
