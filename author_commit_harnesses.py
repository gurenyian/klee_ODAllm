"""Generate reviewed, commit-specific KLEE harnesses and manifest for all 30 primary commits."""
import json
import textwrap
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE / 'commit-harnesses'
SOURCE_MANIFEST = Path('/mnt/d/klee-work/baseline-data/formal-02/manifest.json')
TARGET_MANIFEST = Path('/mnt/d/klee-work/baseline-data/commit-harnesses-manifest.json')

INTERNAL_HEADER_SHAS = {
    'dec22ac01ad9620c96b7b9ac3ef636ea46d43bed',
    '2fd627d2d3db4bd3f453de1156051d9aef4b2c09',
    '034fb30783d3e4290e7e94e04d2585b3aad3fa95',
}

EMITTED = {}


def emit(project, prefix, code, basis, inputs):
    matches = list((ROOT / project).glob(prefix + '*'))
    if len(matches) != 1:
        raise RuntimeError(f'Expected 1 match for {project}/{prefix}, got {matches}')
    folder = matches[0]
    context = json.loads((folder / 'context.json').read_text(encoding='utf-8'))
    sha = context['sha']
    header = (
        '/* Commit ' + sha + '\n'
        ' * Reference: ' + basis + '\n'
        ' * Symbolic domain: ' + inputs + '\n'
        ' */\n'
    )
    harness_path = folder / 'harness.c'
    harness_path.write_text(header + textwrap.dedent(code).lstrip(), encoding='utf-8')
    context.update(reference=basis, symbolic_domain=inputs)
    (folder / 'context.json').write_text(json.dumps(context, indent=2) + '\n', encoding='utf-8')
    EMITTED[(project, sha)] = {
        'harness': str(harness_path),
        'reference': basis,
        'symbolic_domain': inputs,
        'internal_headers': sha in INTERNAL_HEADER_SHAS,
    }


# ============================================================================
# ZLIB (10 commits)
# ============================================================================
Z = '#include <klee/klee.h>\n#include <zlib.h>\n#include <string.h>\n'

emit('zlib', 'b41f738', Z + r"""
int main(void) {
    unsigned char input[128];
    unsigned length, offset;
    unsigned long initial;
    klee_make_symbolic(input, sizeof(input), "crc_bytes");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&offset, sizeof(offset), "alignment");
    klee_make_symbolic(&initial, sizeof(initial), "initial_crc");
    klee_assume(length <= 120);
    klee_assume(offset <= 7);
    volatile uLong result = crc32(initial, input + offset, length);
    (void)result;
    return 0;
}
""", 'test/example.c test_flush and CRC API; crc32.c crc32_z braid threshold',
     '128 symbolic bytes; length 0..120; alignment 0..7; arbitrary unsigned long initial CRC')

emit('zlib', '2022b9d', Z + r"""
int main(void) {
    unsigned char input[32], output[256];
    unsigned length, capacity;
    int level;
    klee_make_symbolic(input, sizeof(input), "input");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_assume(length <= sizeof(input));
    klee_assume(capacity >= 1);
    klee_assume(capacity <= sizeof(output));
    klee_assume(level >= 0);
    klee_assume(level <= 2);
    z_stream s = {0};
    if (deflateInit2(&s, level, Z_DEFLATED, 9, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = length;
    s.next_out = output; s.avail_out = capacity;
    (void)deflate(&s, Z_NO_FLUSH);
    (void)deflateResetKeep(&s);
    s.next_in = input; s.avail_in = length;
    s.next_out = output; s.avail_out = sizeof(output);
    (void)deflate(&s, Z_FINISH);
    deflateEnd(&s);
    return 0;
}
""", 'test/example.c test_flush; deflate.c deflateResetKeep level-zero matches',
     '32 symbolic bytes; length 0..32; capacity 1..256; compression level 0..2; windowBits=9 memLevel=1')

emit('zlib', '2fd31f0', Z + r"""
int main(void) {
    unsigned char header[8], out[512], dictionary[32768];
    unsigned length;
    unsigned char wbits_sel, recovery;
    klee_make_symbolic(header, sizeof(header), "header");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&wbits_sel, 1, "wbits_sel");
    klee_make_symbolic(&recovery, 1, "recovery");
    klee_assume(length >= 2);
    klee_assume(length <= sizeof(header));
    klee_assume(wbits_sel <= 3);
    klee_assume(recovery <= 1);
    int wbits = wbits_sel == 0 ? 0 : wbits_sel == 1 ? 9 : wbits_sel == 2 ? 12 : 15;
    z_stream s = {0};
    if (inflateInit2(&s, wbits) != Z_OK) return 0;
    s.next_in = header; s.avail_in = length;
    s.next_out = out; s.avail_out = sizeof(out);
    (void)inflate(&s, Z_NO_FLUSH);
    if (recovery) (void)inflateSync(&s);
    (void)inflateReset(&s);
    unsigned size = 0;
    (void)inflateGetDictionary(&s, dictionary, &size);
    inflateEnd(&s);
    return 0;
}
""", 'test/infcover.c cover_wrap bad zlib window and set-window-from-header cases',
     '8 symbolic header bytes; length 2..8; wbits in {0,9,12,15}; symbolic inflateSync toggle; 32KiB dictionary buffer')

emit('zlib', '1e4178b', Z + r"""
int main(void) {
    unsigned char input[48], output[256];
    unsigned split, capacity;
    int level, flush;
    klee_make_symbolic(input, sizeof(input), "data");
    klee_make_symbolic(&split, sizeof(split), "split");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_make_symbolic(&flush, sizeof(flush), "flush");
    klee_assume(split <= sizeof(input));
    klee_assume(capacity >= 1);
    klee_assume(capacity <= sizeof(output));
    klee_assume(level >= 0);
    klee_assume(level <= 2);
    klee_assume(flush == Z_NO_FLUSH || flush == Z_SYNC_FLUSH);
    z_stream s = {0};
    if (deflateInit2(&s, level, Z_DEFLATED, 9, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = split;
    s.next_out = output; s.avail_out = capacity;
    (void)deflate(&s, flush);
    (void)deflateResetKeep(&s);
    s.next_in = input + split; s.avail_in = sizeof(input) - split;
    s.next_out = output; s.avail_out = sizeof(output);
    (void)deflate(&s, Z_FINISH);
    deflateEnd(&s);
    return 0;
}
""", 'test/example.c test_flush/test_large_deflate; deflate.c unfinished stream reset',
     '48 symbolic bytes; split 0..48; capacity 1..256; level 0..2; NO_FLUSH or SYNC_FLUSH; windowBits=9 memLevel=1')

