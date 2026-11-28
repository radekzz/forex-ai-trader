"""Localhost-only FastAPI bridge between the MT5 Expert Advisor and the Python engine."""
from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from forex_trader.config import Settings, load_env, load_settings
from forex_trader.execution.engine import Engine
from forex_trader.execution.file_bridge import FileBridge
from forex_trader.models import AccountState, ExecutionReport, Heartbeat, MarketData
from forex_trader.persistence.db import Database
from forex_trader.timeutil import iso, utcnow

log = logging.getLogger("api")


def create_app(settings: Settings | None = None, db: Database | None = None, token: str | None = None,
               file_bridge_dir: Path | None = None) -> FastAPI:
    """file_bridge_dir: MT5 Common Files bridge directory; None disables the file transport."""
    load_env()
    settings = settings or load_settings()
    db = db or Database(settings.path(settings.app.db_path))
    token = token or os.environ.get(settings.api.token_env, "")
    if len(token) < 16:
        raise RuntimeError(f"{settings.api.token_env} missing or too short; run `make setup`")
    engine = Engine(settings, db)
    bridge = FileBridge(engine, file_bridge_dir, token, settings.symbols) if file_bridge_dir else None

    @asynccontextmanager
    async def lifespan(_app):
        if bridge:
            bridge.start()
            log.info("file bridge polling %s", file_bridge_dir)
        yield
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
    uvicorn.run(create_app(s, file_bridge_dir=bridge_dir), host=s.api.host, port=s.api.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
