# Changelog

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
