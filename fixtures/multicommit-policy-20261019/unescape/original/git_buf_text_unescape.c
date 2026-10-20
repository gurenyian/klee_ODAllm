void git_buf_text_unescape(git_buf *buf)
{
	buf->size = git__unescape(buf->ptr);
}
