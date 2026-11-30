#!/usr/bin/env bash
# Launch the MetaTrader 5 terminal with the EA attached (used by start.sh and by the bridge's MT5 watchdog).
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/mt5env.sh
mkdir -p logs
PY=.venv/bin/python
mkdir -p run
# one launcher at a time (start.sh and the bridge watchdog); a lock older than 2 min is stale
find run -maxdepth 1 -name mt5_start.lock -mmin +2 -exec rmdir {} \; 2>/dev/null || true
mkdir run/mt5_start.lock 2>/dev/null || { echo "another MT5 launch is in progress"; exit 0; }
trap 'rmdir run/mt5_start.lock 2>/dev/null || true' EXIT
if pgrep -f "terminal64.exe" >/dev/null; then
  echo "MetaTrader 5 terminal already running"
  exit 0
fi
"$PY" -m forex_trader.cli configure-mt5 --with-credentials >/dev/null
# A wineserver left behind by the GUI launcher blocks CLI wine clients; it is safe to stop when no terminal runs.
pkill -f "MetaTrader 5.app/Contents/SharedSupport/wine/.*/wineserver" 2>/dev/null || true
ROOT="$PWD"
(cd "$MT5_DIR" && nohup "$WINE" terminal64.exe '/config:config\fat_startup.ini' >> "$ROOT/logs/mt5.log" 2>&1 &)
echo "MetaTrader 5 terminal starting with ForexAITrader EA on EURUSD"
# remove any password from the startup config once the terminal has read it
nohup bash -c "sleep 45; '$PY' -m forex_trader.cli configure-mt5 >/dev/null || echo 'password scrub failed'" \
  </dev/null >> "$ROOT/logs/mt5.log" 2>&1 &
sleep 5   # keep the lock while the terminal process appears
