#ifndef INNPRED_H
#define INNPRED_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Standalone ABI. All numerical calls return 0 on success, -1 on failure.
 * Caller supplies all buffers; outputs must not overlap inputs.
 */
#define INNPRED_ABI_VERSION 2
const char *innpred_version(void);

/* Row-major X (rows * cols), y (rows), weights (cols). Penalizes every coefficient. */
int innpred_fit_ridge(const double *X, const double *y, size_t rows, size_t cols,
                      double l2, double *weights);

/* Row-major features (nights * cols), weights (cols), base_prices and out (nights).
 * Base prices must be strictly positive and in one currency. Results are unrounded.
 */
int innpred_forecast_trace(const double *features, const double *weights,
                           const double *base_prices, size_t nights, size_t cols,
                           double min_multiplier, double max_multiplier, double *out);

/* Legacy baseline. first_weekday is Mon=0 ... Sun=6; out has nights elements. */
int innpred_price_trace(const double *prices, size_t price_count,
                        unsigned occupied_rooms, unsigned empty_rooms,
                        unsigned reservations, unsigned guests,
                        unsigned first_weekday, size_t nights, double *out);

#ifdef __cplusplus
}
#endif
#endif
