PYTHON ?= python3
CC ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Werror -std=c11 -fPIC
CXXFLAGS ?= -O2 -Wall -Wextra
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

.PHONY: innml-backend install-innml-reader offline-smoke-innml test-innml
innml-backend: build/innml-reader

LIBSTONE_HEADER := $(LIBSTONE_DIR)/firestone/libdsl/LibDSL.hpp

$(LIBSTONE_HEADER):
	@test -f "$@" || { \
		echo 'Missing $@. Initialize third_party/libstone or set LIBSTONE_DIR.' >&2; exit 1; \
	}

build/innml-reader: innml/reader.cpp $(LIBSTONE_HEADER) Makefile
	mkdir -p $(@D)
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -std=c++20 -I"$(LIBSTONE_DIR)/firestone/libdsl" $< $(LDFLAGS) -o $@

install-innml-reader: innml-backend
	install -D -m 755 build/innml-reader "$(DESTDIR)$(PREFIX)/bin/innml-reader"

offline-smoke-innml: innml-backend
	@set -e; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	mkdir "$$tmp/modules"; \
	cp examples/innml/*.innml "$$tmp"; \
	cp examples/innml/modules/*.innml "$$tmp/modules"; \
	for file in "$$tmp/"*.innml; do $(PYTHON) -m innml check "$$file"; done; \
	$(PYTHON) -m innpred --profile "$$tmp/profile-offline.innml" --once; \
	$(PYTHON) -m innpred --profile "$$tmp/profile-offline.innml" --verify

test-innml: innml-backend
	$(PYTHON) -m pytest -q tests/test_innml*.py
