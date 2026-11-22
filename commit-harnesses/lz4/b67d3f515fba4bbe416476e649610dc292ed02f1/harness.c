/* Commit b67d3f515fba4bbe416476e649610dc292ed02f1
 * Reference: tests/unit/unittest_lz4.c decompress_safe_errorCodes; lib/lz4.c distinct -1/-2/-3 decompression error codes
 * Symbolic domain: 32 symbolic compressed bytes; src_size 0..32; dst_cap 0..160; partial toggle with target 0..dst_cap
 */
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"

int main(void) {
    char compressed[32];
    char dst[160];
    int src_size, dst_cap, target;
    unsigned char partial;
    klee_make_symbolic(compressed, sizeof(compressed), "compressed");
    klee_make_symbolic(&src_size, sizeof(src_size), "src_size");
    klee_make_symbolic(&dst_cap, sizeof(dst_cap), "dst_cap");
    klee_make_symbolic(&target, sizeof(target), "target");
    klee_make_symbolic(&partial, 1, "partial");
    klee_assume(src_size >= 0);
    klee_assume(src_size <= (int)sizeof(compressed));
    klee_assume(dst_cap >= 0);
    klee_assume(dst_cap <= (int)sizeof(dst));
    klee_assume(target >= 0);
    klee_assume(target <= dst_cap);
    klee_assume(partial <= 1);
    volatile int r;
    if (partial) {
        r = LZ4_decompress_safe_partial(compressed, dst, src_size, target, dst_cap);
    } else {
        r = LZ4_decompress_safe(compressed, dst, src_size, dst_cap);
    }
    (void)r;
    return 0;
}
