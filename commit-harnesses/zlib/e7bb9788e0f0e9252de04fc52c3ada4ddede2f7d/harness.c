/* Commit e7bb9788e0f0e9252de04fc52c3ada4ddede2f7d
 * Reference: test/infcover.c cover_support prime and cover_inflate fixed-block cases; inflate LEN fast-path guard
 * Symbolic domain: 24 symbolic compressed bytes; length 1..24; capacity 64..512; prime bits 0..16 and arbitrary value
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char input[24], output[512];
    unsigned length, capacity;
    int bits, value;
    klee_make_symbolic(input, sizeof(input), "raw_deflate");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&bits, sizeof(bits), "prime_bits");
    klee_make_symbolic(&value, sizeof(value), "prime_value");
    klee_assume(length >= 1);
    klee_assume(length <= sizeof(input));
    klee_assume(capacity >= 64);
    klee_assume(capacity <= sizeof(output));
    klee_assume(bits >= 0);
    klee_assume(bits <= 16);
    z_stream s = {0};
    if (inflateInit2(&s, -15) != Z_OK) return 0;
    (void)inflatePrime(&s, bits, value);
    s.next_in = input; s.avail_in = length;
    s.next_out = output; s.avail_out = capacity;
    (void)inflate(&s, Z_NO_FLUSH);
    (void)inflate(&s, Z_FINISH);
    inflateEnd(&s);
    return 0;
}
