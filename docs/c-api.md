# Standalone C API (ABI v2)

Build with `make c-api` to produce `build/libinnpred.so`. The public header is `c/include/innpred.h`, with `INNPRED_ABI_VERSION` set to `2`. There is no `Python.h` dependency. The optional `innpred.native` numeric interface loads the shared library through `ctypes` using `INNPRED_LIB` or `build/libinnpred.so` and falls back to Python if the library is unavailable. The CLI does not require the library. Standalone consumers can link with `-linnpred` and should configure their dynamic loader path; the library uses `libm`.

The library implements only the numeric core. It does not parse inputs, validate provenance, choose comparables, select a currency or manage a cycle; those responsibilities stay in the Python application.

## Contract summary

All numerical calls return `0` on success and `-1` on failure. They do not set `errno`, print diagnostics or expose an error string. A caller must treat any `-1` as a rejected input or a numerical failure and must not read the output buffer as a result.

Memory ownership is entirely caller-side:

- Every pointer argument must reference storage the caller allocated and keeps alive for the call.
- Every output buffer must have the documented element count and must not overlap any input buffer.
- The library allocates only internal temporaries and frees them before returning. It returns no heap pointer.
- `innpred_version()` returns a pointer to static storage owned by the library; do not free or modify it.

The functions have no mutable global state and may be called concurrently from multiple threads with distinct buffers.

## `innpred_version`

```c
const char *innpred_version(void);
```

Returns the library version string, currently `"2.0"`. The Python loader accepts the library only when the major component before the first `.` is `2`. The returned pointer is valid for the lifetime of the process.

## `innpred_fit_ridge`

```c
int innpred_fit_ridge(const double *X, const double *y,
                      size_t rows, size_t cols, double l2, double *weights);
```

Fits `(XᵀX + l2 I) w = Xᵀy` and writes `cols` coefficients to `weights`.

| Argument | Shape / requirement |
| --- | --- |
| `X` | Row-major `rows × cols` matrix; `rows * cols` doubles. |
| `y` | `rows` targets. |
| `rows` | `> 0`. |
| `cols` | `> 0`. |
| `l2` | Finite, `>= 0`. Penalizes every coefficient, including the intercept column. |
| `weights` | Caller-allocated `cols` doubles; written only on success. |

The implementation accumulates the normal equations and solves them by Gaussian elimination with partial pivoting. Every input value and intermediate must be finite. A singular or near-singular system can fail without sufficient regularization; use a larger `l2`. Overflow of the size arithmetic, non-finite input, a singular pivot, or a non-finite coefficient returns `-1`.

For InnPRED, targets are logarithms of the ratio of actual price to market median, and the feature columns must follow the order in the next section.

## `innpred_forecast_trace`

```c
int innpred_forecast_trace(const double *features, const double *weights,
                           const double *base_prices, size_t nights, size_t cols,
                           double min_multiplier, double max_multiplier, double *out);
```

For each night, computes the dot product of that row with `weights`, exponentiates it, clamps the multiplier to `[min_multiplier, max_multiplier]`, and multiplies by that night's base price.

| Argument | Shape / requirement |
| --- | --- |
| `features` | Row-major `nights × cols` matrix; `nights * cols` doubles. |
| `weights` | `cols` doubles, in the same column order used to fit. |
| `base_prices` | `nights` doubles, strictly positive and in one currency. |
| `nights` | `> 0`. |
| `cols` | `> 0`. |
| `min_multiplier` | Finite, `> 0`. |
| `max_multiplier` | Finite, `>= min_multiplier`. |
| `out` | Caller-allocated `nights` doubles; written only on success. |

The computation is:

```text
score      = dot(feature_row, weights)
multiplier = min_multiplier if score <= log(min_multiplier)
             max_multiplier if score >= log(max_multiplier)
             exp(score) otherwise
price      = base_price * multiplier
```

Results are unrounded. Non-finite features, weights or base prices, a non-positive base price, an invalid multiplier range, size overflow, or a non-finite/non-positive price returns `-1`.

## Feature column order

`cols` must equal the length of `weights`, and feature rows must use this order. The Python model exposes the same order as `FEATURE_NAMES`.

