#include "oda_harness.h"
#include "stddef.h"
#include "stdint.h"
#include "string.h"
#include "buffer.h"
#include "buf_text.h"

int main(void) {
git_buf buf;
char storage[9];
size_t i;
unsigned char oda_input[8];
klee_make_symbolic(oda_input, sizeof(oda_input), "oda_input");
for (i = 0; i < 8; i++)
    storage[i] = (char)oda_input[i];
storage[8] = '\0';
buf.ptr = storage;
buf.size = strlen(storage);
buf.asize = 9;
git_buf_text_unescape(&buf);
oda_observe(storage, 9);
oda_observe(&buf.size, sizeof(buf.size));
oda_observe(&buf.asize, sizeof(buf.asize));

return 0;
}
