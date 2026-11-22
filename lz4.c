#include <klee/klee.h>
#include <string.h>
#include "lz4.h"
#include "lz4hc.h"
#include "lz4frame.h"

int main(void)
{
    char data[16] = "baseline-data";
    char encoded[128] = {0};
    char decoded[64] = {0};
    unsigned char selector;
    klee_make_symbolic(&selector, sizeof(selector), "scenario");
    klee_assume(selector < 3);
    if (selector == 1)
        memcpy(data, "abababababababab", sizeof(data));
    else if (selector == 2)
        memcpy(data, "aaaaaaaaaaaaaaaa", sizeof(data));

#if WORKLOAD == 1
    LZ4_stream_t *stream = LZ4_createStream();
    if (!stream)
        return 0;
    int size = LZ4_compress_fast_continue(stream, data, encoded, sizeof(data), sizeof(encoded), 1);
    if (selector == 1)
        LZ4_resetStream_fast(stream);
    if (selector == 2)
        size = LZ4_compress_fast_continue(stream, data, encoded, sizeof(data), sizeof(encoded), 1);
    if (size > 0)
        (void)LZ4_decompress_safe(encoded, decoded, size, sizeof(decoded));
    LZ4_freeStream(stream);
#elif WORKLOAD == 2
    LZ4F_preferences_t preferences = {0};
    preferences.frameInfo.contentSize = sizeof(data);
    preferences.frameInfo.blockMode = selector == 0 ? LZ4F_blockLinked : LZ4F_blockIndependent;
    size_t size = LZ4F_compressFrame(encoded, sizeof(encoded), data, sizeof(data), &preferences);
    if (LZ4F_isError(size))
        return 0;
    LZ4F_dctx *context = NULL;
    if (LZ4F_isError(LZ4F_createDecompressionContext(&context, LZ4F_VERSION)))
        return 0;
    size_t input_size = selector == 2 ? size / 2 : size;
    size_t output_size = sizeof(decoded);
    size_t result = LZ4F_decompress(context, decoded, &output_size, encoded, &input_size, NULL);
    if (selector == 2 && !LZ4F_isError(result)) {
        size_t remaining = size - input_size;
        size_t capacity = sizeof(decoded) - output_size;
        (void)LZ4F_decompress(context, decoded + output_size, &capacity,
                              encoded + input_size, &remaining, NULL);
    }
    LZ4F_freeDecompressionContext(context);
#elif WORKLOAD == 3
    LZ4_streamHC_t *stream = LZ4_createStreamHC();
    if (!stream)
        return 0;
    LZ4_resetStreamHC(stream, selector == 0 ? 3 : 9);
    (void)LZ4_compress_HC_continue(stream, data, encoded, sizeof(data),
                                  selector == 2 ? 1 : sizeof(encoded));
    (void)LZ4_compress_HC_continue(stream, data, encoded, sizeof(data), sizeof(encoded));
    LZ4_freeStreamHC(stream);
#endif
    return 0;
}
