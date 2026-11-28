#include "innpred.h"
#include <math.h>
#include <stdint.h>
#include <stdlib.h>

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
