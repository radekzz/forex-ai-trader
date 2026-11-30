#!/usr/bin/env bash
# Shared paths for the official MetaTrader 5 macOS app (Wine-wrapped, runs under Rosetta).
MT5_APP="${MT5_APP:-$HOME/Applications/MetaTrader 5.app}"
[ -d "$MT5_APP" ] || MT5_APP="/Applications/MetaTrader 5.app"
export WINEPREFIX="${WINEPREFIX:-$HOME/Library/Application Support/net.metaquotes.wine.metatrader5}"
export WINEDEBUG=-all
WINE="$MT5_APP/Contents/SharedSupport/wine/bin/wine"
MT5_DIR="$WINEPREFIX/drive_c/Program Files/MetaTrader 5"
MT5_WIN_DIR='C:\Program Files\MetaTrader 5'
MQL5_DIR="$MT5_DIR/MQL5"
COMMON_FILES="$WINEPREFIX/drive_c/users/$USER/AppData/Roaming/MetaQuotes/Terminal/Common/Files"
# Homebrew tools (coreutils `timeout`) are not on PATH in non-login shells.
case ":$PATH:" in *:/opt/homebrew/bin:*) ;; *) export PATH="/opt/homebrew/bin:$PATH" ;; esac