emit('zlib', 'aaa772c', Z + r"""
int main(void) {
    unsigned char input[24], dictionary[32], output[256];
    unsigned dictionary_length, input_length, out_cap;
    unsigned char timing, wrapper, level;
    klee_make_symbolic(input, sizeof(input), "input");
    klee_make_symbolic(dictionary, sizeof(dictionary), "dictionary");
    klee_make_symbolic(&dictionary_length, sizeof(dictionary_length), "dictionary_length");
    klee_make_symbolic(&input_length, sizeof(input_length), "input_length");
    klee_make_symbolic(&out_cap, sizeof(out_cap), "out_cap");
    klee_make_symbolic(&timing, sizeof(timing), "dictionary_timing");
    klee_make_symbolic(&wrapper, sizeof(wrapper), "wrapper");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_assume(dictionary_length <= sizeof(dictionary));
    klee_assume(input_length <= sizeof(input));
    klee_assume(out_cap >= 1);
    klee_assume(out_cap <= sizeof(output));
    klee_assume(timing <= 2);
    klee_assume(wrapper <= 2);
    klee_assume(level <= 1);
    z_stream s = {0};
    int bits = wrapper == 0 ? -9 : wrapper == 1 ? 9 : 25;
    if (deflateInit2(&s, level, Z_DEFLATED, bits, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = input_length;
    s.next_out = output; s.avail_out = out_cap;
    if (timing != 0) (void)deflate(&s, timing == 1 ? Z_NO_FLUSH : Z_SYNC_FLUSH);
    (void)deflateSetDictionary(&s, dictionary, dictionary_length);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)deflate(&s, Z_FINISH);
    deflateEnd(&s);
    return 0;
}
""", 'test/example.c test_dict_deflate; deflateSetDictionary wrapper and mid-stream rejection',
     '24 input and 32 dictionary symbolic bytes; lengths 0..24/0..32; out_cap 1..256; wrappers -9/9/25; memLevel=1; level 0..1; 3 timings')

emit('zlib', '066e0b6', Z + r"""
int main(void) {
    unsigned char input[16], output[128], dictionary[16];
    unsigned length, split;
    klee_make_symbolic(input, sizeof(input), "zlib_stream");
    klee_make_symbolic(dictionary, sizeof(dictionary), "dictionary");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&split, sizeof(split), "split");
    klee_assume(length >= 2);
    klee_assume(length <= sizeof(input));
    klee_assume(split >= 1);
    klee_assume(split <= length);
    z_stream s = {0};
    if (inflateInit(&s) != Z_OK) return 0;
    s.next_in = input; s.avail_in = split;
    s.next_out = output; s.avail_out = sizeof(output);
    int result = inflate(&s, Z_NO_FLUSH);
    if (result != Z_NEED_DICT && split < length) {
        s.next_in = input + split; s.avail_in = length - split;
        result = inflate(&s, Z_NO_FLUSH);
    }
    if (result == Z_NEED_DICT) {
        volatile unsigned long consumed = s.total_in;
        (void)consumed;
        (void)inflateSetDictionary(&s, dictionary, sizeof(dictionary));
    }
    inflateEnd(&s);
    return 0;
}
""", 'test/infcover.c cover_wrap need-dictionary; inflate Z_NEED_DICT total_in accounting',
     '16 completely symbolic stream bytes and 16 symbolic dictionary bytes; length 2..16; split 1..length')

emit('zlib', '12d7b90', Z + r"""
int main(void) {
    unsigned char input[16], output[64];
    unsigned capacity, extra_calls;
    unsigned char prefill;
    int bits, value;
    klee_make_symbolic(input, sizeof(input), "input");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&prefill, sizeof(prefill), "prefill");
    klee_make_symbolic(&extra_calls, sizeof(extra_calls), "extra_calls");
    klee_make_symbolic(&bits, sizeof(bits), "prime_bits");
    klee_make_symbolic(&value, sizeof(value), "prime_value");
    klee_assume(capacity <= sizeof(output));
    klee_assume(prefill <= 1);
    klee_assume(extra_calls >= 1);
    klee_assume(extra_calls <= 6);
    klee_assume(bits >= -1);
    klee_assume(bits <= 17);
    z_stream s = {0};
    if (deflateInit2(&s, 0, Z_DEFLATED, -9, 1, Z_DEFAULT_STRATEGY) != Z_OK) return 0;
    s.next_in = input; s.avail_in = sizeof(input);
    s.next_out = output; s.avail_out = capacity;
    (void)deflate(&s, Z_SYNC_FLUSH);
    if (prefill) {
        for (unsigned i = 0; i < 252; ++i) {
            if (deflatePrime(&s, 16, 0x5555) != Z_OK) break;
        }
    }
    for (unsigned i = 0; i < extra_calls; ++i) {
        if (deflatePrime(&s, bits, value) != Z_OK) break;
    }
    unsigned pending;
    int buffered;
    (void)deflatePending(&s, &pending, &buffered);
    deflateEnd(&s);
    return 0;
}
""", 'test/example.c deflatePrime raw-stream usage; deflate.c pending buffer memLevel=1 capacity check',
     '16 symbolic bytes; output capacity 0..64; prefill toggle; 1..6 extra deflatePrime calls; prime bits -1..17 and arbitrary value')

