#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static unsigned visits[64];
static unsigned typed_requests[64];
static unsigned attempted[64];
static uint64_t masks[64];
static unsigned requests;
static unsigned program_attempted[64];
static unsigned program_lengths[64];
static uint64_t program_tokens[64][64];
static unsigned program_first[64];
static unsigned program_last[64];
static unsigned stub_attempted[64];
static unsigned stub_lengths[64];
static uint64_t stub_tokens[64][512];
static unsigned offline_captured[64];

static unsigned setting(const char *name, unsigned fallback, unsigned maximum)
{
    const char *value = getenv(name);
    if (!value || !*value)
        return fallback;
    char *end = NULL;
    unsigned long parsed = strtoul(value, &end, 10);
    return end != value && *end == '\0' && parsed <= maximum ? (unsigned)parsed : fallback;
}

static void trace(unsigned site, const char *decision)
{
    const char *path = getenv("ODA_ONLINE_TRACE");
    if (!path || !*path)
        return;
    FILE *stream = fopen(path, "a");
    if (!stream)
        return;
    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    fprintf(stream, "{\"time\":%.6f,\"pid\":%ld,\"site\":%u,\"visit\":%u,\"decision\":\"%s\"}\n",
            now.tv_sec + now.tv_nsec / 1e9, (long)getpid(), site, visits[site], decision);
    fclose(stream);
}

static void snapshot(unsigned site)
{
    const char *source = getenv("ODA_ONLINE_CONTEXT");
    const char *destination = getenv("ODA_ONLINE_CONTEXT_TRACE");
    if (!source || !destination)
        return;
    FILE *input = fopen(source, "r");
    FILE *output = fopen(destination, "a");
    if (input && output) {
        fprintf(output, "--- site=%u visit=%u ---\n", site, visits[site]);
        char buffer[4096];
        size_t length;
        while ((length = fread(buffer, 1, sizeof(buffer), input)) != 0)
            fwrite(buffer, 1, length, output);
        fputc('\n', output);
    }
    if (input)
        fclose(input);
    if (output)
        fclose(output);
}

static int offline_capture(unsigned site)
{
    const char *directory = getenv("ODA_OFFLINE_CAPTURE_DIR");
    const char *source = getenv("ODA_ONLINE_CONTEXT");
    if (!directory || !source || offline_captured[site])
        return 0;
    char path[4096], buffer[4096];
    int length = snprintf(path, sizeof(path), "%s/site-%u.txt", directory, site);
    if (length <= 0 || length >= (int)sizeof(path))
        return 0;
    FILE *input = fopen(source, "rb");
    FILE *output = input ? fopen(path, "wb") : NULL;
    if (!output) {
        if (input) fclose(input);
        return 0;
    }
    size_t count;
    int ok = 1;
    while ((count = fread(buffer, 1, sizeof(buffer), input)) != 0)
        if (fwrite(buffer, 1, count, output) != count) { ok = 0; break; }
    if (ferror(input)) ok = 0;
    if (fclose(output) != 0) ok = 0;
    fclose(input);
    if (!ok) { unlink(path); return 0; }
    offline_captured[site] = 1;
    return 1;
}

static uint64_t mask_for_site(unsigned site)
{
    unsigned count = setting("ODA_ONLINE_SITE_COUNT", 0, 64);
    if (site >= count)
        return UINT64_MAX;
    ++visits[site];
    snapshot(site);
    if (attempted[site]) {
        trace(site, "cached");
        return masks[site];
    }
    if (visits[site] < setting("ODA_ONLINE_MIN_HITS", 2, 64)) {
        trace(site, "observe");
        return UINT64_MAX;
    }
    if (requests >= setting("ODA_ONLINE_MAX_REQUESTS", 1, 64)) {
        trace(site, "budget_skip");
        return UINT64_MAX;
    }
    ++requests;
    attempted[site] = 1;
    masks[site] = UINT64_MAX;
    trace(site, "request");

    const char *script = getenv("ODA_ONLINE_REQUEST");
    const char *python = getenv("ODA_ONLINE_PYTHON");
    if (!script || !*script) {
        trace(site, "fallback");
        return masks[site];
    }
    if (!python || !*python)
        python = "python3";
    int channel[2];
    if (pipe(channel) != 0) {
        trace(site, "fallback");
        return masks[site];
    }
    pid_t child = fork();
    if (child == 0) {
        close(channel[0]);
        if (dup2(channel[1], STDOUT_FILENO) < 0)
            _exit(127);
        close(channel[1]);
        char argument[24];
        snprintf(argument, sizeof(argument), "%u", site);
        execlp(python, python, script, argument, (char *)NULL);
        _exit(127);
    }
    close(channel[1]);
    if (child < 0) {
        close(channel[0]);
        trace(site, "fallback");
        return masks[site];
    }
    struct pollfd ready = { .fd = channel[0], .events = POLLIN };
    int timeout = (int)setting("ODA_ONLINE_TIMEOUT_MS", 60000, 120000);
    int status = poll(&ready, 1, timeout);
    if (status > 0 && (ready.revents & POLLIN)) {
        char value[64];
        ssize_t length = read(channel[0], value, sizeof(value) - 1);
        if (length > 0) {
            value[length] = '\0';
            char *end = NULL;
            errno = 0;
            unsigned long long parsed = strtoull(value, &end, 10);
            if (!errno && end != value && (*end == '\n' || *end == '\0'))
                masks[site] = (uint64_t)parsed;
        }
    }
    close(channel[0]);
    if (status <= 0)
        kill(child, SIGKILL);
    waitpid(child, NULL, 0);
    trace(site, masks[site] == UINT64_MAX ? "fallback" : "adopted");
    return masks[site];
}

