/* Commit 066e0b68a6c26d6b737bfad2ba395eb1317ca645
 * Reference: test/infcover.c cover_wrap need-dictionary; inflate Z_NEED_DICT total_in accounting
 * Symbolic domain: 16 completely symbolic stream bytes and 16 symbolic dictionary bytes; length 2..16; split 1..length
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char input[16], output[128], dictionary[16];
    unsigned length, split;
    klee_make_symbolic(input, sizeof(input), "zlib_stream");
    klee_make_symbolic(dictionary, sizeof(dictionary), "dictionary");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&split, sizeof(split), "split");
    klee_assume(length >= 2);
    klee_assume(length <= sizeof(input));
    klee_assume(split >= 1);
    klee_assume(split <= length);
    z_stream s = {0};
    if (inflateInit(&s) != Z_OK) return 0;
    s.next_in = input; s.avail_in = split;
    s.next_out = output; s.avail_out = sizeof(output);
    int result = inflate(&s, Z_NO_FLUSH);
    if (result != Z_NEED_DICT && split < length) {
        s.next_in = input + split; s.avail_in = length - split;
        result = inflate(&s, Z_NO_FLUSH);
    }
    if (result == Z_NEED_DICT) {
        volatile unsigned long consumed = s.total_in;
        (void)consumed;
        (void)inflateSetDictionary(&s, dictionary, sizeof(dictionary));
    }
    inflateEnd(&s);
    return 0;
}
