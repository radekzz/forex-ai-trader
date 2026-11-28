import pytest

from forex_trader.config import Settings, TradingCfg
from forex_trader.risk.manager import RiskManager, position_size
from tests.conftest import NOW, make_account, make_market


def test_position_size_respects_risk_budget():
    # 10k EUR * 0.25% = 25 EUR; SL 200 points, tick value 0.86 EUR -> 172 EUR/lot -> 0.14 lots
    vol, why = position_size(10_000, 0.25, 200, 0.00001, 0.00001, 0.86, 0.01, 100, 0.01)
    assert why == "ok" and vol == pytest.approx(0.14)
    assert vol * 200 * 0.86 <= 25.0


def test_position_size_rejects_when_min_volume_exceeds_budget():
    vol, why = position_size(100, 0.25, 200, 0.00001, 0.00001, 0.86, 0.01, 100, 0.01)
    assert vol == 0 and "minimum volume" in why


def test_position_size_caps_at_max_volume():
    vol, _ = position_size(1e9, 1.0, 10, 0.00001, 0.00001, 0.86, 0.01, 50, 0.01)
    assert vol == 50


def test_position_size_invalid_inputs():
    assert position_size(10_000, 0.25, 0, 0.00001, 0.00001, 0.86, 0.01, 100, 0.01)[0] == 0


def rm(**kw):
    return RiskManager(TradingCfg(**kw), stale_seconds=30)


def test_smoke_entry_approved_on_demo():
    r = rm().check_entry("BUY", 200, 200, make_account(), make_market(), NOW, 0, kind="SMOKE_TEST")
    assert r.approved, r.reasons
    assert r.volume > 0


@pytest.mark.parametrize("mode", ["REAL", "CONTEST"])
def test_non_demo_account_rejected(mode):
    r = rm().check_entry("BUY", 200, 200, make_account(trade_mode=mode), make_market(), NOW, 0, kind="SMOKE_TEST")
    assert not r.approved and any("not DEMO" in x for x in r.reasons)


def test_strategy_rejected_while_trading_disabled():
    r = rm(enabled=False).check_entry("BUY", 200, 200, make_account(), make_market(), NOW, 0, kind="STRATEGY")
    assert "strategy trading disabled in config" in r.reasons


def test_missing_sl_tp_rejected():
    r = rm().check_entry("BUY", 0, 0, make_account(), make_market(), NOW, 0, kind="SMOKE_TEST")
    assert "stop loss required" in r.reasons and "take profit required" in r.reasons


def test_spread_stale_closed_limits():
    from datetime import timedelta
    r = rm().check_entry("BUY", 200, 200, make_account(), make_market(now=NOW - timedelta(minutes=5), spread=99,
                                                                      market_open=False), NOW, 0, kind="SMOKE_TEST")
    joined = " | ".join(r.reasons)
    assert "stale market data" in joined and "spread" in joined and "market closed" in joined


def test_daily_loss_drawdown_kill_and_max_positions():
    a = make_account(daily_loss_percent=1.5, drawdown_percent=6, kill_switch=True)
    r = rm().check_entry("SELL", 200, 200, a, make_market(), NOW, 1, kind="SMOKE_TEST")
    for reason in ("daily loss limit reached", "total drawdown limit reached", "EA kill switch active",
                   "max open positions reached"):
        assert reason in r.reasons


def test_no_account_or_market():
    r = rm().check_entry("BUY", 200, 200, None, None, NOW, 0, kind="SMOKE_TEST")
    assert "no account state" in r.reasons and "no market data" in r.reasons


@pytest.mark.parametrize("patch", [
    {"demo_only": False}, {"allow_live_accounts": True}, {"allow_martingale": True},
    {"allow_grid_trading": True}, {"allow_averaging_down": True}, {"require_stop_loss": False},
    {"risk_per_trade_percent": 5.0},
])
def test_config_invariants_cannot_be_relaxed(patch):
    s = Settings()
    for k, v in patch.items():
        setattr(s.trading, k, v)
    with pytest.raises(ValueError):
        s.enforce_invariants()


def test_api_must_bind_localhost():
    s = Settings()
    s.api.host = "0.0.0.0"
    with pytest.raises(ValueError):
        s.enforce_invariants()


def test_repo_config_loads_and_is_safe():
    from forex_trader.config import load_settings
    s = load_settings()
    assert s.trading.demo_only and not s.trading.enabled and s.trading.risk_per_trade_percent == 0.25