uint64_t oda_online_mask(unsigned site)
{
    return mask_for_site(site);
}

uint64_t oda_online_mask_state(unsigned site, unsigned input)
{
    (void)input;
    return mask_for_site(site);
}

uint64_t oda_online_program_state(unsigned site, unsigned input)
{
    (void)input;
    unsigned count = setting("ODA_ONLINE_SITE_COUNT", 0, 64);
    if (site >= count)
        return UINT64_MAX;
    ++visits[site];
    snapshot(site);
    if (program_attempted[site]) {
        trace(site, "cached");
        return program_lengths[site] ? ((uint64_t)program_last[site] << 32) | program_first[site] : UINT64_MAX;
    }
    if (visits[site] < setting("ODA_ONLINE_MIN_HITS", 2, 64)) {
        trace(site, "observe");
        return UINT64_MAX;
    }
    if (requests >= setting("ODA_ONLINE_MAX_REQUESTS", 1, 64)) {
        trace(site, "budget_skip");
        return UINT64_MAX;
    }
    ++requests;
    program_attempted[site] = 1;
    trace(site, "request");
    const char *script = getenv("ODA_ONLINE_REQUEST");
    const char *python = getenv("ODA_ONLINE_PYTHON");
    const char *directory = getenv("ODA_ONLINE_EVENT_DIR");
    if (!script || !directory) {
        trace(site, "fallback");
        return UINT64_MAX;
    }
    if (!python || !*python)
        python = "python3";
    int channel[2];
    if (pipe(channel) != 0) {
        trace(site, "fallback");
        return UINT64_MAX;
    }
    pid_t child = fork();
    if (child == 0) {
        close(channel[0]);
        if (dup2(channel[1], STDOUT_FILENO) < 0)
            _exit(127);
        close(channel[1]);
        char argument[24];
        snprintf(argument, sizeof(argument), "%u", site);
        execlp(python, python, script, argument, (char *)NULL);
        _exit(127);
    }
    close(channel[1]);
    if (child < 0) {
        close(channel[0]);
        trace(site, "fallback");
        return UINT64_MAX;
    }
    struct pollfd ready = { .fd = channel[0], .events = POLLIN };
    int status = poll(&ready, 1, (int)setting("ODA_ONLINE_TIMEOUT_MS", 60000, 120000));
    char result[8] = {0};
    if (status > 0 && (ready.revents & POLLIN))
        read(channel[0], result, sizeof(result) - 1);
    close(channel[0]);
    if (status <= 0)
        kill(child, SIGKILL);
    waitpid(child, NULL, 0);
    if (result[0] == '1') {
        char path[4096];
        int path_length = snprintf(path, sizeof(path), "%s/program-%u.txt", directory, site);
        if (path_length > 0 && path_length < (int)sizeof(path)) {
            FILE *stream = fopen(path, "r");
            if (stream) {
                unsigned first, last, length;
                if (fscanf(stream, "%u %u %u", &first, &last, &length) == 3 &&
                    first < last && last - first <= 4096 && length > 0 && length <= 64) {
                    unsigned index;
                    for (index = 0; index < length; ++index) {
                        unsigned long long token;
                        if (fscanf(stream, "%llu", &token) != 1)
                            break;
                        program_tokens[site][index] = (uint64_t)token;
                    }
                    if (index == length) {
                        program_first[site] = first;
                        program_last[site] = last;
                        program_lengths[site] = length;
                    }
                }
                fclose(stream);
            }
        }
    }
    trace(site, program_lengths[site] ? "adopted" : "fallback");
    return program_lengths[site] ? ((uint64_t)program_last[site] << 32) | program_first[site] : UINT64_MAX;
}

