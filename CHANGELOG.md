# Changelog

## 2026-12-01 (news research round 7: GDELT world-news tone)

- `news/gdelt.py`: GDELT 1.0 daily event files (public, free) streamed and aggregated per currency zone (ActionGeo
  country): events, mention-weighted tone, Goldstein scale, verbal/material conflict share -> data/news/gdelt_daily.parquet
  (2015-01-01..2026-11-30, 4332 days). Only numeric columns are parsed; no text or URLs stored.
- `ml/news_features.py` (NEWS_VERSION g1): base-minus-quote 60-day z-scores of tone, Goldstein, conflict, volume;
  day d used only from d+2 00:00 UTC (published the morning of d+1); NaN on gaps > 5 days.
- `scripts/gdelt_study.py`: paired walk-forward (same windows, labels, costs, purge as ml_research), 9 pairs x D1/H4,
  development period only -> reports/gdelt_study.json.
- Result: no tradable edge. logreg: price -0.031 -> price+news -0.020 R (D1), -0.010 -> -0.005 R (H4); lgbm H4
  -0.022 -> -0.022 R. Every variant is negative on average. lgbm D1 is degenerate (no tree split: ~325 rows per tree
  vs min_child_samples=200, constant prediction) - flagged by the study and excluded, so D1 evidence is logreg only. The news tone z-score has a weak contrarian sign
  (mean IC -0.014, |t|>2 in 4/18 datasets; t over ~10 yearly values, no multiple-testing correction) - descriptive, not enough.
- Dashboard: each market regime shows its lookback (M15 ~12 h, H1 ~2 days, H4 ~8 days, D1 ~2.5 months).
- 140 automated tests.

## 2026-12-01 (trade-management study: break-even / trailing stop)

- Backtester: optional `be_at_r` (stop to entry after +x R) and `trail_atr`/`trail_after_r` (ATR trailing stop after
  +x R). Stops move only at bar closes, apply from the next bar and only ever tighten; label `STOP_MOVED`.
- `scripts/management_study.py`: paired comparison of 5 management variants vs the plain exits on the same signals
  and costs, 1879 configurations on 24 datasets, development period only (holdout untouched) ->
  reports/management_study.json.
- Result: no improvement. Mean change -0.0005 to -0.0026 R per trade, 34-37 % of configurations improved, positive
  configurations 650 -> 625-648; H4 marginally positive (+0.0006 R, noise level). Not added to the research grid,
  so paper/live trading are unchanged.
- 137 automated tests.

## 2026-12-01 (MT5 watchdog)

- The bridge relaunches a crashed MT5 terminal (no EA heartbeat for 3 min and no terminal process): not in the first
  10 min after start, never during `make stop` (run/stopping marker), at most every 10 min and 3 times without a fresh
  heartbeat; launches serialised by a lock (`scripts/start_mt5.sh`, shared with start.sh). To keep MT5 down on purpose
  use `make stop` or `app.mt5_watchdog: false` - closing the MT5 window alone is treated as a crash.

## 2026-12-01 (ML with macro features)

- `ml/macro.py`: BIS policy-rate differential (7-day publication lag) and its 60-day change, hours to next / since
  last high-impact release (exact-time calendar events, NaN without calendar coverage), releases in 24 h.
  New model kinds `lgbm_macro`, `logreg_macro`; live inference refuses stale rates (>21 days) and checks MACRO_VERSION.
- Result (walk-forward, 24 datasets): macro features do not help - lgbm_macro mean -0.066 R (plain -0.046),
  logreg_macro -0.030 (plain -0.030). Best single macro result EURJPY_D1 +0.096 R (p=0.026) is within chance
  across 24 tests.
- 134 automated tests.

## 2026-11-30 (carry research on official BIS policy rates)

- `make paper-close-all`: close every open paper trade at the live price (owner request before shutdown).
- Optional research families (carry, macro surprise, x-sectional) can no longer abort a research run; BIS rate refresh
  runs as a nice'd subprocess, retried daily.
- Central-bank policy rates from the BIS (WS_CBPOL bulk, daily, 8 currencies) -> data/rates/policy_rates.parquet,
  refreshed weekly by the bridge (`market_data/rates.py`); used with a 1-day publication lag.
- FX carry research (`research/carry.py`, D1, 9 pairs, walk-forward, interest accrual minus 1 % p.a. swap markup):
  277 OOS trades -0.107 R (spot -0.150 R, carry +0.045 R), 0.5 % markup -0.094 R -> no edge in 2010-2025.
- 130 automated tests.

## 2026-11-30 (live dashboard, central bank news, macro research)

