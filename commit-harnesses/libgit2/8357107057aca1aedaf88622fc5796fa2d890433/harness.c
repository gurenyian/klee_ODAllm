/* Commit 8357107057aca1aedaf88622fc5796fa2d890433
 * Reference: tests/libgit2/core/structinit.c; all 13 newly added *_options_init functions across 12 source files
 * Symbolic domain: symbolic selector 0..12 over all 13 new *_options_init APIs with unconstrained unsigned int version
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include <git2/sys/commit_graph.h>
#include <git2/sys/config.h>
#include <git2/sys/filter.h>
#include <git2/sys/odb_backend.h>
#include <git2/sys/midx.h>
#include <git2/sys/repository.h>

int main(void) {
    unsigned char which;
    unsigned int version;
    klee_make_symbolic(&which, 1, "which_options_init");
    klee_make_symbolic(&version, sizeof(version), "version");
    klee_assume(which <= 12);

    if (git_libgit2_init() < 0) return 0;
    switch (which) {
    case 0: { git_attr_options o; (void)git_attr_options_init(&o, version); break; }
    case 1: { git_commit_create_options o; (void)git_commit_create_options_init(&o, version); break; }
    case 2: { git_commit_create_ext_options o; (void)git_commit_create_ext_options_init(&o, version); break; }
    case 3: { git_commit_graph_open_options o; (void)git_commit_graph_open_options_init(&o, version); break; }
    case 4: { git_config_backend_memory_options o; (void)git_config_backend_memory_options_init(&o, version); break; }
    case 5: { git_email_create_options o; (void)git_email_create_options_init(&o, version); break; }
    case 6: { git_filter_options o; (void)git_filter_options_init(&o, version); break; }
    case 7: { git_index_options o; (void)git_index_options_init(&o, version); break; }
    case 8: { git_midx_writer_options o; (void)git_midx_writer_options_init(&o, version); break; }
    case 9: { git_odb_options o; (void)git_odb_options_init(&o, version); break; }
    case 10: { git_odb_backend_loose_options o; (void)git_odb_backend_loose_options_init(&o, version); break; }
    case 11: { git_odb_backend_pack_options o; (void)git_odb_backend_pack_options_init(&o, version); break; }
    case 12: { git_repository_new_options o; (void)git_repository_new_options_init(&o, version); break; }
    }
    git_libgit2_shutdown();
    return 0;
}
