// Native Linux load generator only. No part of the server depends on C.
// Each socket always owns its own key range and has at most one batch in flight.
#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <inttypes.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

enum { MAX_CLIENTS = 128, MAX_BYTES = 1 << 20, MAX_BATCHES = 1 << 20 };

struct batch {
    unsigned char *request, *response;
    uint32_t send, expect;
};

struct channel {
    size_t batch;
    uint64_t start;
    size_t received;
};

static struct batch *trace;
static struct pollfd sockets[MAX_CLIENTS];
static struct channel state[MAX_CLIENTS];
static unsigned char buffer[MAX_BYTES];

static void require(int ok, const char *message) {
    if (!ok) {
        fprintf(stderr, "driver: %s\n", message);
        exit(1);
    }
}

static void failed(const char *what) {
    perror(what);
    exit(1);
}

static uint64_t ns(clockid_t clock) {
    struct timespec t;
    if (clock_gettime(clock, &t)) failed("clock_gettime");
    return (uint64_t)t.tv_sec * UINT64_C(1000000000) + (uint64_t)t.tv_nsec;
}

static unsigned number(const char *s, unsigned limit) {
    char *end;
    unsigned long value = strtoul(s, &end, 10);
    require(!*end && value > 0 && value <= limit, "bad argument");
    return (unsigned)value;
}

static int client(unsigned port) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) failed("socket");
    int one = 1;
    struct timeval limit = {30, 0};
    if (setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one) ||
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &limit, sizeof limit) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &limit, sizeof limit)) failed("setsockopt");
    struct sockaddr_in addr = { .sin_family = AF_INET, .sin_port = htons(port),
                                .sin_addr.s_addr = htonl(INADDR_LOOPBACK) };
    if (connect(fd, (struct sockaddr *)&addr, sizeof addr) != 0) failed("connect");
    return fd;
}

static void send_all(int fd, const unsigned char *data, size_t left) {
    while (left) {
        ssize_t n = send(fd, data, left, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) failed("send");
        require(n > 0, "server closed during send");
        left -= (size_t)n;
        data += n;
    }
}

static void submit(unsigned i, size_t id, unsigned count) {
    const struct batch *b = &trace[id % count];
    state[i] = (struct channel){.batch = id, .start = ns(CLOCK_MONOTONIC)};
    send_all(sockets[i].fd, b->request, b->send);
}

// Return after checking a fragment. No client can advance past a wrong byte.
static int check(unsigned i, const unsigned char *expected, size_t size, int flags) {
    size_t done = state[i].received;
    ssize_t n = recv(sockets[i].fd, buffer, size - done, flags);
    if (n < 0 && errno == EINTR) return 0;
    if (n < 0 && (flags & MSG_DONTWAIT) && errno == EAGAIN) return 0;
    if (n < 0) failed("recv");
    require(n > 0, "server closed before sending a full response");
    if (memcmp(buffer, expected + done, (size_t)n) != 0) {
        size_t j = 0;
        while (buffer[j] == expected[done+j]) ++j;
        fprintf(stderr, "client %u batch %zu byte %zu expected %02x received %02x\n",
                i, state[i].batch, done+j, expected[done+j], buffer[j]);
        exit(1);
    }
    state[i].received += (size_t)n;
    return state[i].received == size;
}

static void exchange(unsigned clients, unsigned count, size_t total, int ready_first,
                     uint64_t *latencies) {
    for (unsigned i = 0; i < clients; ++i) {
        sockets[i].events = POLLIN;
        submit(i, i, count);
    }
    for (size_t left = total; left;) {
        if (ready_first && clients > 1) {
            int n = poll(sockets, clients, 30000);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) failed("poll");
            require(n != 0, "poll timeout");
        }
        for (unsigned i = 0; i < clients; ++i) {
            if (!sockets[i].events) continue;
            if (ready_first && clients > 1 && !sockets[i].revents) continue;
            size_t id = state[i].batch;
            const struct batch *b = &trace[id % count];
            if (ready_first && clients > 1) {
                if (!check(i, b->response, b->expect, MSG_DONTWAIT)) continue;
            } else {
                while (!check(i, b->response, b->expect, MSG_WAITALL)) {}
            }
            if (latencies) latencies[id] = ns(CLOCK_MONOTONIC) - state[i].start;
            --left;
            if (id + clients < total) submit(i, id + clients, count);
            else sockets[i].events = 0;
        }
    }
}

