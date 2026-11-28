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
from forex_trader.timeutil import parse_iso, utcnow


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
    kp = sub.add_parser("kill")
    kp.add_argument("--off", action="store_true")
    kp.set_defaults(fn=cmd_kill)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
