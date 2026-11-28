# Architecture

See README.md "Architecture (current)" for the diagram. Key flows:

1. EA timer (2 s): heartbeat (10 s), account state (4 s), market data + closed bars (new bar only) -> bridge.
2. Engine: persists everything (SQLite, UTC), evaluates MA baseline on each new closed bar (decision only while
   `trading.enabled=false`), runs the smoke-test state machine, publishes pending signals (TTL 60 s).
3. EA polls signals, marks id processed (persisted) before acting, runs its own pre-trade checks, executes,
   verifies SL/TP, reports OPEN/CLOSE/REJECT; reports are idempotent on the Python side (`report_id` unique).
4. Risk authority order: EA hard caps > EA inputs > Python risk manager > strategy.