emit('zlib', 'e7bb978', Z + r"""
int main(void) {
    unsigned char input[24], output[512];
    unsigned length, capacity;
    int bits, value;
    klee_make_symbolic(input, sizeof(input), "raw_deflate");
    klee_make_symbolic(&length, sizeof(length), "length");
    klee_make_symbolic(&capacity, sizeof(capacity), "capacity");
    klee_make_symbolic(&bits, sizeof(bits), "prime_bits");
    klee_make_symbolic(&value, sizeof(value), "prime_value");
    klee_assume(length >= 1);
    klee_assume(length <= sizeof(input));
    klee_assume(capacity >= 64);
    klee_assume(capacity <= sizeof(output));
    klee_assume(bits >= 0);
    klee_assume(bits <= 16);
    z_stream s = {0};
    if (inflateInit2(&s, -15) != Z_OK) return 0;
    (void)inflatePrime(&s, bits, value);
    s.next_in = input; s.avail_in = length;
    s.next_out = output; s.avail_out = capacity;
    (void)inflate(&s, Z_NO_FLUSH);
    (void)inflate(&s, Z_FINISH);
    inflateEnd(&s);
    return 0;
}
""", 'test/infcover.c cover_support prime and cover_inflate fixed-block cases; inflate LEN fast-path guard',
     '24 symbolic compressed bytes; length 1..24; capacity 64..512; prime bits 0..16 and arbitrary value')

emit('zlib', '40e399f', Z + r"""
int main(void) {
    unsigned char first[8], second[16], sync_buf[6], output[512];
    unsigned char wrapper, validate, seen_header, use_marker;
    klee_make_symbolic(first, sizeof(first), "before_sync");
    klee_make_symbolic(second, sizeof(second), "after_reset");
    klee_make_symbolic(sync_buf, sizeof(sync_buf), "sync_bytes");
    klee_make_symbolic(&wrapper, 1, "wrapper");
    klee_make_symbolic(&validate, 1, "validate");
    klee_make_symbolic(&seen_header, 1, "seen_header");
    klee_make_symbolic(&use_marker, 1, "use_marker");
    klee_assume(wrapper <= 3);
    klee_assume(validate <= 1);
    klee_assume(seen_header <= 1);
    klee_assume(use_marker <= 1);
    int wbits = wrapper == 0 ? -15 : wrapper == 1 ? 0 : wrapper == 2 ? 31 : 47;
    z_stream s = {0};
    if (inflateInit2(&s, wbits) != Z_OK) return 0;
    if (seen_header) {
        if (wrapper == 1 || wrapper == 3) {
            first[0] = 0x78; first[1] = 0x9c;
        }
        s.next_in = first; s.avail_in = sizeof(first);
        s.next_out = output; s.avail_out = sizeof(output);
        (void)inflate(&s, Z_NO_FLUSH);
    }
    if (use_marker) {
        unsigned char marker[] = {0, 0, 255, 255};
        s.next_in = marker; s.avail_in = sizeof(marker);
    } else {
        s.next_in = sync_buf; s.avail_in = sizeof(sync_buf);
    }
    (void)inflateSync(&s);
    (void)inflateValidate(&s, validate);
    (void)inflateReset(&s);
    s.next_in = second; s.avail_in = sizeof(second);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)inflate(&s, Z_FINISH);
    inflateEnd(&s);
    return 0;
}
""", 'test/infcover.c cover_wrap inflateSync marker, inflateValidate, and gzip/zlib/raw wrap cases',
     '8 pre-sync, 6 sync, and 16 post-reset symbolic bytes; wrappers -15/0/31/47; validate, seen_header, use_marker booleans')

emit('zlib', 'c042415', Z + r"""
int main(void) {
    unsigned char body[12], output[512], dictionary[64];
    unsigned char exponent, second_exponent, mode, set_dict;
    klee_make_symbolic(body, sizeof(body), "body");
    klee_make_symbolic(dictionary, sizeof(dictionary), "dictionary");
    klee_make_symbolic(&exponent, 1, "first_window");
    klee_make_symbolic(&second_exponent, 1, "second_window");
    klee_make_symbolic(&mode, 1, "init_mode");
    klee_make_symbolic(&set_dict, 1, "set_dict");
    klee_assume(exponent <= 7);
    klee_assume(second_exponent <= 7);
    klee_assume(mode <= 2);
    klee_assume(set_dict <= 1);
    unsigned char first[14], second[14];
    memcpy(first + 2, body, sizeof(body));
    memcpy(second + 2, body, sizeof(body));
    first[0] = (unsigned char)((exponent << 4) | 8);
    first[1] = (unsigned char)((31 - (((unsigned)first[0] << 8) % 31)) % 31);
    second[0] = (unsigned char)((second_exponent << 4) | 8);
    second[1] = (unsigned char)((31 - (((unsigned)second[0] << 8) % 31)) % 31);
    z_stream s = {0};
    int wbits = mode == 0 ? 0 : mode == 1 ? 32 : 15;
    if (inflateInit2(&s, wbits) != Z_OK) return 0;
    s.next_in = first; s.avail_in = sizeof(first);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)inflate(&s, Z_NO_FLUSH);
    if (set_dict) (void)inflateSetDictionary(&s, dictionary, sizeof(dictionary));
    (void)inflateReset(&s);
    s.next_in = second; s.avail_in = sizeof(second);
    s.next_out = output; s.avail_out = sizeof(output);
    (void)inflate(&s, Z_FINISH);
    inflateEnd(&s);
    return 0;
}
""", 'test/infcover.c cover_wrap set-window-from-header and cover_support inflateReset',
     '12 symbolic payload and 64 symbolic dictionary bytes; symbolic window exponents 0..7; init wbits 0/32/15; set_dict toggle')


# ============================================================================
# LZ4 (10 commits)
# ============================================================================
L4 = '#include <klee/klee.h>\n#include <stdint.h>\n#include <stdlib.h>\n#include <string.h>\n#include "lz4.h"\n'
L4HC = L4 + '#include "lz4hc.h"\n'
L4F = '#define LZ4F_STATIC_LINKING_ONLY\n' + L4 + '#include "lz4frame.h"\n'

