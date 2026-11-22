/* Commit 07ef7ce6737ceec95888493d39315d5318f51a17
 * Reference: tests/libgit2/diff/diffiter.c iterate_files_progress; src/libgit2/diff.c, diff_print.c, patch.c progress & callbacks
 * Symbolic domain: symbolic buffers for 1- or 2-file diffs; pass_file_cb toggle; symbolic callback return -1..1 at index 0..2
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

struct cb_ctx {
    int fail_at;
    int ret_val;
    int calls;
    float last_progress;
};

static int file_cb(const git_diff_delta *delta, float progress, void *payload) {
    (void)delta;
    struct cb_ctx *ctx = (struct cb_ctx *)payload;
    ctx->last_progress = progress;
    if (ctx->calls++ == ctx->fail_at) return ctx->ret_val;
    return 0;
}

static int line_cb(const git_diff_delta *delta, const git_diff_hunk *hunk,
                   const git_diff_line *line, void *payload) {
    (void)delta; (void)hunk; (void)line;
    struct cb_ctx *ctx = (struct cb_ctx *)payload;
    if (ctx->calls++ == ctx->fail_at) return ctx->ret_val;
    return 0;
}

int main(void) {
    char old1[6], new1[6], old2[6], new2[6];
    unsigned len1, len2;
    int fail_at, ret_val;
    unsigned char pass_file_cb, multi_file;
    klee_make_symbolic(old1, sizeof(old1), "old1");
    klee_make_symbolic(new1, sizeof(new1), "new1");
    klee_make_symbolic(old2, sizeof(old2), "old2");
    klee_make_symbolic(new2, sizeof(new2), "new2");
    klee_make_symbolic(&len1, sizeof(len1), "len1");
    klee_make_symbolic(&len2, sizeof(len2), "len2");
    klee_make_symbolic(&fail_at, sizeof(fail_at), "fail_at");
    klee_make_symbolic(&ret_val, sizeof(ret_val), "ret_val");
    klee_make_symbolic(&pass_file_cb, 1, "pass_file_cb");
    klee_make_symbolic(&multi_file, 1, "multi_file");
    klee_assume(len1 <= sizeof(old1));
    klee_assume(len2 <= sizeof(old2));
    klee_assume(fail_at >= 0); klee_assume(fail_at <= 1);
    klee_assume(ret_val >= -1); klee_assume(ret_val <= 1);
    klee_assume(pass_file_cb <= 1);
    klee_assume(multi_file <= 1);

    if (git_libgit2_init() < 0) return 0;
    git_patch *p1 = NULL, *p2 = NULL;
    git_buf b1 = GIT_BUF_INIT, b2 = GIT_BUF_INIT;
    if (!git_patch_from_buffers(&p1, old1, len1, "a.txt", new1, len1, "a.txt", NULL)) {
        struct cb_ctx pctx = { fail_at, ret_val, 0, 0.0f };
        (void)git_patch_print(p1, line_cb, &pctx);
        (void)git_patch_to_buf(&b1, p1);
    }
    if (multi_file && !git_patch_from_buffers(&p2, old2, len2, "b.txt", new2, len2, "b.txt", NULL)) {
        (void)git_patch_to_buf(&b2, p2);
    }
    size_t total = b1.size + b2.size;
    if (total > 0) {
        char *combined = (char *)malloc(total + 1);
        if (combined) {
            if (b1.size) memcpy(combined, b1.ptr, b1.size);
            if (b2.size) memcpy(combined + b1.size, b2.ptr, b2.size);
            combined[total] = '\0';
            git_diff *diff = NULL;
            if (!git_diff_from_buffer(&diff, combined, total)) {
                struct cb_ctx dctx = { fail_at, ret_val, 0, 0.0f };
                (void)git_diff_foreach(diff, pass_file_cb ? file_cb : NULL, NULL, NULL, NULL, &dctx);
                git_diff_free(diff);
            }
            free(combined);
        }
    }
    git_buf_dispose(&b1);
    git_buf_dispose(&b2);
    git_patch_free(p1);
    git_patch_free(p2);
    git_libgit2_shutdown();
    return 0;
}
