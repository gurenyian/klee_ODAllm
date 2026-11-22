#include <klee/klee.h>
#include <zlib.h>

int main(void)
{
    unsigned char data[8] = {1, 2, 3, 4, 5, 6, 7, 8};
    unsigned char output[256] = {0};
    unsigned char selector;
    klee_make_symbolic(&selector, sizeof(selector), "scenario");
    klee_assume(selector < 3);
#if WORKLOAD != 2
    unsigned char payload[2];
    klee_make_symbolic(payload, sizeof(payload), "payload");
    data[0] = payload[0];
    data[1] = payload[1];
#else
    if (selector == 1) {
        data[0] = 'a';
        data[1] = 'a';
    } else if (selector == 2) {
        data[0] = 'a';
        data[1] = 'b';
    }
#endif

#if WORKLOAD == 1
    volatile uLong checksum = crc32(selector, data, sizeof(data));
    (void)checksum;
#elif WORKLOAD == 2
    z_stream stream = {0};
    if (deflateInit(&stream, selector == 0 ? 0 : 1) != Z_OK)
        return 0;
    stream.next_out = output;
    stream.avail_out = sizeof(output);
    if (selector == 1)
        (void)deflatePrime(&stream, 1, data[0]);
    if (selector != 0)
        (void)deflateSetDictionary(&stream, data, sizeof(data));
    stream.next_in = data;
    stream.avail_in = sizeof(data);
    (void)deflate(&stream, Z_NO_FLUSH);
    if (selector == 1)
        (void)deflateResetKeep(&stream);
    if (selector == 2)
        (void)deflateReset(&stream);
    (void)deflate(&stream, Z_FINISH);
    z_stream copy = {0};
    if (deflateCopy(&copy, &stream) == Z_OK)
        deflateEnd(&copy);
    deflateEnd(&stream);
#elif WORKLOAD == 3
    unsigned char stored[] = {1, 2, 0, 253, 255, 1, 2};
    stored[5] = data[0];
    stored[6] = data[1];
    z_stream stream = {0};
    if (inflateInit2(&stream, -15) != Z_OK)
        return 0;
    if (selector == 1) {
        (void)inflatePrime(&stream, 3, stored[0]);
        stored[0] >>= 3;
    } else if (selector == 2) {
        (void)inflateSetDictionary(&stream, data, sizeof(data));
    }
    stream.next_in = stored;
    stream.avail_in = sizeof(stored);
    stream.next_out = output;
    stream.avail_out = sizeof(output);
    (void)inflate(&stream, Z_FINISH);
    if (selector == 2)
        (void)inflateSync(&stream);
    (void)inflateReset(&stream);
    inflateEnd(&stream);
#endif
    return 0;
}
