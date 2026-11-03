#include <stdint.h>

int classify(unsigned input);

#ifdef ODA_POLICY
uint64_t oda_online_mask(void);

static int classify_for_test(unsigned input)
{
    uint64_t mask = oda_online_mask();
    if (mask == UINT64_MAX)
        return classify(input);
    return (int)((mask >> (input * 4u)) & 15u);
}
#else
#define classify_for_test classify
#endif

int process(unsigned input)
{
    int score = classify_for_test(input);
    if (score == 4)
        return 100;
    if (score == 0)
        return 1;
    return 0;
}
