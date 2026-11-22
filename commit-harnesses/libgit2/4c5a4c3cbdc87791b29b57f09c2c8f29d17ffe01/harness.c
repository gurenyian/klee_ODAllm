/* Commit 4c5a4c3cbdc87791b29b57f09c2c8f29d17ffe01
 * Reference: tests/libgit2/patch/parse.c issue_6778_added_empty_file/_multiple; src/libgit2/patch_parse.c STATE_INDEX transitions
 * Symbolic domain: raw 95-byte symbolic patch mode + structured symbolic git header combinations with 16-byte symbolic tail
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

static void append_str(char *dst, size_t cap, size_t *len, const char *s) {
    size_t n = strlen(s);
    if (*len + n < cap) {
        memcpy(dst + *len, s, n);
        *len += n;
        dst[*len] = '\0';
    }
}

int main(void) {
    char raw[96];
    char tail[16];
    unsigned raw_len, tail_len;
    unsigned char mode, has_mode, has_index, has_body, has_second, second_index;

    klee_make_symbolic(raw, sizeof(raw), "raw_patch");
    klee_make_symbolic(tail, sizeof(tail), "tail");
    klee_make_symbolic(&raw_len, sizeof(raw_len), "raw_len");
    klee_make_symbolic(&tail_len, sizeof(tail_len), "tail_len");
    klee_make_symbolic(&mode, 1, "mode");
    klee_make_symbolic(&has_mode, 1, "has_mode");
    klee_make_symbolic(&has_index, 1, "has_index");
    klee_make_symbolic(&has_body, 1, "has_body");
    klee_make_symbolic(&has_second, 1, "has_second");
    klee_make_symbolic(&second_index, 1, "second_index");

    klee_assume(raw_len <= sizeof(raw) - 1);
    klee_assume(tail_len <= sizeof(tail));
    klee_assume(mode <= 1);
    klee_assume(has_mode <= 1);
    klee_assume(has_index <= 1);
    klee_assume(has_body <= 1);
    klee_assume(has_second <= 1);
    klee_assume(second_index <= 1);
    raw[raw_len] = '\0';

    if (git_libgit2_init() < 0) return 0;
    char buf[384];
    const char *text = raw;
    size_t len = raw_len;
    if (mode == 1) {
        len = 0;
        buf[0] = '\0';
        append_str(buf, sizeof(buf), &len, "diff --git a/file b/file\n");
        if (has_mode) append_str(buf, sizeof(buf), &len, "new file mode 100644\n");
        if (has_index) append_str(buf, sizeof(buf), &len, "index 0000000..e69de29\n");
        if (has_body) append_str(buf, sizeof(buf), &len, "--- /dev/null\n+++ b/file\n@@ -0,0 +1 @@\n+x\n");
        if (has_second) {
            append_str(buf, sizeof(buf), &len, "diff --git a/other b/other\n");
            if (second_index) append_str(buf, sizeof(buf), &len, "new file mode 100644\nindex 0000000..e69de29\n");
        }
        if (tail_len > 0 && len + tail_len < sizeof(buf)) {
            memcpy(buf + len, tail, tail_len);
            len += tail_len;
            buf[len] = '\0';
        }
        text = buf;
    }
    git_patch *patch = NULL;
    if (!git_patch_from_buffer(&patch, text, len, NULL)) git_patch_free(patch);
    git_diff *diff = NULL;
    if (!git_diff_from_buffer(&diff, text, len)) git_diff_free(diff);
    git_libgit2_shutdown();
    return 0;
}
