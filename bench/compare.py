#!/usr/bin/env python3
"""Pairwise one-core RESP2 benchmark. Every timed response is checked."""
from argparse import ArgumentParser
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import random
import socket
from statistics import median
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from wire import frame, port_number, running  # noqa: E402

KEYS = 16_384
TRACE = 163_840
# Workload, pipeline depth, connections, repetitions of the closed trace.
PRIMARY = ("mixed", 128, 16, 20)
CASES = [PRIMARY, ("get", 128, 16, 20), ("set", 128, 16, 20),
         ("mixed", 16, 16, 8), ("mixed", 1, 16, 1), ("mixed", 1, 1, 1)]


def bulk(value):
    return b"$%d\r\n" % len(value) + value + b"\r\n"


def generate(workload, depth, clients, seed, *, keys=None, value_size=64, trace=TRACE,
             hot_percent=0, write_percent=10, ttl_ms=None):
    """Each connection owns disjoint keys so response bytes never depend on timing."""
    rng = random.Random(seed)
    writes = {"get": 0, "miss": 0, "mixed": trace * write_percent // 100, "set": trace}[workload]
    is_set = bytearray([1]) * writes + bytearray(trace - writes)
    rng.shuffle(is_set)
    if keys is None:
        keys = [b"key:%08x" % i for i in range(KEYS)]
    state = [rng.randbytes(value_size) for _ in keys]
    requests = []
    for i in range(trace):
        client = i // depth % clients
        span = len(keys) // clients
        if hot_percent and rng.randrange(100) < hot_percent:
            span = max(1, span // 100)
        k = rng.randrange(span) * clients + client
        value = rng.randbytes(value_size) if is_set[i] else None
        requests.append((k, value))
        if value is not None:
            state[k] = value

    # Initialize with the last write for each key. Each repetition therefore
    # starts in the same state, even though SETs change the expected values.
    lease = () if ttl_ms is None else ("PX", ttl_ms)
    preload = [frame("SET", k, v, *lease) for k, v in zip(keys, state)]
    batches = []
    for i in range(0, trace, depth):
        send, expect = bytearray(), bytearray()
        for k, value in requests[i:i + depth]:
            if value is not None:
                state[k] = value
                send.extend(frame("SET", keys[k], value, *lease))
                expect.extend(b"+OK\r\n")
            elif workload == "miss":
                send.extend(frame("GET", b"!" + keys[k][1:]))
                expect.extend(b"$-1\r\n")
            else:
                send.extend(frame("GET", keys[k]))
                expect.extend(bulk(state[k]))
        batches.append((bytes(send), bytes(expect)))
    return preload, batches


def check(sock, expected):
    actual = sock.recv(len(expected))
    while len(actual) < len(expected):
        chunk = sock.recv(len(expected) - len(actual))
        if not chunk:
            raise EOFError("closed during a reply")
        actual += chunk
    if actual != expected:
        i = next(i for i, (x, y) in enumerate(zip(actual, expected)) if x != y)
        raise ValueError(f"reply mismatch at byte {i}: {actual[i:i+32]!r} vs {expected[i:i+32]!r}")


def exchange(sockets, batches, repeats):
    n = len(sockets)
    for i, sock in enumerate(sockets):
        sock.sendall(batches[i][0])
    for r in range(repeats):
        for i, (_, expected) in enumerate(batches):
            sock = sockets[i % n]
            check(sock, expected)
            j = i + n
            if j < len(batches):
                sock.sendall(batches[j][0])
            elif r + 1 < repeats:
                sock.sendall(batches[j - len(batches)][0])


def connect(stack, port, clients, preload, batches):
    sockets = []
    for _ in range(clients):
        sock = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=10))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sockets.append(sock)
    for i in range(0, len(preload), 128):
        sockets[0].sendall(b"".join(preload[i:i + 128]))
        check(sockets[0], b"+OK\r\n" * 128)
    exchange(sockets, batches, 1)
    return sockets


def finish(sockets):
    # Detect a trailing surplus reply and check each stream's final alignment.
    for sock in sockets:
        sock.sendall(frame("PING"))
        check(sock, b"+PONG\r\n")


def cpu_seconds(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().split()
    return (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")


def measure(name, binary, cpu, clients, preload, batches, repeats, durable):
    port = port_number()
    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        argv = [str(binary), "--port", str(port)]
        if name == "redis":
            argv += ["--save", "", "--bind", "127.0.0.1", "--io-threads", "1",
                     "--appendonly", "yes" if durable else "no"]
            if durable:
                argv += ["--appendfsync", "always", "--auto-aof-rewrite-percentage", "0"]
        elif durable:
            argv += ["--dir", directory, "--init"]
        proc = stack.enter_context(running(argv, port, cwd=directory,
                                           preexec_fn=lambda: os.sched_setaffinity(0, {cpu})))
        sockets = connect(stack, port, clients, preload, batches)

        s0 = cpu_seconds(proc.pid)
        c0 = time.process_time()
        start = time.monotonic_ns()
        exchange(sockets, batches, repeats)
        elapsed = (time.monotonic_ns() - start) / 1e9
        client = time.process_time() - c0
        server = cpu_seconds(proc.pid) - s0
        finish(sockets)
        return dict(ops_s=round(TRACE * repeats / elapsed), seconds=round(elapsed, 6),
                    client_cpu=round(client / elapsed, 3), server_cpu=round(server / elapsed, 3))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("redis", type=Path)
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--suite", choices=["primary", "all", "durable"], default="primary")
    parser.add_argument("--cpus", nargs=2, type=int, metavar=("SERVER", "CLIENT"))
    args = parser.parse_args()
    cpus = args.cpus or sorted(os.sched_getaffinity(0))[:2]
    if len(set(cpus)) != 2 or args.trials < 1:
        parser.error("need two different CPUs and at least one trial")
    os.sched_setaffinity(0, {cpus[1]})
    bins = {"ratdis": args.ratdis.resolve(), "redis": args.redis.resolve()}
    print(json.dumps(dict(sha256={k: sha256(p.read_bytes()).hexdigest() for k, p in bins.items()},
                          suite=args.suite, seed=args.seed, cpus=cpus,
                          python=platform.python_version(), kernel=platform.release())), flush=True)
    cases = {"primary": [PRIMARY], "all": CASES, "durable": [("mixed", 128, 16, 2)]}
    for workload, depth, clients, repeats in cases[args.suite]:
        rates = {name: [] for name in bins}
        for trial in range(args.trials):
            preload, batches = generate(workload, depth, clients, args.seed + trial)
            result = {}
            for name in (["redis", "ratdis"] if trial % 2 == 0 else ["ratdis", "redis"]):
                row = measure(name, bins[name], cpus[0], clients, preload, batches, repeats,
                              args.suite == "durable")
                rates[name].append(row["ops_s"])
                result[name] = row
            print(json.dumps(dict(workload=workload, depth=depth, clients=clients, trial=trial + 1,
                                  commands=TRACE * repeats, **result)), flush=True)
        medians = {k: median(v) for k, v in rates.items()}
        ratio = medians["ratdis"] / medians["redis"]
        print(json.dumps(dict(workload=workload, depth=depth, clients=clients,
                              median=medians, ratio=round(ratio, 4))), flush=True)


if __name__ == "__main__":
    main()
