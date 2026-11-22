/* Commit 1fe360b6103d53d374e0abbcf6c7b2dff51ae944
 * Reference: tests/unit/unittest_lz4frame.c decompress_blockExceedsContentSize; lib/lz4frame.c LZ4F_decodeBlock/LZ4F_decompress contentSize checks
 * Symbolic domain: 24 symbolic block bytes; blk_len 1..24; declared contentSize 0..40; compressed/uncompressed flag; linked/independent mode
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
    unsigned char payload[24];
    unsigned char frame[96];
    unsigned char decoded[256];
    unsigned blk_len, declared_size;
    unsigned char is_raw, linked;
    klee_make_symbolic(payload, sizeof(payload), "block_payload");
    klee_make_symbolic(&blk_len, sizeof(blk_len), "blk_len");
    klee_make_symbolic(&declared_size, sizeof(declared_size), "declared_size");
    klee_make_symbolic(&is_raw, 1, "is_uncompressed");
    klee_make_symbolic(&linked, 1, "linked");
    klee_assume(blk_len >= 1);
    klee_assume(blk_len <= sizeof(payload));
    klee_assume(declared_size <= 40);
    klee_assume(is_raw <= 1);
    klee_assume(linked <= 1);

    LZ4F_cctx *cctx = NULL;
    if (LZ4F_isError(LZ4F_createCompressionContext(&cctx, LZ4F_VERSION))) return 0;
    LZ4F_preferences_t prefs = LZ4F_INIT_PREFERENCES;
    prefs.frameInfo.contentSize = declared_size;
    prefs.frameInfo.blockMode = linked ? LZ4F_blockLinked : LZ4F_blockIndependent;
    size_t pos = LZ4F_compressBegin(cctx, frame, sizeof(frame), &prefs);
    LZ4F_freeCompressionContext(cctx);
    if (LZ4F_isError(pos)) return 0;

    uint32_t bh = (uint32_t)blk_len | (is_raw ? 0x80000000U : 0U);
    write_le32(frame + pos, bh);
    pos += 4;
    memcpy(frame + pos, payload, blk_len);
    pos += blk_len;
    write_le32(frame + pos, 0);
    pos += 4;

    LZ4F_dctx *dctx = NULL;
    if (LZ4F_isError(LZ4F_createDecompressionContext(&dctx, LZ4F_VERSION))) return 0;
    size_t src_sz = pos, dst_sz = sizeof(decoded);
    (void)LZ4F_decompress(dctx, decoded, &dst_sz, frame, &src_sz, NULL);
    LZ4F_freeDecompressionContext(dctx);
    return 0;
}
