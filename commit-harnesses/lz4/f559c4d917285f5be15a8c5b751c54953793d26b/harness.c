/* Commit f559c4d917285f5be15a8c5b751c54953793d26b
 * Reference: tests/unit/unittest_lz4frame.c decompress_skipChecksums/decompress_resetAfterError; lib/lz4frame.c LZ4F_decompress nextSrcSizeHint
 * Symbolic domain: 16 symbolic block bytes + 20 raw header bytes; standard/skippable/raw frames; checksums, bad block size, alloc failure 0..3, split, dst_cap
 */
#define LZ4F_STATIC_LINKING_ONLY
#include <klee/klee.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "lz4.h"
#include "lz4frame.h"

static unsigned g_alloc_fail_at = 0;
static unsigned g_alloc_count = 0;

static void *test_alloc(void *opaque, size_t size) {
    (void)opaque;
    g_alloc_count++;
    if (g_alloc_fail_at && g_alloc_count == g_alloc_fail_at) return NULL;
    return malloc(size);
}

static void *test_calloc(void *opaque, size_t size) {
    (void)opaque;
    g_alloc_count++;
    if (g_alloc_fail_at && g_alloc_count == g_alloc_fail_at) return NULL;
    return calloc(1, size);
}

static void test_free(void *opaque, void *address) {
    (void)opaque;
    free(address);
}

static void write_le32(unsigned char *p, uint32_t v) {
    p[0] = (unsigned char)(v & 0xFF);
    p[1] = (unsigned char)((v >> 8) & 0xFF);
    p[2] = (unsigned char)((v >> 16) & 0xFF);
    p[3] = (unsigned char)((v >> 24) & 0xFF);
}

int main(void) {
    unsigned char payload[16];
    unsigned char raw_hdr[20];
    unsigned char frame[128];
    unsigned char small_dst[64];
    unsigned blk_len, split, dst_cap, content_size;
    unsigned char kind, is_raw, blk_crc, cnt_crc, bad_blk_sz, corrupt_crc, fail_alloc, big_dst;

    klee_make_symbolic(payload, sizeof(payload), "payload");
    klee_make_symbolic(raw_hdr, sizeof(raw_hdr), "raw_hdr");
    klee_make_symbolic(&blk_len, sizeof(blk_len), "blk_len");
    klee_make_symbolic(&split, sizeof(split), "split");
    klee_make_symbolic(&dst_cap, sizeof(dst_cap), "dst_cap");
    klee_make_symbolic(&content_size, sizeof(content_size), "content_size");
    klee_make_symbolic(&kind, 1, "frame_kind");
    klee_make_symbolic(&is_raw, 1, "is_uncompressed");
    klee_make_symbolic(&blk_crc, 1, "block_checksum");
    klee_make_symbolic(&cnt_crc, 1, "content_checksum");
    klee_make_symbolic(&bad_blk_sz, 1, "bad_block_size");
    klee_make_symbolic(&corrupt_crc, 1, "corrupt_crc");
    klee_make_symbolic(&fail_alloc, 1, "fail_alloc");
    klee_make_symbolic(&big_dst, 1, "big_dst");

    klee_assume(blk_len >= 1); klee_assume(blk_len <= sizeof(payload));
    klee_assume(dst_cap <= sizeof(small_dst));
    klee_assume(content_size <= 24);
    klee_assume(kind <= 2);
    klee_assume(is_raw <= 1);
    klee_assume(blk_crc <= 1);
    klee_assume(cnt_crc <= 1);
    klee_assume(bad_blk_sz <= 1);
    klee_assume(corrupt_crc <= 1);
    klee_assume(fail_alloc <= 3);
    klee_assume(big_dst <= 1);

    size_t frame_len = 0;
    if (kind == 0) {
        LZ4F_cctx *cctx = NULL;
        if (LZ4F_isError(LZ4F_createCompressionContext(&cctx, LZ4F_VERSION))) return 0;
        LZ4F_preferences_t prefs = LZ4F_INIT_PREFERENCES;
        prefs.frameInfo.blockSizeID = LZ4F_max64KB;
        prefs.frameInfo.blockChecksumFlag = blk_crc ? LZ4F_blockChecksumEnabled : LZ4F_noBlockChecksum;
        prefs.frameInfo.contentChecksumFlag = cnt_crc ? LZ4F_contentChecksumEnabled : LZ4F_noContentChecksum;
        prefs.frameInfo.contentSize = content_size;
        size_t pos = LZ4F_compressBegin(cctx, frame, sizeof(frame), &prefs);
        LZ4F_freeCompressionContext(cctx);
        if (LZ4F_isError(pos)) return 0;
        uint32_t bh = bad_blk_sz ? 0x00020000U : ((uint32_t)blk_len | (is_raw ? 0x80000000U : 0U));
        write_le32(frame + pos, bh);
        pos += 4;
        memcpy(frame + pos, payload, blk_len);
        pos += blk_len;
        if (blk_crc) {
            write_le32(frame + pos, corrupt_crc ? 0xDEADBEEFU : 0x00000000U);
            pos += 4;
        }
        write_le32(frame + pos, 0);
        pos += 4;
        if (cnt_crc) {
            write_le32(frame + pos, corrupt_crc ? 0x12345678U : 0x00000000U);
            pos += 4;
        }
        frame_len = pos;
    } else if (kind == 1) {
        /* Skippable frame */
        write_le32(frame, 0x184D2A50U);
        write_le32(frame + 4, (uint32_t)blk_len);
        memcpy(frame + 8, payload, blk_len);
        frame_len = 8 + blk_len;
    } else {
        /* Raw symbolic bytes for header decoding error paths */
        memcpy(frame, raw_hdr, sizeof(raw_hdr));
        frame_len = sizeof(raw_hdr);
    }

    klee_assume(split <= frame_len);

    g_alloc_count = 0;
    g_alloc_fail_at = fail_alloc;
    LZ4F_CustomMem cmem = { test_alloc, test_calloc, test_free, NULL };
    LZ4F_dctx *dctx = LZ4F_createDecompressionContext_advanced(cmem, LZ4F_VERSION);
    if (!dctx) return 0;

    unsigned char *dst_buf = small_dst;
    size_t eff_dst_cap = dst_cap;
    unsigned char *heap_dst = NULL;
    if (big_dst) {
        heap_dst = (unsigned char *)malloc(65536 + 64);
        if (!heap_dst) { LZ4F_freeDecompressionContext(dctx); return 0; }
        dst_buf = heap_dst;
        eff_dst_cap = 65536 + 64;
    }

    size_t s1 = split, d1 = eff_dst_cap;
    size_t r = LZ4F_decompress(dctx, dst_buf, &d1, frame, &s1, NULL);
    if (!LZ4F_isError(r) && r != 0 && s1 <= frame_len) {
        size_t s2 = frame_len - s1;
        size_t d2 = eff_dst_cap;
        (void)LZ4F_decompress(dctx, dst_buf, &d2, frame + s1, &s2, NULL);
    }

    free(heap_dst);
    LZ4F_freeDecompressionContext(dctx);
    return 0;
}
