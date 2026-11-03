static unsigned mask_low(unsigned input)
{
    return input & 31u;
}

static unsigned count_low_bits(unsigned input)
{
    unsigned count = 0;
    for (unsigned bit = 0; bit < 5; ++bit) {
        if ((input >> bit) & 1u)
            ++count;
    }
    return count;
}

int complex_update(unsigned input, unsigned *output)
{
    *output = count_low_bits(mask_low(input));
    return (int)((input >> 1) & 1u);
}
