#ifndef ODA_ROUNDS
#define ODA_ROUNDS 6
#endif

int complex_update(unsigned input, unsigned *output);

int process(const unsigned inputs[ODA_ROUNDS])
{
    unsigned checksum = 0;
    unsigned high_count = 0;
    unsigned parity = 0;
    for (unsigned index = 0; index < ODA_ROUNDS; ++index) {
        unsigned output = 0;
        int status = complex_update(inputs[index], &output);
        checksum += output;
        high_count += output >= 3u;
        parity ^= (unsigned)status;
    }
    int classification = 0;
    if (checksum < ODA_ROUNDS * 2u)
        classification = -2;
    else if (high_count == ODA_ROUNDS && parity == 0u)
        classification = 200;
    else if (checksum == ODA_ROUNDS * 3u)
        classification = 100;
    else if (checksum > ODA_ROUNDS * 3u)
        classification = 50;
    else
        classification = 1;
    return classification;
}
