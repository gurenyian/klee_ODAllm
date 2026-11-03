int leaf_update(unsigned input, unsigned *output);
int complex_update(unsigned input, unsigned *output);

int process(unsigned input)
{
    unsigned output = 0;
    leaf_update(input, &output);
    int status = complex_update(input, &output);
    if (status == 0 && output == 3)
        return 100;
    return 0;
}
