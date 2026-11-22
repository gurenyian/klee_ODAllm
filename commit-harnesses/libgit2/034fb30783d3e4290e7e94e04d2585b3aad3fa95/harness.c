/* Commit 034fb30783d3e4290e7e94e04d2585b3aad3fa95
 * Reference: tests/libgit2/threads/basic.c; src/util/runtime.c git_runtime_init refcount transitions and error handling
 * Symbolic domain: symbolic subsystem count 0..2, first-subsystem failure flag 0..1, and 1..3 init/shutdown cycles
 */
#include <klee/klee.h>
#include <stddef.h>
#include "runtime.h"

static int ok_subsys(void) { return 0; }
static int fail_subsys(void) { return -1; }

int main(void) {
    unsigned char cnt, fail_first, extra_calls;
    klee_make_symbolic(&cnt, 1, "subsys_count");
    klee_make_symbolic(&fail_first, 1, "fail_first");
    klee_make_symbolic(&extra_calls, 1, "extra_calls");
    klee_assume(cnt <= 2);
    klee_assume(fail_first <= 1);
    klee_assume(extra_calls <= 2);

    git_runtime_init_fn fns[2] = { fail_first ? fail_subsys : ok_subsys, ok_subsys };
    int initialized = 0;
    for (unsigned i = 0; i <= extra_calls; ++i) {
        if (git_runtime_init(fns, cnt) >= 0) initialized++;
    }
    while (initialized-- > 0) {
        (void)git_runtime_shutdown();
    }
    return 0;
}
