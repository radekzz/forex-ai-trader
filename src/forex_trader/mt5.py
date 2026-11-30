"""Helpers for the official MetaTrader 5 macOS app (Wine prefix layout, config files)."""
from __future__ import annotations

import os
from pathlib import Path

from forex_trader.config import Settings

WINEPREFIX = Path(os.environ.get(
    "WINEPREFIX", Path.home() / "Library/Application Support/net.metaquotes.wine.metatrader5"))
MT5_DIR = WINEPREFIX / "drive_c/Program Files/MetaTrader 5"
MQL5_DIR = MT5_DIR / "MQL5"
COMMON_FILES = WINEPREFIX / f"drive_c/users/{os.environ.get('USER', 'user')}/AppData/Roaming/MetaQuotes/Terminal/Common/Files"
EA_FILES_DIR = COMMON_FILES / "ForexAITrader"
KILL_FILE = EA_FILES_DIR / "KILL"
HISTORY_DIR = EA_FILES_DIR / "history"
CALENDAR_DIR = EA_FILES_DIR / "calendar"


def read_ini(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig", errors="replace")


def write_ini_utf16(path: Path, text: str) -> None:
    path.write_bytes(b"\xff\xfe" + text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le"))


def set_ini_section(text: str, section: str, values: dict[str, str]) -> str:
    """Set keys inside [section], creating the section if missing. Other content untouched."""
    lines = text.replace("\r\n", "\n").split("\n")
    out, i, found = [], 0, False
    while i < len(lines):
        line = lines[i]
        out.append(line)
        if line.strip().lower() == f"[{section.lower()}]":
            found = True
            pending = dict(values)
            i += 1
            while i < len(lines) and not lines[i].startswith("["):
                k = lines[i].split("=", 1)[0].strip()
                if k in pending:
                    out.append(f"{k}={pending.pop(k)}")
                elif lines[i].strip():
                    out.append(lines[i])
                i += 1
            out.extend(f"{k}={v}" for k, v in pending.items())
            continue
        i += 1
    if not found:
        while out and not out[-1].strip():
            out.pop()
        out.append(f"[{section}]")
        out.extend(f"{k}={v}" for k, v in values.items())
    return "\n".join(out).rstrip("\n") + "\n"


def api_base(s: Settings) -> str:
    return f"http://{s.api.host}:{s.api.port}"


def configure_terminal(s: Settings, token: str, with_credentials: bool = False) -> dict[str, str]:
    """Allow algo trading + WebRequest to the local bridge, write EA preset and startup config."""
    common = MT5_DIR / "config/common.ini"
    text = read_ini(common) if common.exists() else ""
    text = set_ini_section(text, "Experts", {
        "AllowLiveTrading": "1", "AllowDllImport": "0", "Enabled": "1", "Account": "0", "Profile": "0",
        "WebRequest": "1", "WebRequestUrl": api_base(s)})
    write_ini_utf16(common, text)

    presets = MQL5_DIR / "Presets"
    presets.mkdir(parents=True, exist_ok=True)
    t = s.trading
    params = {
        "InpTransport": "0", "InpApiBase": api_base(s), "InpApiToken": token, "InpTimerSeconds": "2", "InpBarsToSend": "300",
        "InpTimeframe": {"M1": "1", "M5": "5", "M15": "15", "M30": "30", "H1": "16385", "H4": "16388", "D1": "16408"}[s.strategy.timeframe],
        "InpAllowStrategyTrading": "true" if t.enabled else "false", "InpAllowSmokeTest": "true",
        "InpKillSwitch": "false", "InpRiskPercent": str(t.risk_per_trade_percent),
        "InpMaxDailyLossPercent": str(t.max_daily_loss_percent), "InpMaxDrawdownPercent": str(t.max_total_drawdown_percent),
        "InpMaxOpenPositions": str(t.max_open_positions), "InpMaxSpreadPoints": str(t.max_spread_points),
        "InpMinFreeMarginPercent": str(t.min_free_margin_percent),
        "InpTradeSymbols": ",".join(s.symbols),
        "InpStreamSymbols": ",".join(s.symbols), "InpStreamTimeframes": ",".join(s.history.timeframes),
        "InpCalendarCurrencies": ",".join(sorted({c for sym in s.symbols for c in (sym[:3], sym[3:6])})),
        "InpCalendarHistoryYears": str(s.history.years), "InpCalendarEveryMinutes": "10",
        "InpHistorySymbols": ",".join(s.history.symbols), "InpHistoryTimeframes": ",".join(s.history.timeframes),
        "InpHistoryYears": str(s.history.years),
        "InpHistoryExtraSymbols": ",".join(s.history.extra_symbols),
        "InpHistoryExtraTimeframes": ",".join(s.history.extra_timeframes), "InpHistoryEveryHours": str(s.history.export_every_hours),
    }
    preset = presets / "ForexAITrader.set"
    write_ini_utf16(preset, "\n".join(f"{k}={v}" for k, v in params.items()) + "\n")
    os.chmod(preset, 0o600)

    startup = MT5_DIR / "config/fat_startup.ini"
    common_login: list[str] = []
    login, server = os.environ.get("FAT_MT5_LOGIN", ""), os.environ.get("FAT_MT5_SERVER", "")
    if login and server:
        # Optional: log in to an EXISTING demo account. The password is only written for the
        # launch and removed again by scripts/start.sh once the terminal has read it.
        common_login = ["[Common]", f"Login={login}", f"Server={server}"]
        if with_credentials and os.environ.get("FAT_MT5_PASSWORD"):
            common_login.append(f"Password={os.environ['FAT_MT5_PASSWORD']}")
    write_ini_utf16(startup, "\n".join(common_login + [
        "[Experts]", "AllowLiveTrading=1", "AllowDllImport=0", "Enabled=1", "WebRequest=1", f"WebRequestUrl={api_base(s)}",
        "[StartUp]", r"Expert=ForexAITrader\ForexAITrader", "ExpertParameters=ForexAITrader.set",
        f"Symbol={s.smoke_test.symbol}", f"Period={s.strategy.timeframe}", ""]))
    os.chmod(startup, 0o600)
    return {"common_ini": str(common), "preset": str(preset), "startup": str(startup)}
