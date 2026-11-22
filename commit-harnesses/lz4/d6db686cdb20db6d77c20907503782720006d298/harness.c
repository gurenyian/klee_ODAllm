/* Commit d6db686cdb20db6d77c20907503782720006d298
 * Reference: tests/unit/unittest_lz4frame.c compressBegin_usingDict_linkedBlocks; lib/lz4frame.c raw dict copy into tmpBuff (>64KB & <=64KB)
 * Symbolic domain: use_dict toggle; dict sizes {0,32,1024,65536,65600}; linked/independent; autoFlush 0..1; levels 0/1/3; 4 payload kinds; split {0,16,32,64}
 */
#define LZ4F_STATIC_LINKING_ONLY
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"
#include "lz4frame.h"

int main(void) {
    unsigned char src[64];
    unsigned char dst[256];
    unsigned char use_dict, dict_sel, linked, auto_flush, level_sel, src_kind, split_sel;

    klee_make_symbolic(&use_dict, 1, "use_dict");
    klee_make_symbolic(&dict_sel, 1, "dict_sel");
    klee_make_symbolic(&linked, 1, "linked");
    klee_make_symbolic(&auto_flush, 1, "auto_flush");
    klee_make_symbolic(&level_sel, 1, "level_sel");
    klee_make_symbolic(&src_kind, 1, "src_kind");
    klee_make_symbolic(&split_sel, 1, "split_sel");

    klee_assume(use_dict <= 1);
    klee_assume(dict_sel <= 4);
    klee_assume(linked <= 1);
    klee_assume(auto_flush <= 1);
    klee_assume(level_sel <= 2);
    klee_assume(src_kind <= 3);
    klee_assume(split_sel <= 3);

    size_t total_dict = 0;
    if (dict_sel == 0) total_dict = 0;
    else if (dict_sel == 1) total_dict = 32;
    else if (dict_sel == 2) total_dict = 1024;
    else if (dict_sel == 3) total_dict = 65536;
    else total_dict = 65600;

    size_t split = 0;
    if (split_sel == 0) split = 0;
    else if (split_sel == 1) split = 16;
    else if (split_sel == 2) split = 32;
    else split = 64;

    int level = 0;
    if (level_sel == 0) level = 0;
    else if (level_sel == 1) level = 1;
    else level = 3;

    unsigned char *dict = (unsigned char *)malloc(65600);
    if (!dict) return 0;
    for (size_t i = 0; i < 65600; ++i)
        dict[i] = (unsigned char)(((i * 131U) + 17U) ^ (i >> 5));

    for (size_t i = 0; i < sizeof(src); ++i) {
        if (src_kind == 0) src[i] = 0;
        else if (src_kind == 1) src[i] = dict[65600 - 64 + i];
        else if (src_kind == 2) src[i] = (i < 32) ? 'a' : dict[65600 - 32 + (i - 32)];
        else src[i] = (unsigned char)((i * 53U + 7U) & 0xFF);
    }

    LZ4F_cctx *cctx = NULL;
    if (LZ4F_isError(LZ4F_createCompressionContext(&cctx, LZ4F_VERSION))) {
        free(dict);
        return 0;
    }
    LZ4F_preferences_t prefs = LZ4F_INIT_PREFERENCES;
    if (linked) prefs.frameInfo.blockMode = LZ4F_blockLinked;
    else prefs.frameInfo.blockMode = LZ4F_blockIndependent;
    prefs.autoFlush = auto_flush;
    prefs.compressionLevel = level;

    const void *dptr = NULL;
    size_t dlen = 0;
    if (use_dict) {
        dptr = dict;
        dlen = total_dict;
    }
    size_t r = LZ4F_compressBegin_usingDict(cctx, dst, sizeof(dst), dptr, dlen, &prefs);
    if (!LZ4F_isError(r)) {
        (void)LZ4F_compressUpdate(cctx, dst, sizeof(dst), src, split, NULL);
        (void)LZ4F_flush(cctx, dst, sizeof(dst), NULL);
        (void)LZ4F_compressUpdate(cctx, dst, sizeof(dst), src + split, sizeof(src) - split, NULL);
        (void)LZ4F_compressEnd(cctx, dst, sizeof(dst), NULL);
    }

    LZ4F_freeCompressionContext(cctx);
    free(dict);
    return 0;
}
