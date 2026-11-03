int cheap_score(unsigned input)
{
    return (int)(input & 1u);
}

int complex_score(unsigned input)
{
    int count = 0;
    for (unsigned bit = 0; bit < 4; ++bit) {
        if ((input >> bit) & 1u)
            ++count;
    }
    return count;
}
