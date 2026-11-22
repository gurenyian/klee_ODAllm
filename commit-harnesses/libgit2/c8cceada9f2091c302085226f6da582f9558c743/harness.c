/* Commit c8cceada9f2091c302085226f6da582f9558c743
 * Reference: tests/util/sha1.c; src/util/hash/sha1dc/sha1.c SHA1DCUpdate 64-byte block loop with unaligned buffers
 * Symbolic domain: alignment offset 0..7; length buckets 0..63, 64..119, 120..192 (reaching while(len>=64) after git header); 4 object types; 8 payload patterns
 */
#include <git2.h>
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

int main(void) {
    unsigned char data[200];
    unsigned offset, len;
    unsigned char type_sel, pattern_sel, len_bucket;
    klee_make_symbolic(&offset, sizeof(offset), "offset");
    klee_make_symbolic(&len, sizeof(len), "len");
    klee_make_symbolic(&type_sel, 1, "type_sel");
    klee_make_symbolic(&pattern_sel, 1, "pattern_sel");
    klee_make_symbolic(&len_bucket, 1, "len_bucket");
    klee_assume(offset <= 7);
    klee_assume(type_sel <= 3);
    klee_assume(pattern_sel <= 7);
    klee_assume(len_bucket <= 2);
    if (len_bucket == 0) {
        klee_assume(len <= 63);
    } else if (len_bucket == 1) {
        klee_assume(len >= 64);
        klee_assume(len <= 119);
    } else {
        klee_assume(len >= 120);
        klee_assume(len <= 192);
    }

    for (size_t i = 0; i < sizeof(data); ++i) {
        if (pattern_sel == 0) data[i] = 0;
        else if (pattern_sel == 1) data[i] = 0xFF;
        else if (pattern_sel == 2) data[i] = (unsigned char)i;
        else if (pattern_sel == 3) data[i] = (unsigned char)(i ^ 0x5A);
        else if (pattern_sel == 4) data[i] = (unsigned char)('a' + (i % 26));
        else if (pattern_sel == 5) data[i] = (unsigned char)((i * 37 + 13) & 0xFF);
        else if (pattern_sel == 6) data[i] = (unsigned char)(i & 1 ? 0xAA : 0x55);
        else data[i] = (unsigned char)((255 - i) & 0xFF);
    }

    if (git_libgit2_init() < 0) return 0;
    git_object_t types[4] = {GIT_OBJECT_BLOB, GIT_OBJECT_TREE, GIT_OBJECT_COMMIT, GIT_OBJECT_TAG};
    git_oid oid;
    if (!git_odb_hash(&oid, data + offset, len, types[type_sel])) {
        (void)git_oid_is_zero(&oid);
    }
    git_libgit2_shutdown();
    return 0;
}