emit('lz4', '421e5d7', L4 + r"""
int main(void) {
    char dict[96];
    char compressed[32];
    char dst[256];
    int dict_size, src_size, dst_cap;
    klee_make_symbolic(dict, sizeof(dict), "dict");
    klee_make_symbolic(compressed, sizeof(compressed), "compressed");
    klee_make_symbolic(&dict_size, sizeof(dict_size), "dict_size");
    klee_make_symbolic(&src_size, sizeof(src_size), "src_size");
    klee_make_symbolic(&dst_cap, sizeof(dst_cap), "dst_cap");
    klee_assume(dict_size >= 1);
    klee_assume(dict_size <= (int)sizeof(dict));
    klee_assume(src_size >= 1);
    klee_assume(src_size <= (int)sizeof(compressed));
    klee_assume(dst_cap >= 64);
    klee_assume(dst_cap <= (int)sizeof(dst));
    volatile int r = LZ4_decompress_safe_usingDict(compressed, dst, src_size, dst_cap, dict, dict_size);
    (void)r;
    return 0;
}
""", 'tests/unit/unittest_lz4.c dictionary decompression; lib/lz4.c LZ4_wildCopy16 extDict fast loop',
     '96 symbolic dict bytes; 32 symbolic compressed block bytes; dict_size 1..96; src_size 1..32; dst_cap 64..256')

emit('lz4', '1fe360b', L4F + r"""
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
""", 'tests/unit/unittest_lz4frame.c decompress_blockExceedsContentSize; lib/lz4frame.c LZ4F_decodeBlock/LZ4F_decompress contentSize checks',
     '24 symbolic block bytes; blk_len 1..24; declared contentSize 0..40; compressed/uncompressed flag; linked/independent mode')

LZ4F_DECOMPRESS_STAGES_HARNESS = L4F + r"""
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
"""

emit('lz4', 'f559c4d', LZ4F_DECOMPRESS_STAGES_HARNESS,
     'tests/unit/unittest_lz4frame.c decompress_skipChecksums/decompress_resetAfterError; lib/lz4frame.c LZ4F_decompress nextSrcSizeHint',
     '16 symbolic block bytes + 20 raw header bytes; standard/skippable/raw frames; checksums, bad block size, alloc failure 0..3, split, dst_cap')

emit('lz4', '10bfee1', LZ4F_DECOMPRESS_STAGES_HARNESS,
     'tests/unit/unittest_lz4frame.c decompress_skipChecksums progress reporting on errors; lib/lz4frame.c LZ4F_decompress',
     '16 symbolic block bytes + 20 raw header bytes; standard/skippable/raw frames; checksums, bad block size, alloc failure 0..3, split, dst_cap')

emit('lz4', 'f14626e', L4HC + r"""
int main(void) {
    LZ4_streamHC_t state;
    unsigned char garbage, pattern_sel;
    int level, len, dst_cap;
    char input[64];
    char output[128];
    klee_make_symbolic(&garbage, 1, "garbage_byte");
    klee_make_symbolic(&pattern_sel, 1, "pattern_sel");
    klee_make_symbolic(&level, sizeof(level), "level");
    klee_make_symbolic(&len, sizeof(len), "len");
    klee_make_symbolic(&dst_cap, sizeof(dst_cap), "dst_cap");
    klee_assume(pattern_sel <= 7);
    klee_assume(level >= -1);
    klee_assume(level <= 12);
    klee_assume(len >= 0);
    klee_assume(len <= (int)sizeof(input));
    klee_assume(dst_cap >= 0);
    klee_assume(dst_cap <= (int)sizeof(output));
    for (size_t i = 0; i < sizeof(input); ++i) {
        if (pattern_sel == 0) input[i] = 0;
        else if (pattern_sel == 1) input[i] = 'a';
        else if (pattern_sel == 2) input[i] = (char)('a' + (i & 1));
        else if (pattern_sel == 3) input[i] = (char)('a' + (i & 3));
        else if (pattern_sel == 4) input[i] = (char)((i * 37 + 11) & 0xFF);
        else if (pattern_sel == 5) input[i] = (char)(i < 32 ? ('A' + (i & 7)) : ('A' + ((i - 32) & 7)));
        else if (pattern_sel == 6) input[i] = (char)((i * i + 3) & 0x7F);
        else input[i] = (char)(i < 16 ? 'x' : (char)(i * 19));
    }
    memset(&state, garbage, sizeof(state));
    LZ4_resetStreamHC(&state, level);
    (void)LZ4_compress_HC_continue(&state, input, output, len, dst_cap);
    return 0;
}
""", 'tests/unit/unittest_lz4hc.c compress_HC_extendedState; lib/lz4hc.c LZ4_resetStreamHC on garbage state',
     'symbolic garbage fill byte 0..255; level -1..12; 8 payload patterns; len 0..64; dst_cap 0..128')

