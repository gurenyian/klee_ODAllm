/* Commit c042415934a0487e87e17f4b634e079d17f7aaf8
 * Reference: test/infcover.c cover_wrap set-window-from-header and cover_support inflateReset
 * Symbolic domain: 12 symbolic payload and 64 symbolic dictionary bytes; symbolic window exponents 0..7; init wbits 0/32/15; set_dict toggle
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char body[12], output[512], dictionary[64];
    unsigned char exponent, second_exponent, mode, set_dict;
    klee_make_symbolic(body, sizeof(body), "body");
    klee_make_symbolic(dictionary, sizeof(dictionary), "dictionary");
    klee_make_symbolic(&exponent, 1, "first_window");
    klee_make_symbolic(&second_exponent, 1, "second_window");
    klee_make_symbolic(&mode, 1, "init_mode");
    klee_make_symbolic(&set_dict, 1, "set_dict");
    klee_assume(exponent <= 7);
    klee_assume(second_exponent <= 7);
    klee_assume(mode <= 2);
    klee_assume(set_dict <= 1);
    unsigned char first[14], second[14];
    memcpy(first + 2, body, sizeof(body));
    memcpy(second + 2, body, sizeof(body));
    first[0] = (unsigned char)((exponent << 4) | 8);
    first[1] = (unsigned char)((31 - (((unsigned)first[0] << 8) % 31)) % 31);
    second[0] = (unsigned char)((second_exponent << 4) | 8);
    second[1] = (unsigned char)((31 - (((unsigned)second[0] << 8) % 31)) % 31);
    z_stream s = {0};
    int wbits = mode == 0 ? 0 : mode == 1 ? 32 : 15;
    if (inflateInit2(&s, wbits) != Z_OK) return 0;
    s.next_in = first; s.avail_in = sizeof(first);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)inflate(&s, Z_NO_FLUSH);
    if (set_dict) (void)inflateSetDictionary(&s, dictionary, sizeof(dictionary));
    (void)inflateReset(&s);
    s.next_in = second; s.avail_in = sizeof(second);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)inflate(&s, Z_FINISH);
    inflateEnd(&s);
    return 0;
}
