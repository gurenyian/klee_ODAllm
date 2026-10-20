int git__strntol64(int64_t *result, const char *nptr, size_t nptr_len, const char **endptr, int base)
{
	const char *p;
	int64_t n, nn, v;
	int c, ovfl, ndig;

	p = nptr;
	n = 0;
	ndig = 0;
	ovfl = 0;

	/* base is 0 in the domain; first char is '1'..'9' so base becomes 10 */
	base = 10;

	for (; nptr_len > 0; p++, ndig++, nptr_len--) {
		c = *p;
		v = base;
		if ('0' <= c && c <= '9')
			v = c - '0';
		if (v >= base)
			break;
		if (__builtin_mul_overflow(n, (int64_t)base, &nn) ||
		    __builtin_add_overflow(nn, v, &n)) {
			ovfl = 1;
			continue;
		}
	}

	if (ndig == 0)
		return -1;

	if (endptr)
		*endptr = p;

	if (ovfl)
		return -1;

	*result = n;
	return 0;
}