- Live owner dashboard http://127.0.0.1:8765/dashboard (served by the bridge, localhost + Host check, CSP; Czech UI,
  refresh 2 s): health, account, markets with regimes and 3 h price line, "Co bot sleduje" (per strategy: rule in plain
  words, next-bar countdown, entry blocks, last decision), open paper trades with live R, SL-TP position, reason and
  exit management, paper curve, closed trades, strategies backtest vs paper with curves, decisions, calendar,
  central bank headlines, learning, broker positions, errors. `make dashboard` opens it.
- Official central bank press feeds (Fed, ECB, BoE, BoJ RSS) polled every 10 min, keyword-classified (untrusted text);
  a HIGH-impact headline blocks new entries in that currency for 30 min.
- Research: macro-surprise drift (MT5 calendar actual vs forecast, walk-forward, research only):
  H4 9 pairs 3366 OOS trades 0.000 R (p=0.50) after a review fix of a weekend leak (+0.015 before), H1 negative -> no edge.
- DB indexes for market_snapshots / decisions (dashboard polling).
- 125 automated tests.

## 2026-11-30 (results dashboard, faster paper feedback)

- `make dashboard`: one results page (`reports/dashboard.html`), rebuilt every bridge cycle: status tiles, paper
  trading (open trades with live R, closed trades, cumulative R), candidates (backtest OOS vs paper), backtest
  out-of-sample equity curves per candidate, learning progress, latest decisions. Backtest and paper are kept apart.
- Paper selection also covers the best positive M15 and H1 candidate per symbol (`paper_cover_timeframes`), so paper
  trades accumulate within hours (owner decision 2026-11-30: stay in paper mode, no unvalidated demo orders).
- Research results carry an `oos_curve` (cumulative R) for charts.

## 2026-11-30 (profitability research, round 2)

- Cross-sectional momentum over 9 pairs (`research/xsection.py`, research only): rank by volatility-adjusted n-bar
  return, long top k / short bottom k, walk-forward choice of (n, hold, k). Result: D1 1162 OOS trades +0.008 R
  (p=0.36), H4 -0.023 R -> no edge. Swap not modelled.
- 118 automated tests.

## 2026-11-30 (profitability research, round 1)

- Diagnosis (dev period, all candidates): the loss is mostly a missing gross edge, not costs (only 28 % of candidates
  are positive before costs; costs cost 0.02-0.045 R/trade); M15 hopeless; stops < 10 spreads very costly.
- Data: 20 y of H4/D1 and 16 y of H1 for the 3 traded pairs, plus research-only H4/D1 for USDCHF, AUDUSD, USDCAD,
  NZDUSD, EURGBP, EURJPY (`history.extra_symbols`, never streamed or traded).
- Strategies: time-series momentum, MA 50/200 trend, trend-riding exit (3/9 ATR, opposite exit, 4x time stop).
- Pooled cross-pair walk-forward (one parameter set per family on all pairs of a timeframe).
- Result: 0 of 2232 trials pass. Best: pooled D1 volatility breakout, 9 pairs, 15 y OOS: 480 trades, +0.159 R,
  PF 1.42, DD 3.6 %, p=0.002 (fails only the multiple-testing correction). One-time final holdout check
  (`scripts/holdout_check.py`): 19 trades, -0.28 R -> not confirmed (low power; holdout now spent for it).
- 113 automated tests.

## 2026-11-30 (strategy execution path, portfolio risk, champion-challenger)

- EA 1.10: strategy orders on every symbol in `InpTradeSymbols` (smoke test stays chart-symbol only), new `CLOSE`
  signal (closes an own position by comment; allowed even with strategy entries disabled), protection check of own
  positions on all symbols, broker-side closes (SL/TP/stop-out) reported with the realized result.
- Engine: broker strategy positions carry candidate/timeframe/max hold and get the backtested exits: time stop,
  opposite signal, pre-news exit (via CLOSE signals); broker/DB reconciliation; one broker position per candidate.
  Broker orders still require VALIDATED + `trading.enabled` + EA `InpAllowStrategyTrading` + all risk checks.
- Portfolio risk (`risk/portfolio.py`): max total open risk and max same-direction exposure per currency.
- Degradation check: a candidate whose paper results are significantly below its backtest OOS (t < -2, >= 20 trades)
  is suspended; champion-challenger selection keeps proven candidates unless a challenger is clearly better.
- Live probe (no order): CLOSE for GBPUSD delivered through the second symbol's signal file and correctly rejected.
- 108 automated tests.

## 2026-11-30 (Phase 5 - market regimes)

- Deterministic causal regime detection (`src/forex_trader/regimes/`): trend by ADX(14) + EMA50 slope
  (UPTREND/DOWNTREND/SIDEWAYS), volatility by the ATR(14) percentile over 200 bars (LOW/NORMAL/HIGH) and
  ABNORMAL_VOL for a bar range > 4x ATR. Parameters in `config/default.yaml` `regimes` (shared by research and live).
- Research: performance by regime for every result; a regime filter learned on in-sample trades per walk-forward window
  is compared with the unfiltered OOS result. Live candidates use the filter only where it improved OOS.
  First result: filter better in 17 of 36 rule results, not better in 19 - no systematic benefit.