emit('lz4', '9f7a162', '#define LZ4_STATIC_LINKING_ONLY\n' + L4 + r"""
static void fill_noise(char *buf, size_t n, uint32_t seed) {
    uint32_t s = seed;
    for (size_t i = 0; i < n; ++i) {
        s = s * 1664525U + 1013904223U;
        buf[i] = (char)(s >> 24);
    }
}

int main(void) {
    /* Small blocks (< 1KB) reusing a used LZ4_stream_t table, modeled on
     * tests/unit/unittest_lz4.c compress_fast_extState_fastReset_usedState. */
    char src1[256], src2[256], dict[64], dst[384];
    unsigned char variant, accel, reuse_state, use_dict, len_sel;

    klee_make_symbolic(&variant, 1, "variant");
    klee_make_symbolic(&accel, 1, "accel");
    klee_make_symbolic(&reuse_state, 1, "reuse_state");
    klee_make_symbolic(&use_dict, 1, "use_dict");
    klee_make_symbolic(&len_sel, 1, "len_sel");
    klee_assume(variant <= 5);
    klee_assume(accel >= 1); klee_assume(accel <= 4);
    klee_assume(reuse_state <= 1);
    klee_assume(use_dict <= 1);
    klee_assume(len_sel <= 3);

    int len2 = 256;
    if (len_sel == 0) len2 = 64;
    else if (len_sel == 1) len2 = 128;
    else if (len_sel == 2) len2 = 192;
    else len2 = 256;

    int a = 1;
    if (accel == 1) a = 1;
    else if (accel == 2) a = 2;
    else if (accel == 3) a = 3;
    else a = 4;
    fill_noise(src1, sizeof(src1), 0x12345678U);
    fill_noise(src2, sizeof(src2), 0x87654321U);
    fill_noise(dict, sizeof(dict), 0xCAFEBABEU);

    if (variant == 0) {
        /* Exact unittest_lz4.c compress_fast_extState_fastReset_usedState layout */
        const char *p = src2 + 1;
        const char *m = src2 + 80;
        memcpy(src2 + 40, p, 4);
        src2[44] = (char)(p[4] ^ 1);
        src2[92] = (char)(p[0] ^ 1);
        memcpy(src2 + 150, m, 12);
        src2[149] = (char)(src2[79] ^ 1);
        memcpy(src2 + 162, p, 16);
        src2[0] = (char)(m[11] ^ 1);
    } else if (variant == 1) {
        /* Repeated match inside current block so prevIndex >= startIndex */
        memcpy(src2 + 32, src2 + 8, 12);
        memcpy(src2 + 44, src2 + 20, 12);
        memcpy(src2 + 80, src2 + 32, 24);
    } else if (variant == 2) {
        /* Periodic repeats triggering multiple _resume candidates */
        for (size_t i = 0; i < sizeof(src2); ++i) src2[i] = (char)('A' + (i % 7));
    } else if (variant == 3) {
        /* Matches referencing dict prefix when use_dict=1 */
        memcpy(src2 + 16, dict + 8, 16);
        memcpy(src2 + 40, dict + 24, 16);
        memcpy(src2 + 72, src2 + 16, 16);
    } else if (variant == 4) {
        /* Highly compressible run */
        memset(src2, 'z', sizeof(src2));
        src2[17] = 'a'; src2[49] = 'b';
    } else {
        /* Same buffer as src1 so used table has stale matches */
        memcpy(src2, src1, sizeof(src2));
        memcpy(src2 + 60, src2 + 10, 16);
    }

    LZ4_stream_t *state = LZ4_createStream();
    if (!state) return 0;
    if (use_dict) {
        LZ4_loadDict(state, dict, (int)sizeof(dict));
        (void)LZ4_compress_fast_continue(state, src2, dst, len2, (int)sizeof(dst), a);
    } else {
        if (reuse_state) {
            (void)LZ4_compress_fast_extState_fastReset(state, src1, dst, 256, (int)sizeof(dst), a);
        }
        (void)LZ4_compress_fast_extState_fastReset(state, src2, dst, len2, (int)sizeof(dst), a);
    }
    LZ4_freeStream(state);
    return 0;
}
""", 'tests/unit/unittest_lz4.c compress_fast_extState_fastReset_usedState; lib/lz4.c usedTable stale-entry handling',
     '6 block match layouts; accel 1..4; len2 in {64,128,192,256}; fresh vs used state; noDict vs extDict mode')

emit('lz4', '0504eb4', L4F + r"""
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
""", 'tests/unit/unittest_lz4frame.c compressFrame_referenceEmptyFrame & partial LZ4F_flush; lib/lz4frame.c LZ4F_copyPending',
     '6 payload patterns; len in {0,4,16,32,64}; NULL-input toggle; flush_cap 0..32; compressFrame vs streaming flush; blockMode & checksum')

emit('lz4', 'd6db686', L4F + r"""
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
""", 'tests/unit/unittest_lz4frame.c compressBegin_usingDict_linkedBlocks; lib/lz4frame.c raw dict copy into tmpBuff (>64KB & <=64KB)',
     'use_dict toggle; dict sizes {0,32,1024,65536,65600}; linked/independent; autoFlush 0..1; levels 0/1/3; 4 payload kinds; split {0,16,32,64}')

emit('lz4', 'b67d3f5', L4 + r"""
int main(void) {
    char compressed[32];
    char dst[160];
    int src_size, dst_cap, target;
    unsigned char partial;
    klee_make_symbolic(compressed, sizeof(compressed), "compressed");
    klee_make_symbolic(&src_size, sizeof(src_size), "src_size");
    klee_make_symbolic(&dst_cap, sizeof(dst_cap), "dst_cap");
    klee_make_symbolic(&target, sizeof(target), "target");
    klee_make_symbolic(&partial, 1, "partial");
    klee_assume(src_size >= 0);
    klee_assume(src_size <= (int)sizeof(compressed));
    klee_assume(dst_cap >= 0);
    klee_assume(dst_cap <= (int)sizeof(dst));
    klee_assume(target >= 0);
    klee_assume(target <= dst_cap);
    klee_assume(partial <= 1);
    volatile int r;
    if (partial) {
        r = LZ4_decompress_safe_partial(compressed, dst, src_size, target, dst_cap);
    } else {
        r = LZ4_decompress_safe(compressed, dst, src_size, dst_cap);
    }
    (void)r;
    return 0;
}
""", 'tests/unit/unittest_lz4.c decompress_safe_errorCodes; lib/lz4.c distinct -1/-2/-3 decompression error codes',
     '32 symbolic compressed bytes; src_size 0..32; dst_cap 0..160; partial toggle with target 0..dst_cap')

emit('lz4', '8e3d272', L4F + r"""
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
""", 'tests/unit/unittest_lz4frame.c decompress_endMarkAfterLastBlock; lib/lz4frame.c LZ4F_endMarkFollows in copyDirect/getCBlock/flushOut',
     '16 payload + 32 dict + 8 trailing symbolic bytes; linked/independent; block checksum; raw/compressed; small vs 64KB+ dst; endMark vs trailing')


