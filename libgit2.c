#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <string.h>

#if WORKLOAD == 2
static int see_file(const git_diff_delta *delta, float progress, void *payload)
{
    (void)delta;
    *(float *)payload = progress;
    return 0;
}
#endif

int main(void)
{
    unsigned char selector;
    klee_make_symbolic(&selector, sizeof(selector), "scenario");
    klee_assume(selector < 3);
    if (git_libgit2_init() < 0)
        return 2;

#if WORKLOAD == 1
    const char *values[] = {"12k", "-17", "no"};
    int64_t integer;
    int boolean;
    (void)git_config_parse_int64(&integer, values[selector]);
    (void)git_config_parse_bool(&boolean, values[selector]);
#elif WORKLOAD == 2
    const char *next = selector == 0 ? "alpha\n" : "beta\n";
    git_patch *patch = NULL;
    git_buf buffer = GIT_BUF_INIT;
    git_diff *diff = NULL;
    if (!git_patch_from_buffers(&patch, "alpha\n", 6, "sample",
                                next, strlen(next), "sample", NULL)) {
        if (!git_patch_to_buf(&buffer, patch) && buffer.size > 0 &&
            !git_diff_from_buffer(&diff, buffer.ptr, buffer.size)) {
            float progress = 0;
            (void)git_diff_foreach(diff, see_file, NULL, NULL, NULL, &progress);
        }
    }
    if (selector == 2) {
        const char empty[] = "diff --git a/sample b/sample\nnew file mode 100644\n"
                             "index 0000000..e69de29\n";
        git_diff *empty_diff = NULL;
        if (!git_diff_from_buffer(&empty_diff, empty, sizeof(empty) - 1))
            git_diff_free(empty_diff);
    }
    git_diff_free(diff);
    git_buf_dispose(&buffer);
    git_patch_free(patch);
#elif WORKLOAD == 3
    const char *data = selector == 0 ? "alpha" : "beta";
    git_oid oid;
    if (!git_odb_hash(&oid, data, strlen(data), GIT_OBJECT_BLOB))
        (void)git_oid_is_zero(&oid);
#elif WORKLOAD == 4
    const char *data = selector == 0 ? "alpha" : "beta";
    git_oid oid;
    git_object_id_options options = GIT_OBJECT_ID_OPTIONS_INIT;
    options.object_type = GIT_OBJECT_BLOB;
    options.oid_type = GIT_OID_SHA1;
    (void)git_object_id_from_buffer(&oid, data, strlen(data), &options);
#elif WORKLOAD == 5
    ssize_t used = 0, maximum = 0;
    (void)git_libgit2_opts(GIT_OPT_GET_CACHED_MEMORY, &used, &maximum);
#elif WORKLOAD == 6
    size_t size = 0;
    (void)git_libgit2_opts(GIT_OPT_SET_PACK_MAX_OBJECT_SIZE, (size_t)(1024 + selector));
    (void)git_libgit2_opts(GIT_OPT_GET_PACK_MAX_OBJECT_SIZE, &size);
#elif WORKLOAD == 7
    git_commit_create_options options;
    (void)git_commit_create_options_init(&options, GIT_COMMIT_CREATE_OPTIONS_VERSION);
#elif WORKLOAD == 8
    if (selector == 0 && git_libgit2_init() >= 0)
        git_libgit2_shutdown();
#elif WORKLOAD == 9
    git_merge_file_input base = GIT_MERGE_FILE_INPUT_INIT;
    git_merge_file_input ours = GIT_MERGE_FILE_INPUT_INIT;
    git_merge_file_input theirs = GIT_MERGE_FILE_INPUT_INIT;
    git_merge_file_result result = {0};
    base.ptr = "alpha\n";
    ours.ptr = selector == 0 ? "alpha\n" : "beta\n";
    theirs.ptr = selector == 2 ? "gamma\n" : "alpha\n";
    base.size = strlen(base.ptr);
    ours.size = strlen(ours.ptr);
    theirs.size = strlen(theirs.ptr);
    if (!git_merge_file(&result, &base, &ours, &theirs, NULL))
        git_merge_file_result_free(&result);
#elif WORKLOAD == 10
    git_oid oid;
    const char *text = selector == 0 ? "0000000000000000000000000000000000000000" :
                                      "0123456789abcdef0123456789abcdef01234567";
    if (!git_oid_fromstr(&oid, text))
        (void)git_oid_is_zero(&oid);
#endif
    git_libgit2_shutdown();
    return 0;
}
