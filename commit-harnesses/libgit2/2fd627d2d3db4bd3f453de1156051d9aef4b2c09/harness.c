/* Commit 2fd627d2d3db4bd3f453de1156051d9aef4b2c09
 * Reference: tests/libgit2/threads/basic.c; src/util/runtime.c init_common with 0..2 subsystems and failing/passing callbacks
 * Symbolic domain: symbolic subsystem count 0..2, callback failure bitmask 0..3, and repeated init toggle
 */
#include <klee/klee.h>
#include <stddef.h>
#include "runtime.h"

static int ok_subsys(void) { return 0; }
static int fail_subsys(void) { return -1; }

int main(void) {
    unsigned char cnt, fail_mask, extra_init;
    klee_make_symbolic(&cnt, 1, "subsys_count");
    klee_make_symbolic(&fail_mask, 1, "fail_mask");
    klee_make_symbolic(&extra_init, 1, "extra_init");
    klee_assume(cnt <= 2);
    klee_assume(fail_mask <= 3);
    klee_assume(extra_init <= 1);

    git_runtime_init_fn fns[2];
    fns[0] = (fail_mask & 1) ? fail_subsys : ok_subsys;
    fns[1] = (fail_mask & 2) ? fail_subsys : ok_subsys;

    int r1 = git_runtime_init(fns, cnt);
    int r2 = -1;
    if (r1 >= 0 && extra_init) {
        r2 = git_runtime_init(fns, cnt);
    }
    if (r2 >= 0) (void)git_runtime_shutdown();
    if (r1 >= 0) (void)git_runtime_shutdown();
    return 0;
}
