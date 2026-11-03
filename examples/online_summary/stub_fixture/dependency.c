int leaf_update(unsigned input, unsigned *output)
{
    *output = input & 1u;
    return 0;
}

static unsigned count_low_bits(unsigned input)
{
    unsigned count = 0;
    for (unsigned bit = 0; bit < 4; ++bit) {
        if ((input >> bit) & 1u)
            ++count;
    }
    return count;
}

int complex_update(unsigned input, unsigned *output)
{
    *output = count_low_bits(input);
    return (int)(input & 1u);
}
