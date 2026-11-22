/* Commit 0504eb4b3387c018c1be41dea482fecf3fe48dc7
 * Reference: tests/unit/unittest_lz4frame.c compressFrame_referenceEmptyFrame & partial LZ4F_flush; lib/lz4frame.c LZ4F_copyPending
 * Symbolic domain: 6 payload patterns; len in {0,4,16,32,64}; NULL-input toggle; flush_cap 0..32; compressFrame vs streaming flush; blockMode & checksum
 */
#define LZ4F_STATIC_LINKING_ONLY
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"
#include "lz4frame.h"

int main(void) {
    unsigned char input[64];
    unsigned char dst[256];
    unsigned flush_cap;
    unsigned char len_sel, pattern_sel, use_null, api_mode, linked, cnt_crc;
    klee_make_symbolic(&len_sel, 1, "len_sel");
    klee_make_symbolic(&pattern_sel, 1, "pattern_sel");
    klee_make_symbolic(&flush_cap, sizeof(flush_cap), "flush_cap");
    klee_make_symbolic(&use_null, 1, "use_null");
    klee_make_symbolic(&api_mode, 1, "api_mode");
    klee_make_symbolic(&linked, 1, "linked");
    klee_make_symbolic(&cnt_crc, 1, "cnt_crc");
    klee_assume(len_sel <= 4);
    klee_assume(pattern_sel <= 5);
    klee_assume(flush_cap <= 32);
    klee_assume(use_null <= 1);
    klee_assume(api_mode <= 1);
    klee_assume(linked <= 1);
    klee_assume(cnt_crc <= 1);

    size_t len = len_sel == 0 ? 0 : len_sel == 1 ? 4 : len_sel == 2 ? 16 : len_sel == 3 ? 32 : 64;
    for (size_t i = 0; i < sizeof(input); ++i) {
        if (pattern_sel == 0) input[i] = 0;
        else if (pattern_sel == 1) input[i] = 'a';
        else if (pattern_sel == 2) input[i] = (unsigned char)('a' + (i & 1));
        else if (pattern_sel == 3) input[i] = (unsigned char)('a' + (i & 7));
        else if (pattern_sel == 4) input[i] = (unsigned char)((i * 37 + 11) & 0xFF);
        else input[i] = (unsigned char)(i < 16 ? 'z' : (unsigned char)(i * 29));
    }

    LZ4F_preferences_t prefs = LZ4F_INIT_PREFERENCES;
    prefs.frameInfo.blockMode = linked ? LZ4F_blockLinked : LZ4F_blockIndependent;
    prefs.frameInfo.contentChecksumFlag = cnt_crc ? LZ4F_contentChecksumEnabled : LZ4F_noContentChecksum;

    if (api_mode == 0) {
        const void *src = (len == 0 && use_null) ? NULL : (const void *)input;
        (void)LZ4F_compressFrame(dst, sizeof(dst), src, len, &prefs);
    } else {
        LZ4F_cctx *cctx = NULL;
        if (LZ4F_isError(LZ4F_createCompressionContext(&cctx, LZ4F_VERSION))) return 0;
        size_t r = LZ4F_compressBegin(cctx, dst, sizeof(dst), &prefs);
        if (!LZ4F_isError(r)) {
            (void)LZ4F_compressUpdate(cctx, dst, sizeof(dst), input, len, NULL);
            /* Small flush_cap triggers partial flush leaving pending bytes in cctx->pending */
            (void)LZ4F_flush(cctx, dst, flush_cap, NULL);
            (void)LZ4F_flush(cctx, dst, sizeof(dst), NULL);
            (void)LZ4F_compressEnd(cctx, dst, sizeof(dst), NULL);
        }
        LZ4F_freeCompressionContext(cctx);
    }
    return 0;
}