unsigned oda_online_program_length(unsigned site)
{
    return site < 64 ? program_lengths[site] : 0;
}

uint64_t oda_online_program_token(unsigned site, unsigned index)
{
    return site < 64 && index < program_lengths[site] ? program_tokens[site][index] : 0;
}

int oda_online_stub_state(unsigned site, unsigned input)
{
    (void)input;
    unsigned count = setting("ODA_ONLINE_SITE_COUNT", 0, 64);
    if (site >= count)
        return 0;
    ++visits[site];
    snapshot(site);
    if (stub_attempted[site]) {
        trace(site, "cached");
        return stub_lengths[site] != 0;
    }
    if (requests >= setting("ODA_ONLINE_MAX_REQUESTS", 1, 64)) {
        trace(site, "budget_skip");
        return 0;
    }
    ++requests;
    stub_attempted[site] = 1;
    trace(site, "request");
    const char *script = getenv("ODA_ONLINE_REQUEST");
    const char *python = getenv("ODA_ONLINE_PYTHON");
    const char *directory = getenv("ODA_ONLINE_EVENT_DIR");
    if (!script || !directory) {
        trace(site, "fallback");
        return 0;
    }
    if (!python || !*python)
        python = "python3";
    int channel[2];
    if (pipe(channel) != 0) {
        trace(site, "fallback");
        return 0;
    }
    pid_t child = fork();
    if (child == 0) {
        setpgid(0, 0);
        close(channel[0]);
        if (dup2(channel[1], STDOUT_FILENO) < 0)
            _exit(127);
        close(channel[1]);
        char argument[24];
        snprintf(argument, sizeof(argument), "%u", site);
        execlp(python, python, script, argument, (char *)NULL);
        _exit(127);
    }
    close(channel[1]);
    if (child < 0) {
        close(channel[0]);
        trace(site, "fallback");
        return 0;
    }
    setpgid(child, child);
    struct pollfd ready = { .fd = channel[0], .events = POLLIN };
    int status = poll(&ready, 1, (int)setting("ODA_ONLINE_TIMEOUT_MS", 60000, 120000));
    char result[8] = {0};
    if (status > 0 && (ready.revents & POLLIN))
        read(channel[0], result, sizeof(result) - 1);
    close(channel[0]);
    if (status <= 0)
        kill(-child, SIGKILL);
    waitpid(child, NULL, 0);
    if (result[0] == '1') {
        char path[4096];
        int path_length = snprintf(path, sizeof(path), "%s/stub-%u.txt", directory, site);
        if (path_length > 0 && path_length < (int)sizeof(path)) {
            FILE *stream = fopen(path, "r");
            if (stream) {
                unsigned length;
                if (fscanf(stream, "%u", &length) == 1 && length > 0 && length <= 512) {
                    unsigned index;
                    for (index = 0; index < length; ++index) {
                        unsigned long long value;
                        if (fscanf(stream, "%llu", &value) != 1)
                            break;
                        stub_tokens[site][index] = (uint64_t)value;
                    }
                    if (index == length)
                        stub_lengths[site] = length;
                }
                fclose(stream);
            }
        }
    }
    trace(site, stub_lengths[site] ? "adopted" : "fallback");
    return stub_lengths[site] != 0;
}

