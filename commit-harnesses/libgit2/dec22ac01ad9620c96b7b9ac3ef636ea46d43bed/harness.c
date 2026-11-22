/* Commit dec22ac01ad9620c96b7b9ac3ef636ea46d43bed
 * Reference: tests/libgit2/pack/limits.c & tests/libgit2/delta/apply.c; src/libgit2/settings.c & delta.c max object size limit
 * Symbolic domain: 16-byte symbolic base and delta buffers with lengths 0..16; symbolic GIT_OPT_SET_PACK_MAX_OBJECT_SIZE 0..64
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "delta.h"
#include "alloc.h"

int main(void) {
    unsigned char base[16], delta[16];
    size_t base_len, delta_len, max_obj;
    klee_make_symbolic(base, sizeof(base), "base");
    klee_make_symbolic(delta, sizeof(delta), "delta");
    klee_make_symbolic(&base_len, sizeof(base_len), "base_len");
    klee_make_symbolic(&delta_len, sizeof(delta_len), "delta_len");
    klee_make_symbolic(&max_obj, sizeof(max_obj), "max_obj");
    klee_assume(base_len <= sizeof(base));
    klee_assume(delta_len <= sizeof(delta));
    klee_assume(max_obj <= 64);

    if (git_libgit2_init() < 0) return 0;
    size_t saved = 0, got = 0;
    (void)git_libgit2_opts(GIT_OPT_GET_PACK_MAX_OBJECT_SIZE, &saved);
    (void)git_libgit2_opts(GIT_OPT_SET_PACK_MAX_OBJECT_SIZE, max_obj);
    (void)git_libgit2_opts(GIT_OPT_GET_PACK_MAX_OBJECT_SIZE, &got);

    void *out = NULL;
    size_t out_len = 0;
    if (git_delta_apply(&out, &out_len, base, base_len, delta, delta_len) == 0 && out) {
        git__free(out);
    }

    (void)git_libgit2_opts(GIT_OPT_SET_PACK_MAX_OBJECT_SIZE, saved);
    git_libgit2_shutdown();
    return 0;
}
