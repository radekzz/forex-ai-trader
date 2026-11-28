PY := .venv/bin/python
.PHONY: setup doctor start stop status test smoke-test report compile kill unkill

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

start:
	@./scripts/start.sh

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
