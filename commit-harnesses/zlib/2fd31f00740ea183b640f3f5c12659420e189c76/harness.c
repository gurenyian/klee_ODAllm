/* Commit 2fd31f00740ea183b640f3f5c12659420e189c76
 * Reference: test/infcover.c cover_wrap bad zlib window and set-window-from-header cases
 * Symbolic domain: 8 symbolic header bytes; length 2..8; wbits in {0,9,12,15}; symbolic inflateSync toggle; 32KiB dictionary buffer
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char header[8], out[512], dictionary[32768];
    unsigned length;
    unsigned char wbits_sel, recovery;
    klee_make_symbolic(header, sizeof(header), "header");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&wbits_sel, 1, "wbits_sel");
    klee_make_symbolic(&recovery, 1, "recovery");
    klee_assume(length >= 2);
    klee_assume(length <= sizeof(header));
    klee_assume(wbits_sel <= 3);
    klee_assume(recovery <= 1);
    int wbits = wbits_sel == 0 ? 0 : wbits_sel == 1 ? 9 : wbits_sel == 2 ? 12 : 15;
    z_stream s = {0};
    if (inflateInit2(&s, wbits) != Z_OK) return 0;
    s.next_in = header; s.avail_in = length;
    s.next_out = out; s.avail_out = sizeof(out);
    (void)inflate(&s, Z_NO_FLUSH);
    if (recovery) (void)inflateSync(&s);
    (void)inflateReset(&s);
    unsigned size = 0;
    (void)inflateGetDictionary(&s, dictionary, &size);
    inflateEnd(&s);
    return 0;
}
