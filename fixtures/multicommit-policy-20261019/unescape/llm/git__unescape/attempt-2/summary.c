size_t git__unescape(char *str)
{
	unsigned i, pos = 0;
	unsigned char c, n;

	for (i = 0; i < 12; i++) {
		c = (unsigned char)str[i];
		n = (unsigned char)str[i + 1];
		if (c == '\\' && n != 0) {
			i++;
			c = n;
		}
		str[pos] = (char)c;
		pos++;
	}

	if (pos != 12)
		str[pos] = '\0';

	return (size_t)pos;
}
