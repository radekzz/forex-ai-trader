"""Localhost-only FastAPI bridge between the MT5 Expert Advisor and the Python engine."""
from __future__ import annotations

import hmac
import logging
import os
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from forex_trader.config import Settings, load_env, load_settings
from forex_trader.execution.engine import Engine
from forex_trader.execution.file_bridge import FileBridge
from forex_trader.models import AccountState, ExecutionReport, Heartbeat, MarketData
from forex_trader.persistence.db import Database
from forex_trader.timeutil import iso, parse_iso, utcnow

log = logging.getLogger("api")


def _research_due(settings: Settings, db: Database, every_hours: float) -> bool:
    """Due when the last successful run (selection file) is older than `every_hours` and no run was started
    within the last `every_hours` either - a failing run is retried once per period, never in a loop."""
    if every_hours <= 0:
        return False
    f = settings.path(settings.paper.selection_file)
    if f.exists() and (time.time() - f.stat().st_mtime) < every_hours * 3600:
        return False
    started = db.get_state("research_started_at")
    return not started or (utcnow() - parse_iso(started)).total_seconds() > every_hours * 3600


def _jobs_loop(settings: Settings, db: Database, history_src: Path | None, calendar_src: Path | None,
               stop: threading.Event, every: float = 60.0) -> None:
    """Background automation: import EA history and calendar exports, run research when due (subprocess)."""
    from forex_trader.config import PROJECT_ROOT
    from forex_trader.market_data.history import import_all
    from forex_trader.news.calendar import import_calendar
    from forex_trader.research.runner import load_research_cfg
    research: subprocess.Popen | None = None
    logf = None
    first = True
    feeds_last = rates_last = 0.0
    mt5_last, mt5_attempts = time.time(), 0   # grace period: no watchdog relaunch in the bridge's first 10 min
    while first or not stop.wait(every):
        first = False
        try:
            if history_src and history_src.exists():
                for r in import_all(history_src, settings, db):
                    if r.status != "UNCHANGED":
                        log.info("history %s: %s rows=%s issues=%s", r.dataset, r.status, r.rows, r.issues)
            if calendar_src and calendar_src.exists():
                n = import_calendar(calendar_src, settings, db)
                if n:
                    log.info("calendar: %d events upserted", n)
            if research is not None and research.poll() is not None:
                log.info("research run finished with exit code %s", research.returncode)
                if research.returncode != 0:
                    db.log_error("research", f"research run failed with exit code {research.returncode}, see logs/research.log")
                research = None
                logf.close()
            have_data = any(settings.path(settings.history.output_dir).glob("*.parquet"))
            if research is None and have_data and _research_due(settings, db, load_research_cfg().get("run_every_hours", 24)):
                logf = open(PROJECT_ROOT / "logs" / "research.log", "a")
                # low CPU priority via nice(1); no preexec_fn (unsafe in a multithreaded process)
                research = subprocess.Popen(["nice", "-n", "10", sys.executable, "-m", "forex_trader.research.runner"],
                                            cwd=PROJECT_ROOT, stdout=logf, stderr=subprocess.STDOUT)
                db.set_state("research_started_at", iso(utcnow()))
                log.info("research run started (pid %s)", research.pid)
            # MT5 watchdog: no EA heartbeat for 3 min and no terminal process -> relaunch it. Not during the first
            # 10 min of the bridge (start.sh launches MT5 itself), never while `make stop` runs (run/stopping) or the
            # bridge is shutting down, at most every 10 min and 3 times in a row without a fresh heartbeat.
            hb = db.one("SELECT ts FROM heartbeats ORDER BY id DESC LIMIT 1")
            hb_age = (utcnow() - parse_iso(hb["ts"])).total_seconds() if hb else None
            if hb_age is not None and hb_age < 60:
                mt5_attempts = 0
            if (settings.app.mt5_watchdog and hb_age is not None and hb_age > 180 and time.time() - mt5_last >= 600
                    and not stop.is_set() and not (PROJECT_ROOT / "run" / "stopping").exists()
                    and subprocess.run(["pgrep", "-f", "terminal64.exe"], capture_output=True).returncode != 0):
                mt5_last = time.time()
                if mt5_attempts >= 3:
                    if mt5_attempts == 3:
                        db.log_error("watchdog", "MT5 relaunched 3 times without an EA heartbeat - giving up (make start)")
                        mt5_attempts += 1
                else:
                    mt5_attempts += 1
                    db.log_error("watchdog", f"MT5 terminal not running (no EA heartbeat for {hb_age:.0f} s) - relaunch {mt5_attempts}/3")
                    with open(PROJECT_ROOT / "logs" / "mt5.log", "a") as mlog:
                        subprocess.Popen([str(PROJECT_ROOT / "scripts" / "start_mt5.sh")], cwd=PROJECT_ROOT,
                                         stdout=mlog, stderr=subprocess.STDOUT, start_new_session=True)
            rates_file = PROJECT_ROOT / "data" / "rates" / "policy_rates.parquet"
            if time.time() - rates_last >= 86400 and (not rates_file.exists() or time.time() - rates_file.stat().st_mtime > 7 * 86400):
                rates_last = time.time()   # official BIS policy rates, weekly; a failure retries the next day
                try:   # separate nice'd process with a deadline: download + parse never load the bridge process
                    res = subprocess.run(["nice", "-n", "10", sys.executable, "-m", "forex_trader.market_data.rates"],
                                         cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=900)
                    if res.returncode != 0:
                        raise RuntimeError((res.stderr or res.stdout)[-300:])
                    log.info("policy rates refreshed")
                except Exception as e:
                    db.log_error("rates", f"BIS policy rate refresh failed: {e!r}"[:300])
            if settings.news_feeds.enabled and time.time() - feeds_last >= settings.news_feeds.poll_minutes * 60:
                from forex_trader.news.feeds import fetch as fetch_feeds
                feeds_last = time.time()
                n = fetch_feeds(db, settings.news_feeds.feeds, utcnow())
                if n:
                    log.info("central bank feeds: %d new items", n)
            try:   # results page for the owner (reports/dashboard.html), refreshed every cycle
                from forex_trader.reporting.dashboard import build_dashboard
                build_dashboard(db, settings)
            except Exception as e:
                log.warning("dashboard build failed: %r", e)
        except Exception as e:
            log.exception("background job cycle failed")
            try:
                db.log_error("jobs", f"cycle failed: {e!r}")
            except Exception:
                log.exception("could not record job error")
    if research is not None and research.poll() is None:   # shutdown: do not leave an orphaned run behind
        research.terminate()


