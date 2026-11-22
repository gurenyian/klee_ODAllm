/* Commit 12d7b90980910fcd7713e58cedcca046acb5a55f
 * Reference: test/example.c deflatePrime raw-stream usage; deflate.c pending buffer memLevel=1 capacity check
 * Symbolic domain: 16 symbolic bytes; output capacity 0..64; prefill toggle; 1..6 extra deflatePrime calls; prime bits -1..17 and arbitrary value
 */
#include <klee/klee.h>
#include <zlib.h>
#include <string.h>

int main(void) {
    unsigned char input[16], output[64];
    unsigned capacity, extra_calls;
    unsigned char prefill;
    int bits, value;
    klee_make_symbolic(input, sizeof(input), "input");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&prefill, sizeof(prefill), "prefill");
    klee_make_symbolic(&extra_calls, sizeof(extra_calls), "extra_calls");
    klee_make_symbolic(&bits, sizeof(bits), "prime_bits");
    klee_make_symbolic(&value, sizeof(value), "prime_value");
    klee_assume(capacity <= sizeof(output));
    klee_assume(prefill <= 1);
    klee_assume(extra_calls >= 1);
    klee_assume(extra_calls <= 6);
    klee_assume(bits >= -1);
    klee_assume(bits <= 17);
    z_stream s = {0};
    if (deflateInit2(&s, 0, Z_DEFLATED, -9, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = sizeof(input);
    s.next_out = output; s.avail_out = capacity;
    (void)deflate(&s, Z_SYNC_FLUSH);
    if (prefill) {
        for (unsigned i = 0; i < 252; ++i) {
            if (deflatePrime(&s, 16, 0x5555) != Z_OK) break;
        }
    }
    for (unsigned i = 0; i < extra_calls; ++i) {
        if (deflatePrime(&s, bits, value) != Z_OK) break;
    }
    unsigned pending;
    int buffered;
    (void)deflatePending(&s, &pending, &buffered);
    deflateEnd(&s);
    return 0;
}