- Live: ABNORMAL_VOL blocks new entries (risk rule), per-candidate regime filter, regime in every decision,
  `make monitor` REGIME lines.
- 99 automated tests.

## 2026-11-30 (Phase 2 - ML)

- ML research candidates (`src/forex_trader/ml/`): 22 causal features (identical code for research and live),
  triple-barrier labels reproducing the backtester's execution rules, Logistic Regression, LightGBM, XGBoost and an
  averaged ensemble; Platt calibration on the chronologically last 20 % of each training window; expected-value
  decision with NO_TRADE below `min_edge_r`.
- Walk-forward ML research (`research/ml_research.py`): a fresh model per window, purged training rows, same costs,
  stress test, news filter and gate as the rule baselines; gate adds an OOS calibration criterion (ECE <= 0.05).
- Model registry (`models` table in `data/research/research.db`): id, version, dataset version, feature version,
  hyperparameters, seed, OOS validation + stress metrics, status history, sha256 (checked before every load).
  Artifacts in `models/` (gitignored); rejected artifacts are deleted, superseded ones RETIRED (kept for rollback).
- Selected ML models paper-trade like the rule candidates; live-vs-research prediction parity on 300 streamed bars
  1199/1200 signals. Last evaluated bar per symbol/timeframe is persisted (no repeated decision after a restart).
- 93 automated tests.

## 2026-11-30 (later)

- Backtester (bar-based, next-bar-open entries, spread floor + slippage, SL-first, gap fills, time stop, news flags);
  parity with the MT5 Strategy Tester MA baseline (143 vs 143 trades, PF 0.72 vs 0.77).
- Strategy library: MA crossover, trend pullback, momentum, mean reversion, Donchian breakout, volatility breakout;
  ATR-based exits, optional opposite-signal exit.
- Research runner: walk-forward (24 m train / 6 m test), final 12 m holdout untouched, x2-cost stress test,
  news-filter comparison, block-bootstrap CI, validation gate, trial registry (`data/research/research.db`),
  HTML report; runs automatically every 24 h from the bridge process.
- EA: streams EURUSD/GBPUSD/USDJPY x M15/H1/H4; exports the MT5 economic calendar (5 y history + rolling window).
- News rules: entry blackout around high-impact events, stale-calendar block, per-candidate pre-news exit.
- Paper trading of the top research candidates per symbol in parallel; `make monitor` shows strategies, learning, news.
- 81 automated tests.

## 2026-11-30

- Demo smoke test completed on MetaQuotes-Demo (position 11644193241, SL/TP verified, closed, persisted).
- Paper trading: strategy signals open virtual positions on live prices while real strategy trading is disabled
  (conservative SL/TP fills, SL-first on ambiguous bars, max hold 96 bars, P&L in points / R / estimated money).
- Automatic broker history export: EA writes CSV + metadata to Common Files (one dataset per timer tick, every 24 h,
  on demand via EXPORT_NOW); the API converts it to validated UTC Parquet in `data/historical/` (server-time rule
  cross-checked against the EA-measured offset, duplicates/OHLC/gap checks).
- `make monitor` live dashboard, `make history`, `make restart`; `make start` now waits for the EA and prints health.
- 67 automated tests.

## 2026-11-28

- Strategy Tester runs: demo login injected into the tester ini (password removed after the run); preset moved to
  `MQL5/Profiles/Tester/`. First baseline result: 143 trades, -500.58 EUR, PF 0.77.
- EA: tester mode never touches live Common Files (latches, KILL file, signal registry, execution reports).
- Demo account connected; credentials stored in `.env` for auto-login.
- EA: demo detection hardened - account must be synced and reads error-free, otherwise trade_mode UNKNOWN (ACCOUNT_TRADE_MODE_DEMO == 0 must never be a default).

## 0.1.0 - 2026-11-27 (Phase 0, session 1)
- Installed official MetaTrader 5 macOS app (build 6275) for the current user.
- Expert Advisor `ForexAITrader.mq5`: demo gate, independent risk manager, order lifecycle with SL/TP verification,
  duplicate prevention, kill switch, structured JSON logging, file + HTTP transports, tester baseline mode.
- Python engine: FastAPI bridge (localhost, token auth), file bridge, SQLite persistence, Parquet bars,
  MA-crossover baseline (decisions only), python-side risk checks, one-time smoke-test state machine, HTML report, CLI.
- 48 automated tests.
- Review fixes: EA-enforced one-time smoke latch, netting-account guard, re-arm grace period + late report adoption,
  OPENED recovery (EA watchdog, report replay, COMPLETED_UNVERIFIED), CTrade configured in OnInit, verified closes
  with kill latch, token-checked signals file, unique bridge file names, transactional report handling.
