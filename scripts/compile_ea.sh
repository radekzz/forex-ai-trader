#!/usr/bin/env bash
# Install and compile the Expert Advisor with the bundled MetaEditor (CLI mode).
# Note: paths must be relative to the MT5 directory; absolute paths with spaces are silently ignored.
set -euo pipefail
cd "$(dirname "$0")/.."
source scripts/mt5env.sh
D="$MQL5_DIR/Experts/ForexAITrader"
mkdir -p "$D"
cp metatrader/Experts/ForexAITrader.mq5 "$D/ForexAITrader.mq5"
rm -f "$D/compile.log" "$D/ForexAITrader.ex5"
(cd "$MT5_DIR" && timeout 240 "$WINE" metaeditor64.exe \
  '/compile:MQL5\Experts\ForexAITrader\ForexAITrader.mq5' \
  '/log:MQL5\Experts\ForexAITrader\compile.log' >/dev/null 2>&1) || true
[ -f "$D/compile.log" ] && iconv -f UTF-16LE -t UTF-8 "$D/compile.log" | tr -d '\r' | grep -v -E 'information: (generating|code|compiling|including)|^\s*$' | tail -25
if [ -f "$D/ForexAITrader.ex5" ] && iconv -f UTF-16LE -t UTF-8 "$D/compile.log" | grep -q "Result: 0 errors"; then
  echo "COMPILE_OK"
else
  echo "COMPILE_FAILED"; exit 1
fi