# ============================================================================
# LIBGIT2 (10 commits)
# ============================================================================
LG = '#include <git2.h>\n#include <klee/klee.h>\n#include <stdint.h>\n#include <stdlib.h>\n#include <string.h>\n'

emit('libgit2', 'a64f4f5', LG + r"""
int main(void) {
    unsigned char enable_cache, obj_sel;
    size_t max_storage, obj_limit;
    klee_make_symbolic(&enable_cache, 1, "enable_cache");
    klee_make_symbolic(&obj_sel, 1, "obj_sel");
    klee_make_symbolic(&max_storage, sizeof(max_storage), "max_storage");
    klee_make_symbolic(&obj_limit, sizeof(obj_limit), "obj_limit");
    klee_assume(enable_cache <= 1);
    klee_assume(obj_sel <= 3);
    klee_assume(max_storage <= 65536);
    klee_assume(obj_limit <= 4096);

    if (git_libgit2_init() < 0) return 0;
    git_object_t types[4] = {GIT_OBJECT_COMMIT, GIT_OBJECT_TREE, GIT_OBJECT_BLOB, GIT_OBJECT_TAG};
    (void)git_libgit2_opts(GIT_OPT_ENABLE_CACHING, (int)enable_cache);
    (void)git_libgit2_opts(GIT_OPT_SET_CACHE_MAX_SIZE, (ssize_t)max_storage);
    (void)git_libgit2_opts(GIT_OPT_SET_CACHE_OBJECT_LIMIT, types[obj_sel], obj_limit);
    ssize_t current = -1, allowed = -1;
    (void)git_libgit2_opts(GIT_OPT_GET_CACHED_MEMORY, &current, &allowed);
    git_libgit2_shutdown();
    return 0;
}
""", 'tests/libgit2/core/opts.c; src/libgit2/settings.c GIT_OPT_GET_CACHED_MEMORY atomic retrieval',
     'symbolic cache enable flag, object type, cache max_storage 0..65536, and object limit 0..4096')

emit('libgit2', 'c8ccead', LG + r"""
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
""", 'tests/util/sha1.c; src/util/hash/sha1dc/sha1.c SHA1DCUpdate 64-byte block loop with unaligned buffers',
     'alignment offset 0..7; length buckets 0..63, 64..119, 120..192 (reaching while(len>=64) after git header); 4 object types; 8 payload patterns')

emit('libgit2', '1e9bbdc', LG + r"""
int main(void) {
    char raw[24];
    char digits[16];
    unsigned len, ndigits;
    unsigned char mode, neg, suffix_sel, extra_char;
    klee_make_symbolic(raw, sizeof(raw), "raw_value");
    klee_make_symbolic(digits, sizeof(digits), "digits");
    klee_make_symbolic(&len, sizeof(len), "len");
    klee_make_symbolic(&ndigits, sizeof(ndigits), "ndigits");
    klee_make_symbolic(&mode, 1, "mode");
    klee_make_symbolic(&neg, 1, "neg");
    klee_make_symbolic(&suffix_sel, 1, "suffix_sel");
    klee_make_symbolic(&extra_char, 1, "extra_char");
    klee_assume(len <= 22);
    klee_assume(ndigits >= 1); klee_assume(ndigits <= 16);
    klee_assume(mode <= 1);
    klee_assume(neg <= 1);
    klee_assume(suffix_sel <= 7);
    klee_assume(extra_char <= 1);

    char buf[24];
    const char *input = raw;
    if (mode == 0) {
        raw[len] = '\0';
        input = raw;
    } else {
        size_t pos = 0;
        if (neg) buf[pos++] = '-';
        for (size_t i = 0; i < 16; ++i) {
            if (i < ndigits) {
                klee_assume(digits[i] >= '0');
                klee_assume(digits[i] <= '9');
                buf[pos++] = digits[i];
            }
        }
        static const char suffixes[8] = {'\0', 'k', 'K', 'm', 'M', 'g', 'G', 'x'};
        if (suffix_sel != 0) {
            buf[pos++] = suffixes[suffix_sel];
            if (extra_char) buf[pos++] = '!';
        }
        buf[pos] = '\0';
        input = buf;
    }

    if (git_libgit2_init() < 0) return 0;
    int64_t val = 0;
    int b = 0;
    (void)git_config_parse_int64(&val, input);
    (void)git_config_parse_bool(&b, input);
    git_libgit2_shutdown();
    return 0;
}
""", 'tests/libgit2/config/read.c test_config_read__number_suffix_overflow; src/libgit2/config.c git_config_parse_int64',
     'raw 23-byte symbolic string mode + structured symbolic signed 1..16-digit string with k/K/m/M/g/G suffixes')

emit('libgit2', 'b6f21a2', LG + r"""
struct print_ctx {
    int fail_at;
    int ret_val;
    int calls;
};

static int line_cb(const git_diff_delta *delta, const git_diff_hunk *hunk,
                   const git_diff_line *line, void *payload) {
    (void)delta; (void)hunk; (void)line;
    struct print_ctx *ctx = (struct print_ctx *)payload;
    if (ctx->calls++ == ctx->fail_at) return ctx->ret_val;
    return 0;
}

int main(void) {
    char old_buf[6], new_buf[6];
    unsigned old_len, new_len;
    int fail_at, ret_val;
    klee_make_symbolic(old_buf, sizeof(old_buf), "old_buf");
    klee_make_symbolic(new_buf, sizeof(new_buf), "new_buf");
    klee_make_symbolic(&old_len, sizeof(old_len), "old_len");
    klee_make_symbolic(&new_len, sizeof(new_len), "new_len");
    klee_make_symbolic(&fail_at, sizeof(fail_at), "fail_at");
    klee_make_symbolic(&ret_val, sizeof(ret_val), "ret_val");
    klee_assume(old_len <= sizeof(old_buf));
    klee_assume(new_len <= sizeof(new_buf));
    klee_assume(fail_at >= 0); klee_assume(fail_at <= 1);
    klee_assume(ret_val >= -1); klee_assume(ret_val <= 1);

    if (git_libgit2_init() < 0) return 0;
    git_patch *patch = NULL;
    if (!git_patch_from_buffers(&patch, old_buf, old_len, "a.txt",
                                new_buf, new_len, "a.txt", NULL)) {
        struct print_ctx ctx = { fail_at, ret_val, 0 };
        (void)git_patch_print(patch, line_cb, &ctx);
        git_patch_free(patch);
    }
    git_libgit2_shutdown();
    return 0;
}
""", 'tests/libgit2/diff/patch.c; src/libgit2/diff_print.c git_patch_print callback invocation and error return',
     '12-byte symbolic old/new buffers and lengths 0..12; symbolic callback return -1..1 at call index 0..3')

