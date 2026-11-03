#include <stdio.h>

int classify(unsigned input)
{
    int count = 0;
    for (unsigned bit = 0; bit < 4; ++bit) {
        if ((input >> bit) & 1u)
            ++count;
    }
    return count;
}

#ifdef ODA_REFERENCE
int main(void)
{
    for (unsigned input = 0; input < 16; ++input)
        printf("%d\n", classify(input));
    return 0;
}
#endif
