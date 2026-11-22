/* Commit 2022b9de9825664cb15cda72ec5e23832870c62f
 * Reference: test/example.c test_flush; deflate.c deflateResetKeep level-zero matches
 * Symbolic domain: 32 symbolic bytes; length 0..32; capacity 1..256; compression level 0..2; windowBits=9 memLevel=1
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char input[32], output[256];
    unsigned length, capacity;
    int level;
    klee_make_symbolic(input, sizeof(input), "input");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_assume(length <= sizeof(input));
    klee_assume(capacity >= 1);
    klee_assume(capacity <= sizeof(output));
    klee_assume(level >= 0);
    klee_assume(level <= 2);
    z_stream s = {0};
    if (deflateInit2(&s, level, Z_DEFLATED, 9, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = length;
    s.next_out = output; s.avail_out = capacity;
    (void)deflate(&s, Z_NO_FLUSH);
    (void)deflateResetKeep(&s);
    s.next_in = input; s.avail_in = length;
    s.next_out = output; s.avail_out = sizeof(output);
    (void)deflate(&s, Z_FINISH);
    deflateEnd(&s);
    return 0;
}
