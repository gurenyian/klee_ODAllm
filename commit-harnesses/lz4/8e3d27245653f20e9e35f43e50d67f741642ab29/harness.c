/* Commit 8e3d27245653f20e9e35f43e50d67f741642ab29
 * Reference: tests/unit/unittest_lz4frame.c decompress_endMarkAfterLastBlock; lib/lz4frame.c LZ4F_endMarkFollows in copyDirect/getCBlock/flushOut
 * Symbolic domain: 16 payload + 32 dict + 8 trailing symbolic bytes; linked/independent; block checksum; raw/compressed; small vs 64KB+ dst; endMark vs trailing
 */
#define LZ4F_STATIC_LINKING_ONLY
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"
#include "lz4frame.h"

static void write_le32(unsigned char *p, uint32_t v) {
    p[0] = (unsigned char)(v & 0xFF);
    p[1] = (unsigned char)((v >> 8) & 0xFF);
    p[2] = (unsigned char)((v >> 16) & 0xFF);
    p[3] = (unsigned char)((v >> 24) & 0xFF);
}

int main(void) {
    unsigned char payload[16], dict[32], trailing[8];
    unsigned char frame[96];
    unsigned blk_len, dict_len, trail_len, small_cap;
    unsigned char linked, blk_crc, is_raw, big_dst, has_endmark;

    klee_make_symbolic(payload, sizeof(payload), "payload");
    klee_make_symbolic(dict, sizeof(dict), "dict");
    klee_make_symbolic(trailing, sizeof(trailing), "trailing");
    klee_make_symbolic(&blk_len, sizeof(blk_len), "blk_len");
    klee_make_symbolic(&dict_len, sizeof(dict_len), "dict_len");
    klee_make_symbolic(&trail_len, sizeof(trail_len), "trail_len");
    klee_make_symbolic(&small_cap, sizeof(small_cap), "small_cap");
    klee_make_symbolic(&linked, 1, "linked");
    klee_make_symbolic(&blk_crc, 1, "blk_crc");
    klee_make_symbolic(&is_raw, 1, "is_raw");
    klee_make_symbolic(&big_dst, 1, "big_dst");
    klee_make_symbolic(&has_endmark, 1, "has_endmark");

    klee_assume(blk_len >= 1); klee_assume(blk_len <= sizeof(payload));
    klee_assume(dict_len <= sizeof(dict));
    klee_assume(trail_len <= sizeof(trailing));
    klee_assume(small_cap >= 1); klee_assume(small_cap <= 32);
    klee_assume(linked <= 1);
    klee_assume(blk_crc <= 1);
    klee_assume(is_raw <= 1);
    klee_assume(big_dst <= 1);
    klee_assume(has_endmark <= 1);

    LZ4F_cctx *cctx = NULL;
    if (LZ4F_isError(LZ4F_createCompressionContext(&cctx, LZ4F_VERSION))) return 0;
    LZ4F_preferences_t prefs = LZ4F_INIT_PREFERENCES;
    prefs.frameInfo.blockSizeID = LZ4F_max64KB;
    prefs.frameInfo.blockMode = linked ? LZ4F_blockLinked : LZ4F_blockIndependent;
    prefs.frameInfo.blockChecksumFlag = blk_crc ? LZ4F_blockChecksumEnabled : LZ4F_noBlockChecksum;
    size_t pos = LZ4F_compressBegin(cctx, frame, sizeof(frame), &prefs);
    LZ4F_freeCompressionContext(cctx);
    if (LZ4F_isError(pos)) return 0;

    uint32_t bh = (uint32_t)blk_len | (is_raw ? 0x80000000U : 0U);
    write_le32(frame + pos, bh);
    pos += 4;
    memcpy(frame + pos, payload, blk_len);
    pos += blk_len;
    if (blk_crc) {
        write_le32(frame + pos, 0);
        pos += 4;
    }
    if (has_endmark) {
        write_le32(frame + pos, 0);
        pos += 4;
    } else {
        memcpy(frame + pos, trailing, trail_len);
        pos += trail_len;
    }

    size_t dst_cap = big_dst ? (65536 + 64) : (size_t)small_cap;
    unsigned char *decoded = (unsigned char *)malloc(65536 + 64);
    if (!decoded) return 0;

    LZ4F_dctx *dctx = NULL;
    if (!LZ4F_isError(LZ4F_createDecompressionContext(&dctx, LZ4F_VERSION))) {
        LZ4F_decompressOptions_t dopt;
        memset(&dopt, 0, sizeof(dopt));
        dopt.skipChecksums = 1;
        size_t s = pos, d = dst_cap;
        (void)LZ4F_decompress_usingDict(dctx, decoded, &d, frame, &s, dict, dict_len, &dopt);
        LZ4F_freeDecompressionContext(dctx);
    }
    free(decoded);
    return 0;
}
