# C API (numeric baseline)

Run `make c-api` to build `build/libinnpred.so` from `c/src/innpred.c`. Public header is `c/include/innpred.h`. It is an independent, optional native interface and is not required for Python execution. Link with `-lm` and pass strictly positive prices **in a single currency**. The caller allocates `nights` doubles for the output and provides the weekday of the first night (Monday=0). Returns 0 on success or -1 on invalid input/allocation error. ABI version is `INNPRED_ABI_VERSION` (1). No scraping, date lookup, IPC, or conversion is implemented in C.

```c
#include "innpred.h"
#include <stdio.h>
int main(void) {
    double prices[] = {100, 200};
    double trace[2];
    if (innpred_price_trace(prices, 2, 2, 3, 1, 3, 4, 2, trace)) return 1;
    printf("%.2f %.2f\n", trace[0], trace[1]);
    return 0;
}
```

Compile with `cc -Ic/include example.c -Lbuild -linnpred -Wl,-rpath,build -o example`. For portability, consumers should copy/install the shared library and header to appropriate locations and manage runtime linker paths. This is not a Python extension module.
