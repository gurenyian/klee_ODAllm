#ifndef ODA_HARNESS_H
#define ODA_HARNESS_H
#include <stddef.h>
#include <klee/klee.h>
/* Observe every return/output/state field relevant to the operation. Avoid
 * pointer addresses and uninitialized structure padding. */
#ifdef ODA_NATIVE
#include <stdio.h>
extern void __llvm_profile_reset_counters(void);
static inline void oda_harness_measure_begin(void)
{
    __llvm_profile_reset_counters();
}
static inline void oda_observe(const void *data, size_t length)
{
    const unsigned char *p = (const unsigned char *)data;
    fputs("ODA:", stdout);
    for (size_t i = 0; i < length; ++i) printf("%02x", p[i]);
    putchar('\n');
}
#else
static inline void oda_harness_measure_begin(void) {}
static inline void oda_observe(const void *data, size_t length)
{
    (void)data;
    (void)length;
}
#endif
#endif
