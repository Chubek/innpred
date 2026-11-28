# Standalone C API (ABI v2)

Build with `make c-api` to produce `build/libinnpred.so`. The public header is `c/include/innpred.h`, with `INNPRED_ABI_VERSION` set to `2`. There is no `Python.h` dependency. The optional `innpred.native` numeric interface loads the shared library through `ctypes` using `INNPRED_LIB` or `build/libinnpred.so` and falls back to Python if the library is unavailable. The CLI does not require the library. Standalone consumers can link with `-linnpred` and should configure their dynamic loader path; the library uses `libm`.

```c
int innpred_fit_ridge(const double *X, const double *y,
                     size_t rows, size_t cols, double l2, double *weights);
int innpred_forecast_trace(const double *features, const double *weights,
                          const double *base_prices, size_t nights, size_t cols,
                          double min_multiplier, double max_multiplier,
                          double *out);
const char *innpred_version(void);
```

`X` is a row-major `rows` × `cols` training matrix, `y` contains `rows` targets, and `weights` is caller-allocated with `cols` entries. `innpred_fit_ridge` solves the ridge normal equations by Gaussian elimination with partial pivoting. Use finite inputs and an appropriate nonnegative penalty; a singular system may fail without regularization. For InnPRED, targets are logarithms of the ratio of actual price to market median.

Forecast features are a row-major `nights` × `cols` matrix in the same column order as the fitted weights. Supply `nights` strictly positive, same-currency base prices and a valid positive multiplier range. The library exponentiates and clamps the per-row dot product, then multiplies by that night's base price. The caller allocates `nights` doubles for `out`. Numeric functions return `0` on success and a nonzero result on failure. The legacy `innpred_price_trace` baseline entry point remains available for existing callers; it is not the new ridge model.

The C library does not parse JSON or TOML, handle missing dates or currencies, select comparables, manage processes, or perform network requests. Input validation, model diagnostics, prior selection, and imputation policy belong to the Python application.
