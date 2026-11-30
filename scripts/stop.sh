#!/usr/bin/env bash
# Safe shutdown: stop the terminal gracefully (server-side SL/TP stay active at the broker), then the API.
set -uo pipefail
cd "$(dirname "$0")/.."
source scripts/mt5env.sh
mkdir -p run && touch run/stopping   # tells the bridge's MT5 watchdog not to relaunch the terminal
trap 'rm -f run/stopping' EXIT
if pgrep -f "terminal64.exe" >/dev/null; then
  (cd "$MT5_DIR" && timeout 30 "$WINE" taskkill /im terminal64.exe >/dev/null 2>&1) || true
  for i in $(seq 1 30); do pgrep -f terminal64.exe >/dev/null || break; sleep 1; done
  pgrep -f terminal64.exe >/dev/null && echo "terminal did not exit gracefully; leaving it running" || echo "MetaTrader 5 terminal stopped"
fi
if [ -f run/api.pid ] && kill -0 "$(cat run/api.pid)" 2>/dev/null; then
  pid="$(cat run/api.pid)"
  kill "$pid"
  # graceful shutdown can take ~15 s (background jobs terminate a running research subprocess)
  for i in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
  kill -0 "$pid" 2>/dev/null && { echo "bridge API did not exit, sending SIGKILL"; kill -9 "$pid"; }
  rm -f run/api.pid && echo "bridge API stopped"
else
  rm -f run/api.pid; echo "bridge API not running"
fi