def create_app(settings: Settings | None = None, db: Database | None = None, token: str | None = None,
               file_bridge_dir: Path | None = None, history_dir: Path | None = None,
               calendar_dir: Path | None = None) -> FastAPI:
    """file_bridge_dir: MT5 Common Files bridge directory; None disables the file transport."""
    load_env()
    settings = settings or load_settings()
    db = db or Database(settings.path(settings.app.db_path))
    token = token or os.environ.get(settings.api.token_env, "")
    if len(token) < 16:
        raise RuntimeError(f"{settings.api.token_env} missing or too short; run `make setup`")
    engine = Engine(settings, db)
    bridge = FileBridge(engine, file_bridge_dir, token, settings.symbols) if file_bridge_dir else None

    hist_stop = threading.Event()

    @asynccontextmanager
    async def lifespan(_app):
        if bridge:
            bridge.start()
            log.info("file bridge polling %s", file_bridge_dir)
        jobs = None
        if history_dir or calendar_dir:
            jobs = threading.Thread(target=_jobs_loop, args=(settings, db, history_dir, calendar_dir, hist_stop),
                                    name="background-jobs", daemon=True)
            jobs.start()
        yield
        hist_stop.set()
        if jobs:
            jobs.join(timeout=15)   # lets the loop terminate a running research subprocess
        if bridge:
            bridge.stop()

    app = FastAPI(title="Forex AI Trader bridge", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.engine = engine
    app.state.file_bridge = bridge

    def auth(x_auth_token: str = Header(default="")) -> None:
        if not hmac.compare_digest(x_auth_token.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.middleware("http")
    async def localhost_only(request: Request, call_next):
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "testclient"):
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(Exception)
    async def on_error(request: Request, exc: Exception):
        db.log_error("api", f"{request.url.path}: {exc!r}")
        return JSONResponse({"detail": "internal error"}, status_code=500)

    dashboard_file = Path(__file__).with_name("dashboard.html")
    allowed_hosts = {f"127.0.0.1:{settings.api.port}", f"localhost:{settings.api.port}", f"[::1]:{settings.api.port}"}
    if os.environ.get("PYTEST_CURRENT_TEST"):   # FastAPI TestClient host, only while running the test suite
        allowed_hosts.add("testserver")
    page_headers = {"X-Frame-Options": "DENY", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                               "img-src 'self' data:; frame-ancestors 'none'"}

    def local_host(request: Request) -> None:
        # read-only owner views: localhost only (middleware) + Host check against DNS rebinding
        if request.headers.get("host", "") not in allowed_hosts:
            raise HTTPException(status_code=403, detail="forbidden host")

    @app.get("/dashboard", dependencies=[Depends(local_host)])
    def dashboard_page():
        return HTMLResponse(dashboard_file.read_text(encoding="utf-8"), headers=page_headers)

    @app.get("/api/dashboard", dependencies=[Depends(local_host)])
    def dashboard_api():
        from forex_trader.reporting.live import dashboard_data
        return JSONResponse(dashboard_data(engine), headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/health")
    def health():
        return {"status": "ok", "time": iso(utcnow())}

    @app.post("/heartbeat", dependencies=[Depends(auth)])
    def heartbeat(hb: Heartbeat):
        engine.on_heartbeat(hb)
        return {"ok": True, "time": iso(utcnow())}

    @app.post("/account-state", dependencies=[Depends(auth)])
    def account_state(a: AccountState):
        engine.on_account_state(a)
        return {"ok": True}

    @app.post("/market-data", dependencies=[Depends(auth)])
    def market_data(m: MarketData):
        engine.on_market_data(m)
        return {"ok": True}

    @app.get("/signals", dependencies=[Depends(auth)])
    def signals(symbol: str):
        return {"signals": engine.pending_signals(symbol), "time": iso(utcnow())}

    @app.post("/execution-report", dependencies=[Depends(auth)])
    def execution_report(rep: ExecutionReport):
        fresh = engine.on_execution_report(rep)
        return {"ok": True, "duplicate": not fresh}

    @app.get("/status", dependencies=[Depends(auth)])
    def status():
        return engine.status()

    return app


def main() -> None:
    import uvicorn
    load_env()
    s = load_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from forex_trader import mt5
    bridge_dir = mt5.EA_FILES_DIR / "bridge" if mt5.COMMON_FILES.exists() else None
    hist_dir = mt5.HISTORY_DIR if mt5.COMMON_FILES.exists() else None
    cal_dir = mt5.CALENDAR_DIR if mt5.COMMON_FILES.exists() else None
    uvicorn.run(create_app(s, file_bridge_dir=bridge_dir, history_dir=hist_dir, calendar_dir=cal_dir), host=s.api.host, port=s.api.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
