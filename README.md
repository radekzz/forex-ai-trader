# Forex AI Trader

Local, demo-only, risk-first Forex research and trading system for macOS (Apple Silicon) with MetaTrader 5.

> Status: Phase 0 (integration MVP). The included MA-crossover strategy is a **technical baseline only** and is
> **not** a validated or profitable strategy. Strategy-driven trading is disabled. Real-money trading is out of scope.

## Commands

Typical day: `make start` -> `make doctor` -> `make status` ... `make stop`.

### Daily operation

| Command | What it does |
|---|---|
| `make start` | Starts the bridge API (FastAPI on 127.0.0.1:8765, background) and the MetaTrader 5 terminal with the `ForexAITrader` EA attached to EURUSD M15. The terminal logs in to the demo account from `.env` automatically; the password is removed from the startup config ~45 s later. Safe to rerun (skips what is already running). Do not pipe its output (`make start \| tail` never returns). |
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
