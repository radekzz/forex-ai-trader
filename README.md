# Forex AI Trader

Local, demo-only, risk-first Forex research and trading system for macOS (Apple Silicon) with MetaTrader 5.

> Status: Phase 0 (integration MVP). The included MA-crossover strategy is a **technical baseline only** and is
> **not** a validated or profitable strategy. Strategy-driven trading is disabled. Real-money trading is out of scope.

## Disclaimer

This project is for research and education only. It is **not financial or investment advice**. No strategy in this
repository has passed its own validation gate, and nothing here is claimed to be profitable. Backtest, paper and demo
results do not predict real results. Forex trading carries a high risk of losing money. The software is built for demo
accounts only; you use it at your own risk and the authors accept no liability for any losses.

Not affiliated with or endorsed by MetaQuotes. No market data is included in this repository.

## Commands

Typical day: `make start` (waits until the EA reports in and prints a health summary) -> `make monitor` ... `make stop`.

Current mode is **PAPER**: the research runner picks up to 3 candidates per symbol (EURUSD, GBPUSD, USDJPY) from
walk-forward results; each trades *virtually* on live MT5 prices with its own positions (no broker orders). Entries are
blocked around high-impact news (MT5 economic calendar); positions are closed before such news only for candidates
where research showed it helps. Real demo orders need a VALIDATED candidate **and** `trading.enabled: true`
(owner decision) - no candidate has passed the validation gate so far.

### Daily operation

| Command | What it does |
|---|---|
| `make start` | Starts the bridge API (FastAPI on 127.0.0.1:8765, background) and the MetaTrader 5 terminal with the `ForexAITrader` EA attached to EURUSD M15. The terminal logs in to the demo account from `.env` automatically; the password is removed from the startup config ~45 s later. Safe to rerun (skips what is already running). Do not pipe its output (`make start \| tail` never returns). |
| `make dashboard` | Opens the live dashboard http://127.0.0.1:8765/dashboard (served by the running bridge, localhost only, refreshes every 2 s; Czech UI): what the bot watches and waits for per strategy (rule, next bar countdown, blocks, last decision), open trades with live R and SL-TP position, market regimes, paper results, strategies backtest vs paper, news countdown, learning, errors. Without a running bridge it writes a static snapshot `reports/dashboard.html`: bot status, paper trades (open with live R, closed, cumulative R), strategies being forward-tested (backtest OOS vs paper), backtest out-of-sample equity curves, learning progress, latest decisions. |
| `make monitor` | Live terminal dashboard (refresh 5 s): services, EA heartbeat, account, market, current market regime per symbol/timeframe (REGIME), paper candidates (backtest OOS vs paper), learning progress incl. ML model registry, upcoming high-impact news, last strategy decision, open paper trade with unrealized P&L, paper statistics (win rate, R, PF), last paper trades, history datasets, errors, overall HEALTH line. `--once` via `.venv/bin/python -m forex_trader.cli monitor --once`. |
| `make restart` | `make stop` + `make start` (e.g. after `make compile` or config changes). |
| `make research` | Runs the research runner now (it also runs automatically from the bridge process once history exists and then every 24 h): 6 strategy families x params x exit rules (48 candidates) plus ML models (logistic regression, LightGBM, XGBoost, ensemble; retrained per walk-forward window, calibrated, stored in the model registry) on every dataset, walk-forward selection, x2-cost stress test, news-filter comparison, validation gate, writes `data/research/selection.json` (paper candidates) and `reports/research.html`. ~45 s. |
| `make backtest` | Single backtest; defaults reproduce the MT5 Strategy Tester baseline (MA 10/30, SL 200 / TP 300 points, EURUSD M15 2025). Options via `ARGS="--strategy momentum --params '{\"n\":20,\"k\":2.5}' --symbol USDJPY --timeframe H4 --sl-points 0"`. |
| `make news` | Upcoming moderate/high-impact events (MT5 economic calendar) for the traded currencies. |
| `make history` | Imports the EA's broker-history export into `data/historical/*.parquet` immediately and prints rows, coverage and data-quality issues. Normally not needed: the EA exports EURUSD/GBPUSD/USDJPY M15/H1/H4 (5 years, limited by the terminal's max bars) ~30 s after start and every 24 h, and the API imports new exports within 60 s. `cli history --export-now` asks the running EA to export again. |
| `make stop` | Graceful shutdown: closes the terminal, then stops the API. Open positions keep their broker-side SL/TP. The terminal can exit with a delay - check `pgrep -f terminal64` before the next `make start`. |
| `make doctor` | End-to-end health check (14 checks): Python, config safety invariants, token, MT5 install, compiled EA, preset, disk, API, EA heartbeat, login, Algo Trading flags, DEMO account, kill switch. Exit code 1 if anything fails. |
| `make status` | Prints the live engine state as JSON: last heartbeat, account (balance, equity, DEMO/REAL), open positions, symbol prices/spread/market open, trading enabled flag, smoke-test state. |
| `make report` | Generates the HTML report `reports/report.html` (account, positions, signals, decisions, errors). |

