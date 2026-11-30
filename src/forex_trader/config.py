"""Configuration loading. YAML files under config/ are merged into typed settings."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PROJECT_ROOT / "config"
CONFIG_FILES = ("default.yaml", "risk.yaml", "demo.yaml")


class AppCfg(BaseModel):
    mt5_watchdog: bool = True        # bridge relaunches a crashed MT5 terminal (no heartbeat 3 min, no process)
    db_path: str = "data/live/trader.db"
    log_dir: str = "logs"
    bars_parquet_dir: str = "data/live/bars"


class ApiCfg(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    signal_ttl_seconds: int = 60
    stale_market_data_seconds: int = 30
    token_env: str = "FAT_API_TOKEN"


class StrategyCfg(BaseModel):
    name: str = "ma_crossover"
    timeframe: str = "M15"
    fast_period: int = 10
    slow_period: int = 30
    sl_points: int = 200
    tp_points: int = 300


class TradingCfg(BaseModel):
    demo_only: bool = True
    enabled: bool = False
    max_open_positions: int = 1
    risk_per_trade_percent: float = 0.25
    max_daily_loss_percent: float = 1.0
    max_total_drawdown_percent: float = 5.0
    require_stop_loss: bool = True
    require_take_profit: bool = True
    allow_martingale: bool = False
    allow_grid_trading: bool = False
    allow_averaging_down: bool = False
    allow_live_accounts: bool = False
    max_spread_points: int = 30
    min_free_margin_percent: float = 50.0
    max_portfolio_risk_percent: float = 1.0       # sum of open risk across symbols (Python-side, stricter only)
    max_currency_exposure_percent: float = 0.5    # same-direction risk in one currency across symbols


class SmokeTestCfg(BaseModel):
    symbol: str = "EURUSD"
    direction: str = "BUY"
    sl_points: int = 200
    tp_points: int = 200
    hold_seconds: int = 5
    auto_arm_on_first_demo_account: bool = True   # arm exactly once, the first time a DEMO account appears


class PaperCfg(BaseModel):
    enabled: bool = True          # virtual trades on live prices while real strategy trading is disabled
    max_hold_bars: int = 96       # close at market after this many strategy bars (96 x M15 = 24 h)
    selection_file: str = "data/research/selection.json"   # written by the research runner
    degradation_min_trades: int = 20   # closed paper trades before a candidate can be judged degraded
    degradation_t: float = -2.0        # suspend when (paper mean R - OOS expectancy) / SE < this


class HistoryCfg(BaseModel):
    symbols: list[str] = Field(default_factory=lambda: ["EURUSD", "GBPUSD", "USDJPY"])
    timeframes: list[str] = Field(default_factory=lambda: ["M15", "H1", "H4"])
    years: int = 5
    extra_symbols: list[str] = Field(default_factory=list)          # research-only (pooled tests), not streamed/traded
    extra_timeframes: list[str] = Field(default_factory=lambda: ["H4", "D1"])
    export_every_hours: int = 24
    output_dir: str = "data/historical"
    # Broker server-time convention used to convert bar times to UTC. "ny_plus_7" = server clock is
    # New York time + 7 h (UTC+2 in winter, UTC+3 in US summer time), as used by MetaQuotes-Demo.
    # The importer cross-checks this rule against the offset the EA measures at export time.
    server_time_rule: str = "ny_plus_7"


class NewsCfg(BaseModel):
    enabled: bool = True
    min_importance: int = 3
    block_before_minutes: int = 30
    block_after_minutes: int = 30
    close_before_minutes: int = 15
    close_positions_before_high_impact: bool = True
    stale_after_minutes: int = 60
    block_when_stale: bool = True


class RegimeCfg(BaseModel):
    enabled: bool = True
    adx_trend: float = 25.0
    vol_window: int = 200
    low_pct: float = 0.2
    high_pct: float = 0.8
    abnormal_range_atr: float = 4.0
    block_abnormal_volatility: bool = True   # no new entries right after an abnormal bar (risk rule, not a signal)
    filter_min_trades: int = 10              # research: a regime is excluded only with >= this many losing-on-average trades


class NewsFeedsCfg(BaseModel):
    enabled: bool = True
    poll_minutes: int = 10
    block_minutes: int = 30          # no new entries in a currency for this long after a HIGH-impact headline
    feeds: list[dict] = Field(default_factory=lambda: [
        {"name": "Fed", "currency": "USD", "url": "https://www.federalreserve.gov/feeds/press_all.xml"},
        {"name": "ECB", "currency": "EUR", "url": "https://www.ecb.europa.eu/rss/press.html"},
        {"name": "BoE", "currency": "GBP", "url": "https://www.bankofengland.co.uk/rss/news"},
        {"name": "BoJ", "currency": "JPY", "url": "https://www.boj.or.jp/en/rss/whatsnew.xml"}])


class Settings(BaseModel):
    app: AppCfg = Field(default_factory=AppCfg)
    api: ApiCfg = Field(default_factory=ApiCfg)
    symbols: list[str] = Field(default_factory=lambda: ["EURUSD", "GBPUSD", "USDJPY"])
    strategy: StrategyCfg = Field(default_factory=StrategyCfg)
    trading: TradingCfg = Field(default_factory=TradingCfg)
    smoke_test: SmokeTestCfg = Field(default_factory=SmokeTestCfg)
    paper: PaperCfg = Field(default_factory=PaperCfg)
    history: HistoryCfg = Field(default_factory=HistoryCfg)
    news: NewsCfg = Field(default_factory=NewsCfg)
    regimes: RegimeCfg = Field(default_factory=RegimeCfg)
    news_feeds: NewsFeedsCfg = Field(default_factory=NewsFeedsCfg)

    def path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else PROJECT_ROOT / p

    def version_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()[:16]

    def enforce_invariants(self) -> None:
        """Hard safety invariants that configuration must never be able to relax."""
        t = self.trading
        if not t.demo_only or t.allow_live_accounts:
            raise ValueError("Live trading is outside MVP scope: demo_only must be true, allow_live_accounts false")
        if t.allow_martingale or t.allow_grid_trading or t.allow_averaging_down:
            raise ValueError("Martingale, grid trading and averaging down are prohibited")
        if not (t.require_stop_loss and t.require_take_profit):
            raise ValueError("Stop Loss and Take Profit are mandatory")
        if not (0 < t.risk_per_trade_percent <= 1.0):
            raise ValueError("risk_per_trade_percent must be within (0, 1.0]")
        if self.api.host not in ("127.0.0.1", "localhost"):
            raise ValueError("API must bind to localhost only")


def _deep_merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_env(path: Path | None = None) -> None:
    path = path or PROJECT_ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def load_settings(config_dir: Path | None = None) -> Settings:
    config_dir = config_dir or CONFIG_DIR
    merged: dict = {}
    for name in CONFIG_FILES:
        f = config_dir / name
        if f.exists():
            merged = _deep_merge(merged, yaml.safe_load(f.read_text()) or {})
    s = Settings.model_validate(merged)
    s.enforce_invariants()
    return s
