# Testing

- Runner: `make test` (`pytest`, config in `pyproject.toml`, `pythonpath=src`).
- `tests/unit/` - risk sizing and limits, config safety invariants, MA strategy, engine smoke-test state machine,
  idempotency, signal expiry, restart persistence, Parquet persistence.
- `tests/integration/` - FastAPI endpoints via `TestClient` (auth, validation, full smoke flow) and the file bridge
  round-trip (token rejection, atomic signal file).
- Fixtures: `tests/conftest.py` (`make_account`, `make_market`, in-memory SQLite, fixed UTC clock `NOW`).
- MQL5: compile check via `make compile` (must report `0 errors`). Live EA checks via `make doctor`.
- Strategy Tester: `scripts/run_tester.sh` (requires a logged-in account).
