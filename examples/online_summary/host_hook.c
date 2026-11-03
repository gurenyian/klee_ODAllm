#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

uint64_t oda_online_mask(void)
{
    static int requested = 0;
    static uint64_t cached = UINT64_MAX;
    if (requested)
        return cached;
    requested = 1;

    const char *script = getenv("ODA_ONLINE_REQUEST");
    const char *python = getenv("ODA_ONLINE_PYTHON");
    if (!script || !*script)
        return cached;
    if (!python || !*python)
        python = "python3";

    int channel[2];
    if (pipe(channel) != 0)
        return cached;
    pid_t child = fork();
    if (child == 0) {
        close(channel[0]);
        if (dup2(channel[1], STDOUT_FILENO) < 0)
            _exit(127);
        close(channel[1]);
        execlp(python, python, script, (char *)NULL);
        _exit(127);
    }
    close(channel[1]);
    if (child < 0) {
        close(channel[0]);
        return cached;
    }

    struct pollfd ready = { .fd = channel[0], .events = POLLIN };
    const char *limit = getenv("ODA_ONLINE_TIMEOUT_MS");
    long timeout = limit ? strtol(limit, NULL, 10) : 60000;
    if (timeout < 1 || timeout > 120000)
        timeout = 60000;
    int status = poll(&ready, 1, (int)timeout);
    if (status > 0 && (ready.revents & POLLIN)) {
        char value[64];
        ssize_t count = read(channel[0], value, sizeof(value) - 1);
        if (count > 0) {
            value[count] = '\0';
            char *end = NULL;
            errno = 0;
            unsigned long long parsed = strtoull(value, &end, 10);
            if (!errno && end != value && (*end == '\n' || *end == '\0'))
                cached = (uint64_t)parsed;
        }
    }
    close(channel[0]);
    if (status <= 0)
        kill(child, SIGKILL);
    waitpid(child, NULL, 0);
    return cached;
}
