#include "oda_harness.h"

#ifndef ODA_ROUNDS
#define ODA_ROUNDS 6
#endif

int process(const unsigned inputs[ODA_ROUNDS]);

int main(void)
{
    unsigned inputs[ODA_ROUNDS];
    klee_make_symbolic(inputs, sizeof(inputs), "inputs");
    int result = process(inputs);
    oda_observe(&result, sizeof(result));
    return 0;
}
