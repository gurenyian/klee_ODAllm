/* Commit a64f4f5fe02d7f897fddbf6deed64a3fd6cae3e6
 * Reference: tests/libgit2/core/opts.c; src/libgit2/settings.c GIT_OPT_GET_CACHED_MEMORY atomic retrieval
 * Symbolic domain: symbolic cache enable flag, object type, cache max_storage 0..65536, and object limit 0..4096
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

int main(void) {
    unsigned char enable_cache, obj_sel;
    size_t max_storage, obj_limit;
    klee_make_symbolic(&enable_cache, 1, "enable_cache");
    klee_make_symbolic(&obj_sel, 1, "obj_sel");
    klee_make_symbolic(&max_storage, sizeof(max_storage), "max_storage");
    klee_make_symbolic(&obj_limit, sizeof(obj_limit), "obj_limit");
    klee_assume(enable_cache <= 1);
    klee_assume(obj_sel <= 3);
    klee_assume(max_storage <= 65536);
    klee_assume(obj_limit <= 4096);

    if (git_libgit2_init() < 0) return 0;
    git_object_t types[4] = {GIT_OBJECT_COMMIT, GIT_OBJECT_TREE, GIT_OBJECT_BLOB, GIT_OBJECT_TAG};
    (void)git_libgit2_opts(GIT_OPT_ENABLE_CACHING, (int)enable_cache);
    (void)git_libgit2_opts(GIT_OPT_SET_CACHE_MAX_SIZE, (ssize_t)max_storage);
    (void)git_libgit2_opts(GIT_OPT_SET_CACHE_OBJECT_LIMIT, types[obj_sel], obj_limit);
    ssize_t current = -1, allowed = -1;
    (void)git_libgit2_opts(GIT_OPT_GET_CACHED_MEMORY, &current, &allowed);
    git_libgit2_shutdown();
    return 0;
}
