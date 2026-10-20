int git__parse_bool(int *out, const char *value)
{
	unsigned i;
	int is_true = 0, is_false = 0;
	char c;

	if (value == NULL) {
		*out = 1;
		return 0;
	}

	/* empty string -> false */
	if (value[0] == '\0') {
		*out = 0;
		return 0;
	}

	/* ASCII case-insensitive match against the six literals, bounded by
	 * the 21-byte object; a mismatch at any position rules the literal out. */
	for (i = 0; i < 21; i++) {
		c = value[i];
		if (c >= 'A' && c <= 'Z')
			c = (char)(c - 'A' + 'a');

		/* "true" */
		if (i == 0 && c != 't') is_true = 1;
		if (i == 1 && c != 'r') is_true = 1;
		if (i == 2 && c != 'u') is_true = 1;
		if (i == 3 && c != 'e') is_true = 1;
		if (i == 4 && c != '\0') is_true = 1;

		/* "yes" */
		if (i == 0 && c != 'y') is_true = 1;
		if (i == 1 && c != 'e') is_true = 1;
		if (i == 2 && c != 's') is_true = 1;
		if (i == 3 && c != '\0') is_true = 1;

		/* "on" */
		if (i == 0 && c != 'o') is_true = 1;
		if (i == 1 && c != 'n') is_true = 1;
		if (i == 2 && c != '\0') is_true = 1;

		/* "false" */
		if (i == 0 && c != 'f') is_false = 1;
		if (i == 1 && c != 'a') is_false = 1;
		if (i == 2 && c != 'l') is_false = 1;
		if (i == 3 && c != 's') is_false = 1;
		if (i == 4 && c != 'e') is_false = 1;
		if (i == 5 && c != '\0') is_false = 1;

		/* "no" */
		if (i == 0 && c != 'n') is_false = 1;
		if (i == 1 && c != 'o') is_false = 1;
		if (i == 2 && c != '\0') is_false = 1;

		/* "off" */
		if (i == 0 && c != 'o') is_false = 1;
		if (i == 1 && c != 'f') is_false = 1;
		if (i == 2 && c != 'f') is_false = 1;
		if (i == 3 && c != '\0') is_false = 1;

		if (c == '\0')
			break;
	}

	if (!is_true) {
		*out = 1;
		return 0;
	}
	if (!is_false) {
		*out = 0;
		return 0;
	}

	return -1;
}
