"""Portfolio-level risk: aggregate open risk and per-currency exposure (Python side, stricter than the EA only).

Every position is sized to `risk_per_trade_percent`, so its risk is counted as that percentage. A BUY of BASEQUOTE
is long the base currency and short the quote currency (SELL the opposite). Same-direction exposure to one currency
across symbols (e.g. SELL EURUSD + SELL GBPUSD = long USD twice) is limited by `max_currency_exposure_percent`.
"""
from __future__ import annotations


def legs(symbol: str, side: str) -> dict[str, int]:
    s = symbol.upper()[:6]
    sign = 1 if side == "BUY" else -1
    return {s[:3]: sign, s[3:6]: -sign}


def currency_exposure(positions: list[tuple[str, str]], risk_percent: float) -> dict[str, float]:
    out: dict[str, float] = {}
    for symbol, side in positions:
        for cur, sign in legs(symbol, side).items():
            out[cur] = round(out.get(cur, 0.0) + sign * risk_percent, 6)
    return out


def portfolio_reasons(symbol: str, side: str, positions: list[tuple[str, str]], risk_percent: float,
                      max_portfolio_risk_percent: float, max_currency_exposure_percent: float) -> list[str]:
    r = []
    if (len(positions) + 1) * risk_percent > max_portfolio_risk_percent + 1e-9:
        r.append(f"portfolio risk {(len(positions) + 1) * risk_percent:.2f}% > {max_portfolio_risk_percent}%")
    after = currency_exposure(positions + [(symbol, side)], risk_percent)
    for cur in legs(symbol, side):
        if abs(after[cur]) > max_currency_exposure_percent + 1e-9:
            r.append(f"{cur} exposure {after[cur]:+.2f}% > {max_currency_exposure_percent}%")
    return r
