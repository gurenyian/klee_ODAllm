/* Commit 40e399f1ee97b923058e4662456d941f51d1c9a4
 * Reference: test/infcover.c cover_wrap inflateSync marker, inflateValidate, and gzip/zlib/raw wrap cases
 * Symbolic domain: 8 pre-sync, 6 sync, and 16 post-reset symbolic bytes; wrappers -15/0/31/47; validate, seen_header, use_marker booleans
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char first[8], second[16], sync_buf[6], output[512];
    unsigned char wrapper, validate, seen_header, use_marker;
    klee_make_symbolic(first, sizeof(first), "before_sync");
    klee_make_symbolic(second, sizeof(second), "after_reset");
    klee_make_symbolic(sync_buf, sizeof(sync_buf), "sync_bytes");
    klee_make_symbolic(&wrapper, 1, "wrapper");
    klee_make_symbolic(&validate, 1, "validate");
    klee_make_symbolic(&seen_header, 1, "seen_header");
    klee_make_symbolic(&use_marker, 1, "use_marker");
    klee_assume(wrapper <= 3);
    klee_assume(validate <= 1);
    klee_assume(seen_header <= 1);
    klee_assume(use_marker <= 1);
    int wbits = wrapper == 0 ? -15 : wrapper == 1 ? 0 : wrapper == 2 ? 31 : 47;
    z_stream s = {0};
    if (inflateInit2(&s, wbits) != Z_OK) return 0;
    if (seen_header) {
        if (wrapper == 1 || wrapper == 3) {
            first[0] = 0x78; first[1] = 0x9c;
        }
        s.next_in = first; s.avail_in = sizeof(first);
        s.next_out = output; s.avail_out = sizeof(output);
        (void)inflate(&s, Z_NO_FLUSH);
    }
    if (use_marker) {
        unsigned char marker[] = {0, 0, 255, 255};
        s.next_in = marker; s.avail_in = sizeof(marker);
    } else {
        s.next_in = sync_buf; s.avail_in = sizeof(sync_buf);
    }
    (void)inflateSync(&s);
    (void)inflateValidate(&s, validate);
    (void)inflateReset(&s);
    s.next_in = second; s.avail_in = sizeof(second);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)inflate(&s, Z_FINISH);
    inflateEnd(&s);
    return 0;
}