emit('libgit2', '07ef7ce', LG + r"""
struct cb_ctx {
    int fail_at;
    int ret_val;
    int calls;
    float last_progress;
};

static int file_cb(const git_diff_delta *delta, float progress, void *payload) {
    (void)delta;
    struct cb_ctx *ctx = (struct cb_ctx *)payload;
    ctx->last_progress = progress;
    if (ctx->calls++ == ctx->fail_at) return ctx->ret_val;
    return 0;
}

static int line_cb(const git_diff_delta *delta, const git_diff_hunk *hunk,
                   const git_diff_line *line, void *payload) {
    (void)delta; (void)hunk; (void)line;
    struct cb_ctx *ctx = (struct cb_ctx *)payload;
    if (ctx->calls++ == ctx->fail_at) return ctx->ret_val;
    return 0;
}

int main(void) {
    char old1[6], new1[6], old2[6], new2[6];
    unsigned len1, len2;
    int fail_at, ret_val;
    unsigned char pass_file_cb, multi_file;
    klee_make_symbolic(old1, sizeof(old1), "old1");
    klee_make_symbolic(new1, sizeof(new1), "new1");
    klee_make_symbolic(old2, sizeof(old2), "old2");
    klee_make_symbolic(new2, sizeof(new2), "new2");
    klee_make_symbolic(&len1, sizeof(len1), "len1");
    klee_make_symbolic(&len2, sizeof(len2), "len2");
    klee_make_symbolic(&fail_at, sizeof(fail_at), "fail_at");
    klee_make_symbolic(&ret_val, sizeof(ret_val), "ret_val");
    klee_make_symbolic(&pass_file_cb, 1, "pass_file_cb");
    klee_make_symbolic(&multi_file, 1, "multi_file");
    klee_assume(len1 <= sizeof(old1));
    klee_assume(len2 <= sizeof(old2));
    klee_assume(fail_at >= 0); klee_assume(fail_at <= 1);
    klee_assume(ret_val >= -1); klee_assume(ret_val <= 1);
    klee_assume(pass_file_cb <= 1);
    klee_assume(multi_file <= 1);

    if (git_libgit2_init() < 0) return 0;
    git_patch *p1 = NULL, *p2 = NULL;
    git_buf b1 = GIT_BUF_INIT, b2 = GIT_BUF_INIT;
    if (!git_patch_from_buffers(&p1, old1, len1, "a.txt", new1, len1, "a.txt", NULL)) {
        struct cb_ctx pctx = { fail_at, ret_val, 0, 0.0f };
        (void)git_patch_print(p1, line_cb, &pctx);
        (void)git_patch_to_buf(&b1, p1);
    }
    if (multi_file && !git_patch_from_buffers(&p2, old2, len2, "b.txt", new2, len2, "b.txt", NULL)) {
        (void)git_patch_to_buf(&b2, p2);
    }
    size_t total = b1.size + b2.size;
    if (total > 0) {
        char *combined = (char *)malloc(total + 1);
        if (combined) {
            if (b1.size) memcpy(combined, b1.ptr, b1.size);
            if (b2.size) memcpy(combined + b1.size, b2.ptr, b2.size);
            combined[total] = '\0';
            git_diff *diff = NULL;
            if (!git_diff_from_buffer(&diff, combined, total)) {
                struct cb_ctx dctx = { fail_at, ret_val, 0, 0.0f };
                (void)git_diff_foreach(diff, pass_file_cb ? file_cb : NULL, NULL, NULL, NULL, &dctx);
                git_diff_free(diff);
            }
            free(combined);
        }
    }
    git_buf_dispose(&b1);
    git_buf_dispose(&b2);
    git_patch_free(p1);
    git_patch_free(p2);
    git_libgit2_shutdown();
    return 0;
}
""", 'tests/libgit2/diff/diffiter.c iterate_files_progress; src/libgit2/diff.c, diff_print.c, patch.c progress & callbacks',
     'symbolic buffers for 1- or 2-file diffs; pass_file_cb toggle; symbolic callback return -1..1 at index 0..2')

