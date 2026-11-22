/* Commit f14626e3a8f360436f918dcea7ff0cae4a13d8e0
 * Reference: tests/unit/unittest_lz4hc.c compress_HC_extendedState; lib/lz4hc.c LZ4_resetStreamHC on garbage state
 * Symbolic domain: symbolic garbage fill byte 0..255; level -1..12; 8 payload patterns; len 0..64; dst_cap 0..128
 */
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"
#include "lz4hc.h"

int main(void) {
    LZ4_streamHC_t state;
    unsigned char garbage, pattern_sel;
    int level, len, dst_cap;
    char input[64];
    char output[128];
    klee_make_symbolic(&garbage, 1, "garbage_byte");
    klee_make_symbolic(&pattern_sel, 1, "pattern_sel");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_make_symbolic(&len, sizeof(len), "len");
    klee_make_symbolic(&dst_cap, sizeof(dst_cap), "dst_cap");
    klee_assume(pattern_sel <= 7);
    klee_assume(level >= -1);
    klee_assume(level <= 12);
    klee_assume(len >= 0);
    klee_assume(len <= (int)sizeof(input));
    klee_assume(dst_cap >= 0);
    klee_assume(dst_cap <= (int)sizeof(output));
    for (size_t i = 0; i < sizeof(input); ++i) {
        if (pattern_sel == 0) input[i] = 0;
        else if (pattern_sel == 1) input[i] = 'a';
        else if (pattern_sel == 2) input[i] = (char)('a' + (i & 1));
        else if (pattern_sel == 3) input[i] = (char)('a' + (i & 3));
        else if (pattern_sel == 4) input[i] = (char)((i * 37 + 11) & 0xFF);
        else if (pattern_sel == 5) input[i] = (char)(i < 32 ? ('A' + (i & 7)) : ('A' + ((i - 32) & 7)));
        else if (pattern_sel == 6) input[i] = (char)((i * i + 3) & 0x7F);
        else input[i] = (char)(i < 16 ? 'x' : (char)(i * 19));
    }
    memset(&state, garbage, sizeof(state));
    LZ4_resetStreamHC(&state, level);
    (void)LZ4_compress_HC_continue(&state, input, output, len, dst_cap);
    return 0;
}
