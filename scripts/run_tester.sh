#!/usr/bin/env bash
# Run the EA's tester baseline (MA crossover, no bridge) in the MT5 Strategy Tester.
# Requires a logged-in account (the tester refuses to start otherwise). Stops a running terminal first.
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/mt5env.sh
command -v timeout >/dev/null || { echo "timeout (brew coreutils) is required"; exit 1; }
./scripts/stop.sh >/dev/null || true
write_tester_ini() {  # $1 = "creds" to include the demo password from .env (removed again after the run)
.venv/bin/python - "$1" <<'PY'
import os, sys
os.umask(0o077)
from forex_trader import mt5
from forex_trader.config import load_env
load_env()
common = []
if os.environ.get("FAT_MT5_LOGIN") and os.environ.get("FAT_MT5_SERVER"):
    common = ["[Common]", f"Login={os.environ['FAT_MT5_LOGIN']}", f"Server={os.environ['FAT_MT5_SERVER']}"]
    if sys.argv[1] == "creds" and os.environ.get("FAT_MT5_PASSWORD"):
        common.append(f"Password={os.environ['FAT_MT5_PASSWORD']}")
(mt5.MQL5_DIR / "Profiles/Tester").mkdir(parents=True, exist_ok=True)
mt5.write_ini_utf16(mt5.MQL5_DIR / "Profiles/Tester/FAT_tester.set",  # the tester only reads presets from here
    "InpAllowStrategyTrading=true\nInpAllowSmokeTest=false\nInpApiToken=tester-mode-no-bridge-token\n")
ini = mt5.MT5_DIR / "config/fat_tester.ini"
mt5.write_ini_utf16(ini, "\n".join(common + [
    "[Tester]", r"Expert=ForexAITrader\ForexAITrader", "ExpertParameters=FAT_tester.set", "Symbol=EURUSD",
    "Period=M15", "Model=1", "FromDate=2025.01.01", "ToDate=2025.12.31", "Deposit=10000", "Currency=EUR",
    "Leverage=100", "Report=tester_ma_baseline", "ReplaceReport=1", "ShutdownTerminal=1", "Optimization=0", ""]))
os.chmod(ini, 0o600)
PY
}
# never leave the demo password on disk, even on Ctrl-C or errors
trap 'write_tester_ini nocreds >/dev/null 2>&1 || rm -f "$MT5_DIR/config/fat_tester.ini"' EXIT
write_tester_ini creds
(cd "$MT5_DIR" && timeout 1800 "$WINE" terminal64.exe '/config:config\fat_tester.ini' >/dev/null 2>&1) || true
write_tester_ini nocreds
L=$(ls -t "$MT5_DIR/logs/"2*.log | head -1)
iconv -f UTF-16LE -t UTF-8 "$L" | grep -i -E "tester|report" | tail -10
mkdir -p reports
for f in "$MT5_DIR"/tester_ma_baseline*; do [ -e "$f" ] && cp "$f" reports/ && echo "report copied: reports/$(basename "$f")"; done
