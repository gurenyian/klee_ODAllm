int git__parse_bool(int *out, const char *value)
{
	if (value == NULL) {
		*out = 1;
		return 0;
	}
	if (!strcasecmp(value, "true") || !strcasecmp(value, "yes") || !strcasecmp(value, "on")) {
		*out = 1;
		return 0;
	}
	if (!strcasecmp(value, "false") || !strcasecmp(value, "no") || !strcasecmp(value, "off") || value[0] == '\0') {
		*out = 0;
		return 0;
	}
	return -1;
}
