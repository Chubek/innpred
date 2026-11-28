#include "innpred.h"
#include <float.h>
#include <math.h>
#include <stdint.h>
#include <stdlib.h>

const char *innpred_version(void) {
    return "2.0";
}

int innpred_fit_ridge(const double *X, const double *y, size_t rows, size_t cols,
                      double l2, double *weights) {
    const size_t max_values = SIZE_MAX / sizeof(double);
    if (!X || !y || !weights || !rows || !cols || !isfinite(l2) || l2 < 0 ||
        cols >= max_values || rows > max_values / cols || cols > max_values / (cols + 1))
        return -1;
    const size_t stride = cols + 1;
    double *a = calloc(cols * stride, sizeof(double));
    if (!a) return -1;
    int status = -1;
    for (size_t r = 0; r < rows; ++r) {
        const double *x = X + r * cols;
        if (!isfinite(y[r])) goto done;
        for (size_t i = 0; i < cols; ++i) {
            if (!isfinite(x[i])) goto done;
            double *equation = a + i * stride;
            for (size_t j = 0; j < cols; ++j)
                equation[j] += x[i] * x[j];
            equation[cols] += x[i] * y[r];
        }
    }
    double scale = 0.0;
    for (size_t i = 0; i < cols; ++i) {
        a[i * stride + i] += l2;
        for (size_t j = 0; j <= cols; ++j) {
            double value = a[i * stride + j];
            if (!isfinite(value)) goto done;
            if (j < cols && fabs(value) > scale) scale = fabs(value);
        }
    }
    const double tolerance = scale * DBL_EPSILON * (double)cols;
    for (size_t i = 0; i < cols; ++i) {
        size_t pivot = i;
        for (size_t j = i + 1; j < cols; ++j)
            if (fabs(a[j * stride + i]) > fabs(a[pivot * stride + i])) pivot = j;
        if (fabs(a[pivot * stride + i]) <= tolerance) goto done;
        if (pivot != i) {
            for (size_t k = i; k <= cols; ++k) {
                double tmp = a[i * stride + k];
                a[i * stride + k] = a[pivot * stride + k];
                a[pivot * stride + k] = tmp;
            }
        }
        for (size_t j = i + 1; j < cols; ++j) {
            double ratio = a[j * stride + i] / a[i * stride + i];
            a[j * stride + i] = 0.0;
            for (size_t k = i + 1; k <= cols; ++k)
                a[j * stride + k] -= ratio * a[i * stride + k];
        }
    }
    for (size_t i = cols; i-- > 0;) {
        double total = a[i * stride + cols];
        for (size_t j = i + 1; j < cols; ++j)
            total -= a[i * stride + j] * weights[j];
        weights[i] = total / a[i * stride + i];
        if (!isfinite(weights[i])) goto done;
    }
    status = 0;
done:
    free(a);
    return status;
}

int innpred_forecast_trace(const double *features, const double *weights,
                           const double *base_prices, size_t nights, size_t cols,
                           double min_multiplier, double max_multiplier, double *out) {
    if (!features || !weights || !base_prices || !out || !nights || !cols ||
        nights > (SIZE_MAX / sizeof(double)) / cols || !isfinite(min_multiplier) ||
        !isfinite(max_multiplier) || min_multiplier <= 0 || max_multiplier < min_multiplier)
        return -1;
    const double low = log(min_multiplier), high = log(max_multiplier);
    for (size_t j = 0; j < cols; ++j)
        if (!isfinite(weights[j])) return -1;
    for (size_t i = 0; i < nights; ++i) {
        if (!isfinite(base_prices[i]) || base_prices[i] <= 0) return -1;
        double score = 0.0;
        for (size_t j = 0; j < cols; ++j) {
            const double value = features[i * cols + j];
            if (!isfinite(value)) return -1;
            score += value * weights[j];
        }
        if (!isfinite(score)) return -1;
        const double multiplier = score <= low ? min_multiplier : score >= high ? max_multiplier : exp(score);
        const double price = base_prices[i] * multiplier;
        if (!isfinite(price) || price <= 0) return -1;
        out[i] = price;
    }
    return 0;
}

static int compare_double(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

int innpred_price_trace(const double *prices, size_t price_count,
                        unsigned occupied_rooms, unsigned empty_rooms,
                        unsigned reservations, unsigned guests,
                        unsigned first_weekday, size_t nights, double *out) {
    if (!prices || !out || !price_count || !nights || !guests || first_weekday > 6 ||
        price_count > SIZE_MAX / sizeof(double)) return -1;
    double *sorted = malloc(price_count * sizeof(double));
    if (!sorted) return -1;
    for (size_t i = 0; i < price_count; ++i) {
        if (!isfinite(prices[i]) || prices[i] <= 0) { free(sorted); return -1; }
        sorted[i] = prices[i];
    }
    qsort(sorted, price_count, sizeof(double), compare_double);
    double median = sorted[price_count / 2];
    if (!(price_count & 1)) median = sorted[price_count / 2 - 1] / 2 + median / 2;
    free(sorted);
    double total = (double)occupied_rooms + empty_rooms;
    double utilization = total > 0 ? occupied_rooms / total : 0;
    double pressure = 0.85 + 0.45 * utilization + 0.005 * reservations;
    if (pressure < 0.75) pressure = 0.75;
    if (pressure > 1.35) pressure = 1.35;
    double guest_factor = 1 + 0.08 * (guests > 2 ? (double)guests - 2 : 0);
    for (size_t i = 0; i < nights; ++i) {
        unsigned weekday = (first_weekday + i % 7) % 7;
        double value = median * pressure * guest_factor * (weekday == 4 || weekday == 5 ? 1.05 : 1);
        if (!isfinite(value)) return -1;
        out[i] = floor(value * 100 + 0.5) / 100;
    }
    return 0;
}