### Demo smoke test (one-time order lifecycle check)

| Command | What it does |
|---|---|
| `make smoke-test` | Arms the one-time demo smoke test (BUY smallest allowed volume EURUSD with SL/TP, hold 5 s, close, verify, persist). Refuses unless the last known account is DEMO. It runs automatically once the market is open; it is also auto-armed on the first DEMO account. The EA itself refuses a second smoke test on the same account. |
| `.venv/bin/python -m forex_trader.cli smoke-test --reset` | Resets the Python-side smoke-test state to IDLE (does not clear the EA latch). Refuses while a smoke position is OPENED unless combined with `--force`. |
| `.venv/bin/python -m forex_trader.cli smoke-test --force` | Re-arms even after a completed/failed test (the EA latch still blocks a repeat on the same account). |

### Safety

| Command | What it does |
|---|---|
| `make kill` | Emergency stop: creates the KILL file; the EA immediately refuses all new orders (existing positions keep their SL/TP). |
| `make unkill` | Removes the KILL file. Does not clear a latched drawdown kill (that is permanent by design). |

### Setup, build and research

| Command | What it does |
|---|---|
| `make setup` | One-time setup: creates `.venv`, installs dependencies, generates the bridge token in `.env`, compiles and installs the EA, writes the terminal config. Safe to rerun. |
| `make compile` | Recompiles `metatrader/Experts/ForexAITrader.mq5` with MetaEditor and installs it into the terminal. A running terminal reloads the EA automatically. |
| `make test` | Runs the pytest suite (unit + integration). |
| `scripts/run_tester.sh` | Runs the EA's MA baseline in the MT5 Strategy Tester (EURUSD M15, 2025). Stops the running terminal first; restart it with `make start` afterwards. Report: `reports/tester_ma_baseline.htm`. Tester runs are sandboxed and never touch live files. |
| `.venv/bin/python -m forex_trader.cli configure-mt5` | Rewrites the terminal config, EA preset and startup ini from `config/*.yaml` and `.env` (done by `setup`/`start`). |

### Logs and data

- `logs/api.log` - Python API / engine log; `logs/mt5.log` - terminal stdout.
- EA log: `~/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/users/$USER/AppData/Roaming/MetaQuotes/Terminal/Common/Files/ForexAITrader/ea_log.jsonl`.
- `data/live/trader.db` - SQLite (accounts, signals, orders, positions, errors); `data/live/bars/` - Parquet bars.
- `.env` - bridge token and demo-account credentials (gitignored, mode 600).

First-time MetaTrader steps (demo account) are in `docs/MT5_SETUP.md`.

## Architecture (current)

```
MetaTrader 5 (Wine, macOS)                         Python (.venv)
ForexAITrader.mq5  -- file bridge (Common Files) -->  FileBridge thread --+
  - demo-account gate                                                     |--> Engine --> SQLite (data/live/trader.db)
  - independent risk manager       <-- signals_<SYM>.json --              |      |  - MA baseline (decisions only)
  - order lifecycle, SL/TP verify                                         |      |  - risk checks (python side)
  - kill switch, duplicate guard   -- optional HTTP (WebRequest) --> FastAPI 127.0.0.1:8765
                                                                                 +--> Parquet bars (data/live/bars)
```

- `metatrader/Experts/ForexAITrader.mq5` - EA; hard risk caps compiled in, inputs can only tighten them.
- `src/forex_trader/` - `api/` (FastAPI), `execution/` (engine, file bridge), `risk/`, `strategies/`,
  `persistence/` (SQLite), `reporting/` (HTML), `cli.py`, `mt5.py` (terminal config helpers).
- `config/` - `default.yaml`, `risk.yaml`, `demo.yaml`. Safety invariants are enforced at load time.

## License

[MIT](LICENSE)
