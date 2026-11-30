PYTHON ?= python3
CC ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Werror -std=c11 -fPIC
LIBSTONE_DIR ?= third_party/libstone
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
	@tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	cp -R examples "$$tmp/examples"; \
	$(PYTHON) -c 'from pathlib import Path; import sys; p = Path(sys.argv[1]); s = p.read_text(); p.write_text(s.replace("/dev/shm/innpred-offline", "blotter"))' "$$tmp/examples/profile-offline.toml"; \
	$(PYTHON) -m innpred --profile "$$tmp/examples/profile-offline.toml" --once

clean:
	rm -rf build dist .pytest_cache .coverage htmlcov
	rm -rf *.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -f forecast.json audit.json model.json blotter.mmap blotter.lock
	rm -f refresh-state.json* cycle-state.json* cycle-commit.json* events.jsonl* *.accept.json *.pending.json *.stage.json
	rm -f examples/forecast.json examples/audit.json examples/model.json
	rm -f examples/refresh-state.json* examples/cycle-state.json* examples/cycle-commit.json*
	rm -f examples/events.jsonl* examples/occupancy-events-cursor.json* examples/*.accept.json examples/*.pending.json examples/*.stage.json
	rm -f occupancy-events-cursor.json*
	rm -f examples/market-cache.sqlite3* examples/message-dedup.sqlite3* examples/message-journal.sqlite3* examples/canonical-output.sqlite3*
	rm -rf audit-backups examples/audit-backups
	rm -f examples/forecast-live.json examples/audit-live.json examples/model-live.json

.PHONY: innml-backend test-innml
innml-backend: build/innml-reader

build/innml-reader: innml/reader.cpp $(LIBSTONE_DIR)/firestone/libdsl/LibDSL.hpp
	mkdir -p $(@D)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -std=c++20 -I"$(LIBSTONE_DIR)/firestone/libdsl" $< $(LDFLAGS) -o $@

test-innml: innml-backend
	$(PYTHON) -m pytest -q tests/test_innml.py
