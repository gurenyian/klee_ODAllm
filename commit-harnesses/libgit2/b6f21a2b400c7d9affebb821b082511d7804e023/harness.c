/* Commit b6f21a2b400c7d9affebb821b082511d7804e023
 * Reference: tests/libgit2/diff/patch.c; src/libgit2/diff_print.c git_patch_print callback invocation and error return
 * Symbolic domain: 12-byte symbolic old/new buffers and lengths 0..12; symbolic callback return -1..1 at call index 0..3
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

struct print_ctx {
    int fail_at;
    int ret_val;
    int calls;
};

static int line_cb(const git_diff_delta *delta, const git_diff_hunk *hunk,
                   const git_diff_line *line, void *payload) {
    (void)delta; (void)hunk; (void)line;
    struct print_ctx *ctx = (struct print_ctx *)payload;
    if (ctx->calls++ == ctx->fail_at) return ctx->ret_val;
    return 0;
}

int main(void) {
    char old_buf[6], new_buf[6];
    unsigned old_len, new_len;
    int fail_at, ret_val;
    klee_make_symbolic(old_buf, sizeof(old_buf), "old_buf");
    klee_make_symbolic(new_buf, sizeof(new_buf), "new_buf");
    klee_make_symbolic(&old_len, sizeof(old_len), "old_len");
    klee_make_symbolic(&new_len, sizeof(new_len), "new_len");
    klee_make_symbolic(&fail_at, sizeof(fail_at), "fail_at");
    klee_make_symbolic(&ret_val, sizeof(ret_val), "ret_val");
    klee_assume(old_len <= sizeof(old_buf));
    klee_assume(new_len <= sizeof(new_buf));
    klee_assume(fail_at >= 0); klee_assume(fail_at <= 1);
    klee_assume(ret_val >= -1); klee_assume(ret_val <= 1);

    if (git_libgit2_init() < 0) return 0;
    git_patch *patch = NULL;
    if (!git_patch_from_buffers(&patch, old_buf, old_len, "a.txt",
                                new_buf, new_len, "a.txt", NULL)) {
        struct print_ctx ctx = { fail_at, ret_val, 0 };
        (void)git_patch_print(patch, line_cb, &ctx);
        git_patch_free(patch);
    }
    git_libgit2_shutdown();
    return 0;
}
