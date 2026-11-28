PYTHON ?= python3
CC ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Werror -std=c11 -fPIC
PREFIX ?= /usr/local
PIP_FLAGS ?= --no-deps --no-build-isolation

.PHONY: install test c-api clean offline-smoke

install:
	$(PYTHON) -m pip install $(PIP_FLAGS) .

test:
	$(PYTHON) -m pytest -q

c-api: build/libinnpred.so

build/libinnpred.so: c/src/innpred.c c/include/innpred.h
	mkdir -p $(@D)
	$(CC) $(CFLAGS) -Ic/include -shared -o $@ c/src/innpred.c -lm

offline-smoke:
	$(PYTHON) -m innpred --profile examples/profile-offline.toml --once

clean:
	rm -rf build dist .pytest_cache .coverage htmlcov
	rm -rf *.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -f forecast.json audit.json model.json blotter.mmap blotter.lock
	rm -f refresh-state.json* cycle-state.json* cycle-commit.json* events.jsonl* *.pending.json *.stage.json
	rm -f examples/forecast.json examples/audit.json examples/model.json
	rm -f examples/refresh-state.json* examples/cycle-state.json* examples/cycle-commit.json*
	rm -f examples/events.jsonl* examples/*.pending.json examples/*.stage.json
	rm -f examples/forecast-live.json examples/audit-live.json examples/model-live.json
