/* Commit 1e9bbdc068642beb7cecd780d4c58e9571a0d787
 * Reference: tests/libgit2/config/read.c test_config_read__number_suffix_overflow; src/libgit2/config.c git_config_parse_int64
 * Symbolic domain: raw 23-byte symbolic string mode + structured symbolic signed 1..16-digit string with k/K/m/M/g/G suffixes
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

int main(void) {
    char raw[24];
    char digits[16];
    unsigned len, ndigits;
    unsigned char mode, neg, suffix_sel, extra_char;
    klee_make_symbolic(raw, sizeof(raw), "raw_value");
    klee_make_symbolic(digits, sizeof(digits), "digits");
    klee_make_symbolic(&len, sizeof(len), "len");
    klee_make_symbolic(&ndigits, sizeof(ndigits), "ndigits");
    klee_make_symbolic(&mode, 1, "mode");
    klee_make_symbolic(&neg, 1, "neg");
    klee_make_symbolic(&suffix_sel, 1, "suffix_sel");
    klee_make_symbolic(&extra_char, 1, "extra_char");
    klee_assume(len <= 22);
    klee_assume(ndigits >= 1); klee_assume(ndigits <= 16);
    klee_assume(mode <= 1);
    klee_assume(neg <= 1);
    klee_assume(suffix_sel <= 7);
    klee_assume(extra_char <= 1);

    char buf[24];
    const char *input = raw;
    if (mode == 0) {
        raw[len] = '\0';
        input = raw;
    } else {
        size_t pos = 0;
        if (neg) buf[pos++] = '-';
        for (size_t i = 0; i < 16; ++i) {
            if (i < ndigits) {
                klee_assume(digits[i] >= '0');
                klee_assume(digits[i] <= '9');
                buf[pos++] = digits[i];
            }
        }
        static const char suffixes[8] = {'\0', 'k', 'K', 'm', 'M', 'g', 'G', 'x'};
        if (suffix_sel != 0) {
            buf[pos++] = suffixes[suffix_sel];
            if (extra_char) buf[pos++] = '!';
        }
        buf[pos] = '\0';
        input = buf;
    }

    if (git_libgit2_init() < 0) return 0;
    int64_t val = 0;
    int b = 0;
    (void)git_config_parse_int64(&val, input);
    (void)git_config_parse_bool(&b, input);
    git_libgit2_shutdown();
    return 0;
}