| Index | Name | Group |
| --- | --- | --- |
| 0 | `intercept` | calendar |
| 1 | `occupied_share` | occupancy |
| 2 | `reservation_pressure` | occupancy |
| 3 | `empty_rooms_log` | occupancy |
| 4 | `guests_log` | party size |
| 5 | `weekend` | calendar |
| 6 | `horizon_offset` | horizon |
| 7 | `comparable_count_log` | market |
| 8 | `relative_spread` | market |
| 9 | `relative_distance` | market |

The definitions and bounds of each feature are in [design](design.md#target-and-feature-groups). The C library does not construct or validate these values; it only consumes them.

## Legacy `innpred_price_trace`

```c
int innpred_price_trace(const double *prices, size_t price_count,
                        unsigned occupied_rooms, unsigned empty_rooms,
                        unsigned reservations, unsigned guests,
                        unsigned first_weekday, size_t nights, double *out);
```

This is the older heuristic baseline, not the ridge model. It sorts `prices`, takes the median, computes a utilization pressure `0.85 + 0.45 * occupied / (occupied + empty) + 0.005 * reservations` clamped to `[0.75, 1.35]`, applies a guest factor `1 + 0.08 * max(0, guests - 2)`, applies a `1.05` factor on Friday/Saturday, and rounds each result to cents. `first_weekday` is Monday `0` through Sunday `6`. `guests` must be nonzero. It returns `0` on success and `-1` on invalid input, allocation failure or a non-finite result.

The legacy entry point remains available for existing callers; it is not used by the current forecast path.

## Minimal worked example

```c
#include "innpred.h"
#include <stdio.h>

int main(void) {
    /* Two training rows, two columns (intercept, occupied_share). */
    const double X[] = {1.0, 0.4, 1.0, 0.8};
    const double y[] = {0.10, 0.30};
    double weights[2];

    if (innpred_fit_ridge(X, y, 2, 2, 1.0, weights) != 0) {
        fprintf(stderr, "ridge fit failed\n");
        return 1;
    }

    /* One night; the base price is the observed comparable median. */
    const double features[] = {1.0, 0.6};
    const double base_prices[] = {150.0};
    double out[1];

    if (innpred_forecast_trace(features, weights, base_prices, 1, 2,
                               0.65, 1.60, out) != 0) {
        fprintf(stderr, "forecast failed\n");
        return 1;
    }

    printf("%s: %.2f\n", innpred_version(), out[0]);
    return 0;
}
```

Compile and link against the built library:

```sh
make c-api
cc -std=c11 -Ic/include example.c -Lbuild -linnpred -lm -o example
LD_LIBRARY_PATH=build ./example
```

For a system install, place `libinnpred.so` on the loader path (or link with an `-Wl,-rpath` entry) and compile with `-I` pointing at the installed header. On macOS the library would be a `.dylib`; the Makefile target is Linux-oriented.

## Dynamic loading from Python

`innpred.native` is optional and is used only for the numeric calls. It searches:

1. `INNPRED_LIB`, when set to a path;
2. `build/libinnpred.so` relative to the working directory;
3. `build/libinnpred.so` relative to the package root.

It rejects a library whose `innpred_version()` major component is not `2`, and otherwise falls back to the pure-Python implementation. This means a missing, incompatible or unloadable library degrades performance, not correctness. The CLI works without the library.

## Build details

The Makefile target uses:

```sh
cc -O2 -Wall -Wextra -Werror -std=c11 -fPIC -Ic/include -shared \
   -o build/libinnpred.so c/src/innpred.c -lm
```

`CC`, `CFLAGS` and `PREFIX` are overridable. The header is C and C++ compatible (`extern "C"` guards). The implementation uses `libm` for `log`, `exp`, `fabs`, `floor` and `isfinite`.

## Non-goals

The C library deliberately does not:

- parse JSON, TOML or any feed or history format;
- validate timestamps, provenance, freshness or feature availability;
- select or deduplicate comparables, or choose a currency;
- convert currencies or carry conversion provenance;
- choose prior weights, impute medians, or decide `insufficient_data`;
- produce diagnostics, validation metrics or residual bands;
- round forecast prices;
- manage processes, files, SQLite or network requests.

Those behaviors belong to the Python application and are documented in [design](design.md) and [operations](operations.md).
