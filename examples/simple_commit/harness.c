#include "oda_harness.h"
#include "project.h"

int main(void)
{
    unsigned input;
    klee_make_symbolic(&input, sizeof(input), "input");
    klee_assume(input < 4096);
    int result = process(input);
    oda_observe(&result, sizeof(result));
    return 0;
}
