# MetaTrader 5 on macOS - working procedures and quirks

All paths: see `docs/ENVIRONMENT.md`. Shared shell variables: `scripts/mt5env.sh`.

## Verified working (2026-11-27)

| Task | Command | Result |
|---|---|---|
| Compile EA (CLI) | `make compile` (`scripts/compile_ea.sh`) | 0 errors, 0 warnings |
| Start terminal + EA | `make start` | EA loads on EURUSD M15 with preset, Algo Trading enabled |
| Stop terminal | `make stop` (`wine taskkill /im terminal64.exe`, graceful) | exit code 0 |
| Strategy Tester (CLI) | `scripts/run_tester.sh` | **blocked**: "tester not started because the account is not specified" |

## Quirks discovered

1. **CLI wine hangs while the GUI-launched app runs.** A `wine` client started from a shell cannot connect to the
   wineserver spawned by the `.app` launcher (stuck in `server_init_process`). Solution: run the terminal from the CLI
   (`make start`). `scripts/start.sh` kills a leftover launcher wineserver only when no terminal is running.
2. **MetaEditor `/compile:` ignores absolute paths with spaces.** Use paths relative to the terminal directory
   (`/compile:MQL5\Experts\ForexAITrader\ForexAITrader.mq5`) with the working directory set to the terminal dir.
3. **WebRequest allow-list cannot be configured from files.** Build 6275 stores Expert settings encrypted in
   `config/settings.ini`; `[Experts] WebRequest/WebRequestUrl` in `common.ini` or in a `/config:` startup file are
   ignored (probe script `metatrader/Scripts/FAT_WebRequestProbe.mq5` returned error 4014 for all URLs, incl. mql5.com).
   **Decision:** the EA uses a file bridge in Common Files by default (`InpTransport=BRIDGE_FILE`). HTTP stays available
   (`InpTransport=BRIDGE_HTTP`) if `http://127.0.0.1:8765` is added manually in Tools > Options > Expert Advisors.
4. `[Experts] AllowLiveTrading=1 / Enabled=1` in the startup config **is** honoured (EA heartbeat reports
   `terminal_trade_allowed=true`, `mql_trade_allowed=true`).
5. The terminal also starts a local MCP server on 127.0.0.1:22346 (bearer token required). Not used by this project.

## One-time manual step: demo account (requires the owner)

Opening a demo account requires personal data and accepting the broker's terms, so it is not automated.

1. `make start` (if not running). The MetaTrader 5 window opens.
2. In MetaTrader: **File > Open an Account** > choose **MetaQuotes-Demo** (or any broker's *demo* server) >
   "Open a demo account" > fill in the form, deposit 10000, currency EUR (if offered), leverage 1:30 or lower >
   accept terms > Finish. Tick "Save password".
3. Done. The EA reports the account within seconds; `make doctor` should show `demo account connected`.
   The one-time smoke test is armed automatically for the first DEMO account and runs by itself when the market is
   open (Sunday ~22:00 UTC to Friday ~22:00 UTC) and all checks pass. Watch with `make status`.

Alternative for an existing demo account: put `FAT_MT5_LOGIN`, `FAT_MT5_SERVER`, `FAT_MT5_PASSWORD` into `.env`
and run `make stop && make start` (the password is written to the startup config only for the launch and removed
45 s later).

## Smoke test: one-time guarantees

- Python auto-arms it once for the first DEMO account (`config/demo.yaml`), or manually via `make smoke-test`.
- The EA latches `FAT_<login>_SMOKE_DONE` (terminal global variable) **before** sending the smoke order, and rejects
  every later SMOKE_TEST signal for that login. To run it again deliberately: delete that global variable in
  MetaTrader (Tools > Global Variables, F3) and the mirror file `Common/Files/ForexAITrader/latch_<login>_SMOKE_DONE`, then `.venv/bin/python -m forex_trader.cli smoke-test --force`.
- If the EA is stopped during the hold, its watchdog closes the stale smoke position on the next start; unsent
  execution reports are replayed. If no CLOSE report ever arrives, Python marks the state `COMPLETED_UNVERIFIED`.
- Netting accounts: orders are refused when any position exists on the symbol (never touch foreign positions).

## Kill switch

- `make kill` creates `Common/Files/ForexAITrader/KILL` -> EA blocks all new orders. `make unkill` removes it.
- EA input `InpKillSwitch=true` or terminal global variable `FAT_KILL=1` have the same effect.
- A failed close of an own position latches `FAT_KILL=1`.
- Total-drawdown breach latches `FAT_<login>_DDKILL=1` (terminal global variable); restarts do not reset it.
  Mirrored in `latch_<login>_DDKILL`. Reset only deliberately (F3 + delete the file).