emit('libgit2', '4c5a4c3', LG + r"""
static void append_str(char *dst, size_t cap, size_t *len, const char *s) {
    size_t n = strlen(s);
    if (*len + n < cap) {
        memcpy(dst + *len, s, n);
        *len += n;
        dst[*len] = '\0';
    }
}

int main(void) {
    char raw[96];
    char tail[16];
    unsigned raw_len, tail_len;
    unsigned char mode, has_mode, has_index, has_body, has_second, second_index;

    klee_make_symbolic(raw, sizeof(raw), "raw_patch");
    klee_make_symbolic(tail, sizeof(tail), "tail");
    klee_make_symbolic(&raw_len, sizeof(raw_len), "raw_len");
    klee_make_symbolic(&tail_len, sizeof(tail_len), "tail_len");
    klee_make_symbolic(&mode, 1, "mode");
    klee_make_symbolic(&has_mode, 1, "has_mode");
    klee_make_symbolic(&has_index, 1, "has_index");
    klee_make_symbolic(&has_body, 1, "has_body");
    klee_make_symbolic(&has_second, 1, "has_second");
    klee_make_symbolic(&second_index, 1, "second_index");

    klee_assume(raw_len <= sizeof(raw) - 1);
    klee_assume(tail_len <= sizeof(tail));
    klee_assume(mode <= 1);
    klee_assume(has_mode <= 1);
    klee_assume(has_index <= 1);
    klee_assume(has_body <= 1);
    klee_assume(has_second <= 1);
    klee_assume(second_index <= 1);
    raw[raw_len] = '\0';

    if (git_libgit2_init() < 0) return 0;
    char buf[384];
    const char *text = raw;
    size_t len = raw_len;
    if (mode == 1) {
        len = 0;
        buf[0] = '\0';
        append_str(buf, sizeof(buf), &len, "diff --git a/file b/file\n");
        if (has_mode) append_str(buf, sizeof(buf), &len, "new file mode 100644\n");
        if (has_index) append_str(buf, sizeof(buf), &len, "index 0000000..e69de29\n");
        if (has_body) append_str(buf, sizeof(buf), &len, "--- /dev/null\n+++ b/file\n@@ -0,0 +1 @@\n+x\n");
        if (has_second) {
            append_str(buf, sizeof(buf), &len, "diff --git a/other b/other\n");
            if (second_index) append_str(buf, sizeof(buf), &len, "new file mode 100644\nindex 0000000..e69de29\n");
        }
        if (tail_len > 0 && len + tail_len < sizeof(buf)) {
            memcpy(buf + len, tail, tail_len);
            len += tail_len;
            buf[len] = '\0';
        }
        text = buf;
    }
    git_patch *patch = NULL;
    if (!git_patch_from_buffer(&patch, text, len, NULL)) git_patch_free(patch);
    git_diff *diff = NULL;
    if (!git_diff_from_buffer(&diff, text, len)) git_diff_free(diff);
    git_libgit2_shutdown();
    return 0;
}
""", 'tests/libgit2/patch/parse.c issue_6778_added_empty_file/_multiple; src/libgit2/patch_parse.c STATE_INDEX transitions',
     'raw 95-byte symbolic patch mode + structured symbolic git header combinations with 16-byte symbolic tail')

emit('libgit2', 'dec22ac', LG + '#include "delta.h"\n#include "alloc.h"\n' + r"""
int main(void) {
    unsigned char base[16], delta[16];
    size_t base_len, delta_len, max_obj;
    klee_make_symbolic(base, sizeof(base), "base");
    klee_make_symbolic(delta, sizeof(delta), "delta");
    klee_make_symbolic(&base_len, sizeof(base_len), "base_len");
    klee_make_symbolic(&delta_len, sizeof(delta_len), "delta_len");
    klee_make_symbolic(&max_obj, sizeof(max_obj), "max_obj");
    klee_assume(base_len <= sizeof(base));
    klee_assume(delta_len <= sizeof(delta));
    klee_assume(max_obj <= 64);

    if (git_libgit2_init() < 0) return 0;
    size_t saved = 0, got = 0;
    (void)git_libgit2_opts(GIT_OPT_GET_PACK_MAX_OBJECT_SIZE, &saved);
    (void)git_libgit2_opts(GIT_OPT_SET_PACK_MAX_OBJECT_SIZE, max_obj);
    (void)git_libgit2_opts(GIT_OPT_GET_PACK_MAX_OBJECT_SIZE, &got);

    void *out = NULL;
    size_t out_len = 0;
    if (git_delta_apply(&out, &out_len, base, base_len, delta, delta_len) == 0 && out) {
        git__free(out);
    }

    (void)git_libgit2_opts(GIT_OPT_SET_PACK_MAX_OBJECT_SIZE, saved);
    git_libgit2_shutdown();
    return 0;
}
""", 'tests/libgit2/pack/limits.c & tests/libgit2/delta/apply.c; src/libgit2/settings.c & delta.c max object size limit',
     '16-byte symbolic base and delta buffers with lengths 0..16; symbolic GIT_OPT_SET_PACK_MAX_OBJECT_SIZE 0..64')

emit('libgit2', '8357107', LG + r"""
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
""", 'tests/libgit2/core/structinit.c; all 13 newly added *_options_init functions across 12 source files',
     'symbolic selector 0..12 over all 13 new *_options_init APIs with unconstrained unsigned int version')

emit('libgit2', '2fd627d', '#include <klee/klee.h>\n#include <stddef.h>\n#include "runtime.h"\n' + r"""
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
""", 'tests/libgit2/threads/basic.c; src/util/runtime.c init_common with 0..2 subsystems and failing/passing callbacks',
     'symbolic subsystem count 0..2, callback failure bitmask 0..3, and repeated init toggle')

emit('libgit2', '034fb30', '#include <klee/klee.h>\n#include <stddef.h>\n#include "runtime.h"\n' + r"""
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
""", 'tests/libgit2/threads/basic.c; src/util/runtime.c git_runtime_init refcount transitions and error handling',
     'symbolic subsystem count 0..2, first-subsystem failure flag 0..1, and 1..3 init/shutdown cycles')


def build_manifest():
    manifest = json.loads(SOURCE_MANIFEST.read_text(encoding='utf-8-sig'))
    for project, pdata in manifest['projects'].items():
        primary = []
        for case in pdata['cases']:
            if case.get('role') != 'primary':
                continue
            key = (project, case['sha'])
            if key not in EMITTED:
                raise RuntimeError(f'Missing harness for {key}')
            meta = EMITTED[key]
            updated = dict(case)
            updated['harness'] = meta['harness']
            updated['reference'] = meta['reference']
            updated['symbolic_domain'] = meta['symbolic_domain']
            if meta['internal_headers']:
                updated['internal_headers'] = True
            primary.append(updated)
        pdata['cases'] = primary
    TARGET_MANIFEST.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    print(f'Wrote {len(EMITTED)} harnesses and manifest {TARGET_MANIFEST}')


if __name__ == '__main__':
    build_manifest()
