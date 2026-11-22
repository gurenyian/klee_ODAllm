/* Commit b41f738189f282474f76f8f81d1eba7e1649da59
 * Reference: test/example.c test_flush and CRC API; crc32.c crc32_z braid threshold
 * Symbolic domain: 128 symbolic bytes; length 0..120; alignment 0..7; arbitrary unsigned long initial CRC
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char input[128];
    unsigned length, offset;
    unsigned long initial;
    klee_make_symbolic(input, sizeof(input), "crc_bytes");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&offset, sizeof(offset), "alignment");
    klee_make_symbolic(&initial, sizeof(initial), "initial_crc");
    klee_assume(length <= 120);
    klee_assume(offset <= 7);
    volatile uLong result = crc32(initial, input + offset, length);
    (void)result;
    return 0;
}
