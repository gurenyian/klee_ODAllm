#include "oda_harness.h"

int process(unsigned input);

int main(void)
{
    unsigned input;
    klee_make_symbolic(&input, sizeof(input), "input");
    klee_assume(input < 16);
    int result = process(input);
    oda_observe(&result, sizeof(result));
    return 0;
}
