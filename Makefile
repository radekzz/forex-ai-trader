PY := .venv/bin/python
.PHONY: setup doctor start stop restart status monitor dashboard paper-close-all history research backtest news test smoke-test report compile kill unkill

setup:            ## create venv, install deps, generate token, compile + install EA
	@test -d .venv || python3.12 -m venv .venv
	@$(PY) -m pip install -q --upgrade pip
	@$(PY) -m pip install -q -e '.[dev]'
	@$(PY) -m forex_trader.cli init-env
	@./scripts/compile_ea.sh
	@$(PY) -m forex_trader.cli configure-mt5

compile:
	@./scripts/compile_ea.sh

doctor:
	@$(PY) -m forex_trader.cli doctor

start:            ## start bridge API + MT5 with the EA, wait until the EA reports in, show the monitor once
	@./scripts/start.sh

restart:
	@./scripts/stop.sh; ./scripts/start.sh

paper-close-all:  ## close every open paper trade at the current live price (system must be running)
	@$(PY) -m forex_trader.cli paper-close-all

dashboard:        ## results page in the browser (reports/dashboard.html, auto-refreshed by the running bridge)
	@$(PY) -m forex_trader.cli dashboard

monitor:          ## live dashboard in the terminal (Ctrl+C to quit)
	@$(PY) -m forex_trader.cli monitor

research:         ## walk-forward research over all strategies/datasets now (runs automatically every 24 h)
	@$(PY) -m forex_trader.research.runner

backtest:         ## single backtest; default = MA 10/30 EURUSD M15 2025 (parity check with the MT5 Strategy Tester)
	@$(PY) -m forex_trader.cli backtest $(ARGS)

news:             ## upcoming high-impact events for the traded currencies
	@$(PY) -m forex_trader.cli news

history:          ## import the EA history export into data/historical/*.parquet now
	@$(PY) -m forex_trader.cli history

stop:
	@./scripts/stop.sh

status:
	@$(PY) -m forex_trader.cli status

test:
	@$(PY) -m pytest -q

smoke-test:       ## arm the one-time demo smoke test (executes when market is open)
	@$(PY) -m forex_trader.cli smoke-test

report:
	@$(PY) -m forex_trader.cli report

kill:             ## emergency: block all new EA orders
	@$(PY) -m forex_trader.cli kill

unkill:
	@$(PY) -m forex_trader.cli kill --off