unsigned oda_online_typed_stub_state(unsigned site, const char *input,
                                      size_t input_length, int base)
{
    (void)input_length;
    (void)base;
    unsigned count = setting("ODA_ONLINE_SITE_COUNT", 0, 64);
    if (site >= count)
        return 0;
    ++visits[site];
    const char *context_path = getenv("ODA_ONLINE_CONTEXT");
    FILE *context = context_path ? fopen(context_path, "r") : NULL;
    unsigned long long exported = 0;
    int matched = context && fscanf(context, "export_sequence: %llu", &exported) == 1 &&
                  exported == (uint64_t)(uintptr_t)input;
    if (context)
        fclose(context);
    if (!matched) {
        trace(site, "stale_context");
        return 0;
    }
    snapshot(site);
    if (getenv("ODA_OFFLINE_CAPTURE_DIR")) {
        if (requests >= setting("ODA_ONLINE_MAX_REQUESTS", 4, 64)) {
            trace(site, "budget_skip");
            return 0;
        }
        int captured = offline_capture(site);
        if (captured) ++requests;
        trace(site, captured ? "offline_capture" : "offline_capture_skip");
        return 0;
    }
    const char *prepared = getenv("ODA_OFFLINE_PREPARED_DIR");
    if (prepared) {
        char path[4096];
        int length = snprintf(path, sizeof(path), "%s/stub-%u.bc", prepared, site);
        FILE *stream = length > 0 && length < (int)sizeof(path) ? fopen(path, "rb") : NULL;
        int available = stream && fgetc(stream) != EOF;
        if (stream) fclose(stream);
        trace(site, available ? "offline_prepared" : "offline_fallback");
        return available ? site + 1 : 0;
    }
    if (requests >= setting("ODA_ONLINE_MAX_REQUESTS", 4, 64)) {
        trace(site, "budget_skip");
        return 0;
    }
    if (typed_requests[site] >= setting("ODA_ONLINE_SITE_REQUEST_CAP", 64, 64)) {
        trace(site, "site_budget_skip");
        return 0;
    }
    ++typed_requests[site];
    unsigned slot = requests++;
    trace(site, "request");
    const char *script = getenv("ODA_ONLINE_REQUEST");
    const char *python = getenv("ODA_ONLINE_PYTHON");
    const char *directory = getenv("ODA_ONLINE_EVENT_DIR");
    if (!script || !directory) {
        trace(site, "fallback");
        return 0;
    }
    if (!python || !*python)
        python = "python3";
    int channel[2];
    if (pipe(channel) != 0) {
        trace(site, "fallback");
        return 0;
    }
    pid_t child = fork();
    if (child == 0) {
        setpgid(0, 0);
        close(channel[0]);
        if (dup2(channel[1], STDOUT_FILENO) < 0)
            _exit(127);
        close(channel[1]);
        char argument[24], variant[24];
        snprintf(argument, sizeof(argument), "%u", site);
        snprintf(variant, sizeof(variant), "%u", slot);
        setenv("ODA_ONLINE_VARIANT", variant, 1);
        execlp(python, python, script, argument, (char *)NULL);
        _exit(127);
    }
    close(channel[1]);
    if (child < 0) {
        close(channel[0]);
        trace(site, "fallback");
        return 0;
    }
    setpgid(child, child);
    struct pollfd ready = { .fd = channel[0], .events = POLLIN };
    int status = poll(&ready, 1, (int)setting("ODA_ONLINE_TIMEOUT_MS", 60000, 120000));
    char response[8] = {0};
    if (status > 0 && (ready.revents & POLLIN))
        read(channel[0], response, sizeof(response) - 1);
    close(channel[0]);
    if (status <= 0)
        kill(-child, SIGKILL);
    waitpid(child, NULL, 0);
    if (response[0] == '1') {
        char path[4096];
        const char *extension = getenv("ODA_ONLINE_BITCODE") ? "bc" : "txt";
        int path_length = snprintf(path, sizeof(path), "%s/stub-%u.%s", directory, slot,
                                   extension);
        if (path_length > 0 && path_length < (int)sizeof(path)) {
            FILE *stream = fopen(path, "rb");
            if (stream) {
                if (getenv("ODA_ONLINE_BITCODE")) {
                    if (fgetc(stream) != EOF)
                        stub_lengths[slot] = 1;
                } else {
                    unsigned length;
                    if (fscanf(stream, "%u", &length) == 1 && length > 0 && length <= 512) {
                        unsigned index;
                        for (index = 0; index < length; ++index) {
                            unsigned long long value;
                            if (fscanf(stream, "%llu", &value) != 1)
                                break;
                            stub_tokens[slot][index] = (uint64_t)value;
                        }
                        if (index == length)
                            stub_lengths[slot] = length;
                    }
                }
                fclose(stream);
            }
        }
    }
    trace(site, stub_lengths[slot] ? "adopted" : "fallback");
    return stub_lengths[slot] ? slot + 1 : 0;
}

unsigned oda_online_scalar_stub_state(unsigned site, unsigned input)
{
    return oda_online_typed_stub_state(site, (const char *)(uintptr_t)input, 0, 0);
}

unsigned oda_online_generic_request(unsigned site, unsigned long long sequence)
{
    if (!sequence) {
        trace(site, "generic_binding_failed");
        return 0;
    }
    return oda_online_typed_stub_state(site, (const char *)(uintptr_t)sequence, 0, 0);
}

unsigned oda_online_stub_length(unsigned site)
{
    return site < 64 ? stub_lengths[site] : 0;
}

uint64_t oda_online_stub_token(unsigned site, unsigned index)
{
    return site < 64 && index < stub_lengths[site] ? stub_tokens[site][index] : 0;
}

void oda_online_stub_used(unsigned site)
{
    if (site < 64)
        trace(site, "stub_used");
}
