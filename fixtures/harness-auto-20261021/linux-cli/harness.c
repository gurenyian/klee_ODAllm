#include "oda_harness.h"
#include "project.h"
#include "stdint.h"

int main(void) {
unsigned int input = 0u;
int ret = 0;
unsigned char oda_input[1];
klee_make_symbolic(oda_input, sizeof(oda_input), "oda_input");
input = (unsigned int)(oda_input[0] & 0x0Fu);
ret = process(input);
oda_observe(&ret, sizeof(ret));

return 0;
}
