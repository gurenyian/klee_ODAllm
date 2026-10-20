#include "oda_harness.h"
#include "project.h"
#include "oda_harness.h"

int main(void) {
unsigned int input = 0;
int ret = 0;
unsigned char oda_input[2];
klee_make_symbolic(oda_input, sizeof(oda_input), "oda_input");
input = ((unsigned int)oda_input[0] | ((unsigned int)oda_input[1] << 8)) & 0xFFFu;
ret = process(input);
oda_observe(&ret, sizeof(ret));

return 0;
}
