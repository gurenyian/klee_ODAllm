/* Commit 1e4178b27f458904d3d2e2256a831708912e8b1a
 * Reference: test/example.c test_flush/test_large_deflate; deflate.c unfinished stream reset
 * Symbolic domain: 48 symbolic bytes; split 0..48; capacity 1..256; level 0..2; NO_FLUSH or SYNC_FLUSH; windowBits=9 memLevel=1
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char input[48], output[256];
    unsigned split, capacity;
    int level, flush;
    klee_make_symbolic(input, sizeof(input), "data");
    klee_make_symbolic(&split, sizeof(split), "split");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_make_symbolic(&flush, sizeof(flush), "flush");
    klee_assume(split <= sizeof(input));
    klee_assume(capacity >= 1);
    klee_assume(capacity <= sizeof(output));
    klee_assume(level >= 0);
    klee_assume(level <= 2);
    klee_assume(flush == Z_NO_FLUSH || flush == Z_SYNC_FLUSH);
    z_stream s = {0};
    if (deflateInit2(&s, level, Z_DEFLATED, 9, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = split;
    s.next_out = output; s.avail_out = capacity;
    (void)deflate(&s, flush);
    (void)deflateResetKeep(&s);
    s.next_in = input + split; s.avail_in = sizeof(input) - split;
    s.next_out = output; s.avail_out = sizeof(output);
    (void)deflate(&s, Z_FINISH);
    deflateEnd(&s);
    return 0;
}
