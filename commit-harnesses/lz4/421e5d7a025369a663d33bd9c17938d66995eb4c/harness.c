/* Commit 421e5d7a025369a663d33bd9c17938d66995eb4c
 * Reference: tests/unit/unittest_lz4.c dictionary decompression; lib/lz4.c LZ4_wildCopy16 extDict fast loop
 * Symbolic domain: 96 symbolic dict bytes; 32 symbolic compressed block bytes; dict_size 1..96; src_size 1..32; dst_cap 64..256
 */
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"

int main(void) {
    char dict[96];
    char compressed[32];
    char dst[256];
    int dict_size, src_size, dst_cap;
    klee_make_symbolic(dict, sizeof(dict), "dict");
    klee_make_symbolic(compressed, sizeof(compressed), "compressed");
    klee_make_symbolic(&dict_size, sizeof(dict_size), "dict_size");
    klee_make_symbolic(&src_size, sizeof(src_size), "src_size");
    klee_make_symbolic(&dst_cap, sizeof(dst_cap), "dst_cap");
    klee_assume(dict_size >= 1);
    klee_assume(dict_size <= (int)sizeof(dict));
    klee_assume(src_size >= 1);
    klee_assume(src_size <= (int)sizeof(compressed));
    klee_assume(dst_cap >= 64);
    klee_assume(dst_cap <= (int)sizeof(dst));
    volatile int r = LZ4_decompress_safe_usingDict(compressed, dst, src_size, dst_cap, dict, dict_size);
    (void)r;
    return 0;
}
