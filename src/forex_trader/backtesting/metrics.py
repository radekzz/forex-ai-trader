"""Performance metrics on a series of trade results in R (multiples of initial risk)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def max_drawdown_percent(r: np.ndarray, risk_percent: float) -> float:
    """Compounded equity with `risk_percent` of equity risked per trade."""
    if len(r) == 0:
        return 0.0
    eq = np.cumprod(1 + r * risk_percent / 100.0)
    eq = np.concatenate([[1.0], eq])
    peak = np.maximum.accumulate(eq)
    return float(((peak - eq) / peak).max() * 100)


def block_bootstrap_mean(r: np.ndarray, block: int = 10, n_boot: int = 5000, seed: int = 7) -> tuple[float, float, float]:
    """95 % CI of the mean R and one-sided p-value of mean <= 0, preserving serial dependence in blocks."""
    if len(r) < 2 * block:
        return float("nan"), float("nan"), 1.0
    rng = np.random.default_rng(seed)
    n = len(r)
    starts = rng.integers(0, n - block + 1, size=(n_boot, int(np.ceil(n / block))))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]).reshape(n_boot, -1)[:, :n]
    means = r[idx].mean(axis=1)
    # p-value resolution is 1/n_boot; add one pseudo-count so it is never reported as exactly 0
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)), float(((means <= 0).sum() + 1) / (n_boot + 1))


def summarize(trades: pd.DataFrame, risk_percent: float = 0.25, years: float | None = None) -> dict:
    r = trades["r"].to_numpy(float) if len(trades) else np.array([])
    wins, losses = r[r > 0], r[r <= 0]
    lo, hi, p = block_bootstrap_mean(r)
    per_year = len(r) / years if years else None
    sharpe = float(r.mean() / r.std(ddof=1) * np.sqrt(per_year)) if per_year and len(r) > 2 and r.std(ddof=1) > 0 else None
    return {
        "trades": int(len(r)),
        "win_rate": round(float(len(wins) / len(r)), 3) if len(r) else None,
        "expectancy_r": round(float(r.mean()), 4) if len(r) else None,
        "net_r": round(float(r.sum()), 2),
        "profit_factor": round(float(wins.sum() / -losses.sum()), 3) if losses.sum() < 0 else None,
        "avg_win_r": round(float(wins.mean()), 3) if len(wins) else None,
        "avg_loss_r": round(float(losses.mean()), 3) if len(losses) else None,
        "max_dd_percent": round(max_drawdown_percent(r, risk_percent), 2),
        "return_percent": round(float((np.prod(1 + r * risk_percent / 100) - 1) * 100), 2) if len(r) else 0.0,
        "sharpe_annual": round(sharpe, 2) if sharpe is not None else None,
        "ci95_expectancy": [round(lo, 4), round(hi, 4)],
        "p_value_mean_le_0": round(p, 4),
    }


def curve(trades: pd.DataFrame, max_points: int = 150) -> list[list]:
    """Cumulative R by trade exit time, downsampled for charts: [[iso time, cum R], ...]."""
    if trades is None or not len(trades):
        return []
    t = trades.sort_values("exit_time" if "exit_time" in trades else "entry_time")
    cum = t["r"].astype(float).cumsum().to_numpy()
    times = pd.to_datetime(t["exit_time" if "exit_time" in t else "entry_time"], utc=True)
    idx = np.unique(np.linspace(0, len(cum) - 1, min(max_points, len(cum))).astype(int))
    return [[times.iloc[i].strftime("%Y-%m-%d"), round(float(cum[i]), 2)] for i in idx]
