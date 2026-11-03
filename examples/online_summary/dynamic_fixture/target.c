int cheap_score(unsigned input);
int complex_score(unsigned input);

int process(unsigned input)
{
    int cheap = cheap_score(input);
    int score;
    if (cheap == 0)
        score = complex_score(input);
    else
        score = complex_score(input);
    if (score == 4)
        return 100;
    return 0;
}
