PYTHON ?= python3
CC ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Werror -std=c11 -fPIC
PREFIX ?= /usr/local

.PHONY: install test c-api clean
install:
	$(PYTHON) -m pip install -e .
test:
	$(PYTHON) -m pytest -q
c-api: build/libinnpred.so
build/libinnpred.so: c/src/innpred.c c/include/innpred.h
	mkdir -p build
	$(CC) $(CFLAGS) -Ic/include -shared -o $@ c/src/innpred.c -lm
clean:
	rm -rf build
