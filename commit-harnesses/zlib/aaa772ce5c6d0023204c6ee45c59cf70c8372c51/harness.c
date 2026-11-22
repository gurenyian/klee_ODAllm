/* Commit aaa772ce5c6d0023204c6ee45c59cf70c8372c51
 * Reference: test/example.c test_dict_deflate; deflateSetDictionary wrapper and mid-stream rejection
 * Symbolic domain: 24 input and 32 dictionary symbolic bytes; lengths 0..24/0..32; out_cap 1..256; wrappers -9/9/25; memLevel=1; level 0..1; 3 timings
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char input[24], dictionary[32], output[256];
    unsigned dictionary_length, input_length, out_cap;
    unsigned char timing, wrapper, level;
    klee_make_symbolic(input, sizeof(input), "input");
    klee_make_symbolic(dictionary, sizeof(dictionary), "dictionary");
    klee_make_symbolic(&dictionary_length, sizeof(dictionary_length), "dictionary_length");
    klee_make_symbolic(&input_length, sizeof(input_length), "input_length");
    klee_make_symbolic(&out_cap, sizeof(out_cap), "out_cap");
    klee_make_symbolic(&timing, sizeof(timing), "dictionary_timing");
    klee_make_symbolic(&wrapper, sizeof(wrapper), "wrapper");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_assume(dictionary_length <= sizeof(dictionary));
    klee_assume(input_length <= sizeof(input));
    klee_assume(out_cap >= 1);
    klee_assume(out_cap <= sizeof(output));
    klee_assume(timing <= 2);
    klee_assume(wrapper <= 2);
    klee_assume(level <= 1);
    z_stream s = {0};
    int bits = wrapper == 0 ? -9 : wrapper == 1 ? 9 : 25;
    if (deflateInit2(&s, level, Z_DEFLATED, bits, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = input_length;
    s.next_out = output; s.avail_out = out_cap;
    if (timing != 0) (void)deflate(&s, timing == 1 ? Z_NO_FLUSH : Z_SYNC_FLUSH);
    (void)deflateSetDictionary(&s, dictionary, dictionary_length);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)deflate(&s, Z_FINISH);
    deflateEnd(&s);
    return 0;
}