static int compare(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

static unsigned char *read_bytes(size_t count) {
    unsigned char *out = malloc(count);
    require(out && fread(out, 1, count, stdin) == count, "short trace");
    return out;
}

int main(int argc, char **argv) {
    require(argc == 6, "expected PORT CLIENTS BATCHES REPEATS ORDER");
    unsigned port = number(argv[1], 65535);
    unsigned clients = number(argv[2], MAX_CLIENTS);
    unsigned count = number(argv[3], MAX_BATCHES);
    unsigned repeat = number(argv[4], 8192);
    int poll_first = !strcmp(argv[5], "ready");
    require(poll_first || !strcmp(argv[5], "round"), "bad order");
    require(count % clients == 0, "unbalanced trace");
    size_t samples = (size_t)count * repeat;
    require(samples <= (1u << 24), "too many latency samples");
    uint64_t *delay = calloc(samples, sizeof *delay);
    trace = calloc(count, sizeof *trace);
    require(trace && delay, "out of memory");
    size_t bytes = 0;
    for (unsigned i = 0; i < count; ++i) {
        uint32_t sizes[2];
        require(fread(sizes, sizeof *sizes, 2, stdin) == 2, "short trace header");
        uint32_t a = ntohl(sizes[0]), b = ntohl(sizes[1]);
        require(a && b && a <= MAX_BYTES && b <= MAX_BYTES, "bad frame size");
        bytes += a + b;
        require(bytes <= (1u << 29), "trace too big");
        trace[i] = (struct batch){.send = a, .expect = b};
        trace[i].request = read_bytes(a);
        trace[i].response = read_bytes(b);
    }
    for (unsigned i = 0; i < clients; ++i) sockets[i].fd = client(port);
    exchange(clients, count, count, poll_first, NULL);
    puts("ready");
    fflush(stdout);
    require(getchar() == '!', "no start signal");
    uint64_t cpu = ns(CLOCK_PROCESS_CPUTIME_ID);
    uint64_t start = ns(CLOCK_MONOTONIC);
    exchange(clients, count, samples, poll_first, delay);
    uint64_t elapsed = ns(CLOCK_MONOTONIC) - start;
    cpu = ns(CLOCK_PROCESS_CPUTIME_ID) - cpu;
    printf("%" PRIu64 " %" PRIu64 "\n", elapsed, cpu);
    fflush(stdout);
    require(getchar() == '!', "no finish signal");
    for (unsigned i = 0; i < clients; ++i) {
        static const unsigned char ping[] = "*1\r\n$4\r\nPING\r\n";
        static const unsigned char pong[] = "+PONG\r\n";
        send_all(sockets[i].fd, ping, sizeof ping - 1);
        state[i].received = 0;
        while (!check(i, pong, sizeof pong - 1, MSG_WAITALL)) {}
        close(sockets[i].fd);
    }
    qsort(delay, samples, sizeof *delay, compare);
    const size_t permille[] = {500, 950, 990, 999, 1000};
    for (size_t i = 0; i < 5; ++i) {
        size_t rank = (samples * permille[i] + 999) / 1000;
        printf("%" PRIu64 "%c", delay[rank - 1], i == 4 ? '\n' : ' ');
    }
    for (unsigned i = 0; i < count; ++i) {
        free(trace[i].request);
        free(trace[i].response);
    }
    free(delay);
    free(trace);
    return 0;
}
