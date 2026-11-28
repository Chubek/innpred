#ifndef INNPRED_H
#define INNPRED_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ABI version 1. Caller owns output. No Python runtime required.
 * Prices are single-currency comparable offers, not guaranteed quotes.
 * Returns 0 on success, -1 for invalid arguments.
 * dates: weekday of first night (Mon=0 ... Sun=6); out must have nights elements.
 */
#define INNPRED_ABI_VERSION 1
int innpred_price_trace(const double *prices, size_t price_count,
                        unsigned occupied_rooms, unsigned empty_rooms,
                        unsigned reservations, unsigned guests,
                        unsigned first_weekday, size_t nights, double *out);

#ifdef __cplusplus
}
#endif
#endif
