#include "oda_harness.h"
#include "buf_text.h"

int main(void)
{
    unsigned char raw[8];
    char value[21] = {0};
    const char alphabet[] = {'a', 'b', '\\'};
    klee_make_symbolic(raw, sizeof(raw), "raw");
    for (unsigned i = 0; i < sizeof(raw); ++i) {
        klee_assume(raw[i] <= 2);
        value[i] = alphabet[raw[i]];
    }
    git_buf buffer = {value, sizeof(value), 8};
    git_buf_text_unescape(&buffer);
    oda_observe(&buffer.size, sizeof(buffer.size));
    oda_observe(value, sizeof(value));
    return 0;
}
