#!/usr/bin/env bash
# Safe shutdown: stop the terminal gracefully (server-side SL/TP stay active at the broker), then the API.
set -uo pipefail
cd "$(dirname "$0")/.."
source scripts/mt5env.sh
if pgrep -f "terminal64.exe" >/dev/null; then
  (cd "$MT5_DIR" && timeout 30 "$WINE" taskkill /im terminal64.exe >/dev/null 2>&1) || true
  for i in $(seq 1 30); do pgrep -f terminal64.exe >/dev/null || break; sleep 1; done
  pgrep -f terminal64.exe >/dev/null && echo "terminal did not exit gracefully; leaving it running" || echo "MetaTrader 5 terminal stopped"
fi
if [ -f run/api.pid ] && kill -0 "$(cat run/api.pid)" 2>/dev/null; then
  kill "$(cat run/api.pid)" && rm -f run/api.pid && echo "bridge API stopped"
else
  rm -f run/api.pid; echo "bridge API not running"
fi
