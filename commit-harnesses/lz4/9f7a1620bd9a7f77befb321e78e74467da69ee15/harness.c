/* Commit 9f7a1620bd9a7f77befb321e78e74467da69ee15
 * Reference: tests/unit/unittest_lz4.c compress_fast_extState_fastReset_usedState; lib/lz4.c usedTable stale-entry handling
 * Symbolic domain: 6 block match layouts; accel 1..4; len2 in {64,128,192,256}; fresh vs used state; noDict vs extDict mode
 */
#define LZ4_STATIC_LINKING_ONLY
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"

static void fill_noise(char *buf, size_t n, uint32_t seed) {
    uint32_t s = seed;
    for (size_t i = 0; i < n; ++i) {
        s = s * 1664525U + 1013904223U;
        buf[i] = (char)(s >> 24);
    }
}

int main(void) {
    /* Small blocks (< 1KB) reusing a used LZ4_stream_t table, modeled on
     * tests/unit/unittest_lz4.c compress_fast_extState_fastReset_usedState. */
    char src1[256], src2[256], dict[64], dst[384];
    unsigned char variant, accel, reuse_state, use_dict, len_sel;

    klee_make_symbolic(&variant, 1, "variant");
    klee_make_symbolic(&accel, 1, "accel");
    klee_make_symbolic(&reuse_state, 1, "reuse_state");
    klee_make_symbolic(&use_dict, 1, "use_dict");
    klee_make_symbolic(&len_sel, 1, "len_sel");
    klee_assume(variant <= 5);
    klee_assume(accel >= 1); klee_assume(accel <= 4);
    klee_assume(reuse_state <= 1);
    klee_assume(use_dict <= 1);
    klee_assume(len_sel <= 3);

    int len2 = 256;
    if (len_sel == 0) len2 = 64;
    else if (len_sel == 1) len2 = 128;
    else if (len_sel == 2) len2 = 192;
    else len2 = 256;

    int a = 1;
    if (accel == 1) a = 1;
    else if (accel == 2) a = 2;
    else if (accel == 3) a = 3;
    else a = 4;
    fill_noise(src1, sizeof(src1), 0x12345678U);
    fill_noise(src2, sizeof(src2), 0x87654321U);
    fill_noise(dict, sizeof(dict), 0xCAFEBABEU);

    if (variant == 0) {
        /* Exact unittest_lz4.c compress_fast_extState_fastReset_usedState layout */
        const char *p = src2 + 1;
        const char *m = src2 + 80;
        memcpy(src2 + 40, p, 4);
        src2[44] = (char)(p[4] ^ 1);
        src2[92] = (char)(p[0] ^ 1);
        memcpy(src2 + 150, m, 12);
        src2[149] = (char)(src2[79] ^ 1);
        memcpy(src2 + 162, p, 16);
        src2[0] = (char)(m[11] ^ 1);
    } else if (variant == 1) {
        /* Repeated match inside current block so prevIndex >= startIndex */
        memcpy(src2 + 32, src2 + 8, 12);
        memcpy(src2 + 44, src2 + 20, 12);
        memcpy(src2 + 80, src2 + 32, 24);
    } else if (variant == 2) {
        /* Periodic repeats triggering multiple _resume candidates */
        for (size_t i = 0; i < sizeof(src2); ++i) src2[i] = (char)('A' + (i % 7));
    } else if (variant == 3) {
        /* Matches referencing dict prefix when use_dict=1 */
        memcpy(src2 + 16, dict + 8, 16);
        memcpy(src2 + 40, dict + 24, 16);
        memcpy(src2 + 72, src2 + 16, 16);
    } else if (variant == 4) {
        /* Highly compressible run */
        memset(src2, 'z', sizeof(src2));
        src2[17] = 'a'; src2[49] = 'b';
    } else {
        /* Same buffer as src1 so used table has stale matches */
        memcpy(src2, src1, sizeof(src2));
        memcpy(src2 + 60, src2 + 10, 16);
    }

    LZ4_stream_t *state = LZ4_createStream();
    if (!state) return 0;
    if (use_dict) {
        LZ4_loadDict(state, dict, (int)sizeof(dict));
        (void)LZ4_compress_fast_continue(state, src2, dst, len2, (int)sizeof(dst), a);
    } else {
        if (reuse_state) {
            (void)LZ4_compress_fast_extState_fastReset(state, src1, dst, 256, (int)sizeof(dst), a);
        }
        (void)LZ4_compress_fast_extState_fastReset(state, src2, dst, len2, (int)sizeof(dst), a);
    }
    LZ4_freeStream(state);
    return 0;
}
