#!/usr/bin/env bash
# Start the local bridge API (background) and the MetaTrader 5 terminal with the EA attached.
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/mt5env.sh
mkdir -p run logs
PY=.venv/bin/python
if [ -f run/api.pid ] && kill -0 "$(cat run/api.pid)" 2>/dev/null; then
  echo "bridge API already running (pid $(cat run/api.pid))"
else
  nohup "$PY" -m forex_trader.api.server >> logs/api.log 2>&1 &
  echo $! > run/api.pid
  for i in $(seq 1 30); do curl -sf http://127.0.0.1:8765/health >/dev/null && break; sleep 0.5; done
  curl -sf http://127.0.0.1:8765/health >/dev/null && echo "bridge API started (pid $(cat run/api.pid))" || { echo "bridge API failed to start, see logs/api.log"; exit 1; }
fi
if pgrep -f "terminal64.exe" >/dev/null; then
  echo "MetaTrader 5 terminal already running"
  echo "NOTE: if it was started from the GUI, the EA must be attached manually (see docs/MT5_SETUP.md)"
else
  "$PY" -m forex_trader.cli configure-mt5 --with-credentials >/dev/null
  # A wineserver left behind by the GUI launcher blocks CLI wine clients; it is safe to stop when no terminal runs.
  pkill -f "MetaTrader 5.app/Contents/SharedSupport/wine/.*/wineserver" 2>/dev/null || true
  (cd "$MT5_DIR" && nohup "$WINE" terminal64.exe '/config:config\fat_startup.ini' >> "$OLDPWD/logs/mt5.log" 2>&1 &)
  echo "MetaTrader 5 terminal starting with ForexAITrader EA on EURUSD"
  # remove any password from the startup config once the terminal has read it
  (sleep 45; "$PY" -m forex_trader.cli configure-mt5 >/dev/null 2>&1) &
fi
echo "waiting for the EA to report in (up to 2 min)..."
"$PY" -m forex_trader.cli wait-ready --timeout 120 || echo "not healthy yet - check again with: make monitor"
echo
echo "Dashboard: http://127.0.0.1:8765/dashboard (make dashboard)    |    terminal: make monitor    |    stop: make stop"
