"""File-based transport between the EA and the engine, using the MT5 Common Files directory.

Used because the MT5 macOS build stores the WebRequest URL allow-list in an encrypted settings
file that cannot be configured without the GUI. Message semantics are identical to the HTTP API:

  EA  -> Python: <common>/ForexAITrader/bridge/out/<utc>_<seq>.json
                 {"type": "/heartbeat"|"/account-state"|"/market-data"|"/execution-report",
                  "token": "...", "body": {...}}
  Python -> EA : <common>/ForexAITrader/bridge/in/signals_<SYMBOL>.json  (atomic replace)
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import threading
from pathlib import Path

from pydantic import ValidationError

from forex_trader.execution.engine import Engine
from forex_trader.models import AccountState, ExecutionReport, Heartbeat, MarketData
from forex_trader.timeutil import iso, utcnow

log = logging.getLogger("file_bridge")

HANDLERS = {
    "/heartbeat": (Heartbeat, "on_heartbeat"),
    "/account-state": (AccountState, "on_account_state"),
    "/market-data": (MarketData, "on_market_data"),
    "/execution-report": (ExecutionReport, "on_execution_report"),
}


class FileBridge:
    def __init__(self, engine: Engine, root: Path, token: str, symbols: list[str], interval: float = 0.5):
        self.engine, self.root, self.token, self.symbols, self.interval = engine, Path(root), token, symbols, interval
        self.out_dir = self.root / "out"
        self.in_dir = self.root / "in"
        self.rejected_dir = self.root / "rejected"
        for d in (self.out_dir, self.in_dir, self.rejected_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # one polling cycle; returns number of processed messages (used by tests)
    def poll_once(self) -> int:
        n = 0
        for f in sorted(self.out_dir.glob("*.json")):
            self._handle(f)
            n += 1
        for sym in self.symbols:
            self._write_signals(sym)
        return n

    def _handle(self, f: Path) -> None:
        try:
            raw = f.read_text(encoding="utf-8", errors="replace")
            msg = json.loads(raw)
            if not isinstance(msg, dict) or not isinstance(msg.get("body"), dict):
                raise ValueError("message must be an object with an object body")
            if not hmac.compare_digest(str(msg.get("token", "")).encode(), self.token.encode()):
                raise PermissionError("invalid token")
            model, method = HANDLERS[msg["type"]]
            getattr(self.engine, method)(model.model_validate(msg["body"]))
            f.unlink(missing_ok=True)
        except (ValueError, KeyError, TypeError, AttributeError, PermissionError, ValidationError) as e:
            self.engine.db.log_error("file_bridge", f"{f.name}: {e.__class__.__name__}: {str(e)[:300]}")
            f.replace(self.rejected_dir / f.name)
        except Exception as e:  # keep the bridge alive; message stays for retry
            self.engine.db.log_error("file_bridge", f"{f.name}: unexpected {e!r}")

    def _write_signals(self, symbol: str) -> None:
        # The shared token lets the EA reject signal files not written by this bridge.
        data = {"signals": self.engine.pending_signals(symbol), "time": iso(utcnow()), "token": self.token}
        target = self.in_dir / f"signals_{symbol}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as e:
                log.exception("file bridge cycle failed")
                self.engine.db.log_error("file_bridge", f"cycle failed: {e!r}")
            self._stop.wait(self.interval)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="file-bridge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
