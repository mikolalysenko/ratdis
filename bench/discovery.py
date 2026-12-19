#!/usr/bin/env python3
"""Check every byte of CLUSTER SLOTS and measure the cost of serving a static map."""
from argparse import ArgumentParser
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import selectors
import socket
from statistics import median
import time

from native import main_thread_time, thread_cost
from fleet import sample
from test_cluster import free_range, slot_keys
from test_wide import slot_map
from wire import frame, running

SLOTS = frame("CLUSTER", "SLOTS")
PING = frame("PING")
PONG = b"+PONG\r\n"
REDIRECT_DEPTH = 1024


def connect(stack, port):
    sock = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=15))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock


def checked_chunk(sock, scratch, expected, pos):
    n = sock.recv_into(scratch, min(len(scratch), len(expected) - pos))
    if n == 0 or not expected.startswith(scratch[:n], pos):
        raise ValueError(f"unexpected response at offset {pos}")
    return pos + n


def receive(sock, scratch, expected, pos=0):
    while pos < len(expected):
        pos = checked_chunk(sock, scratch, expected, pos)


def retained(proc, port, peers, scratch, reply):
    def resident():
        mem = sample([proc])
        return {k: mem[k] for k in ("pss_kib", "rss_kib", "swap_kib")}

    with ExitStack() as stack:
        profile = dict(peers=peers, before=resident())
        streams = [connect(stack, port) for _ in range(peers)]
        # A probe accepted after the other connections acts as a barrier.
        probe = connect(stack, port)
        probe.sendall(PING)
        receive(probe, scratch, PONG)
        profile["idle"] = resident()
        for name, query, expected in (("ping", PING, PONG), ("slots", SLOTS, reply),
                                      ("prefix", PING + SLOTS, PONG + reply)):
            times = []
            before = main_thread_time(proc.pid)
            for sock in streams:
                start = time.monotonic_ns()
                sock.sendall(query)
                receive(sock, scratch, expected)
                times.append(time.monotonic_ns() - start)
            after = main_thread_time(proc.pid)
            if name != "ping":
                key = "first_map" if name == "slots" else "first_prefix"
                profile[key] = dict(server_ns_per_map=thread_cost(before, after, peers),
                                    p50_us=round(median(times) / 1e3, 3),
                                    p95_us=round(sorted(times)[(95 * peers - 1) // 100] / 1e3, 3),
                                    maximum_us=round(max(times) / 1e3, 3))
            profile[name] = resident()
        for sock in streams:
            sock.sendall(PING)
            receive(sock, scratch, PONG)
        return profile


def timed(proc, sock, scratch, reply, depth, mib):
    # Bound both the number of round trips for tiny maps and the volume
    # of loopback traffic at the largest size. Avoid retaining depth maps.
    cycles = max(2, min(1024, (mib << 20) // (depth * len(reply))))
    query = SLOTS * depth

    def exchange():
        sock.sendall(query)
        for _ in range(depth):
            receive(sock, scratch, reply)

    exchange()
    before = main_thread_time(proc.pid)
    cpu = time.process_time_ns()
    start = time.monotonic_ns()
    for _ in range(cycles):
        exchange()
    elapsed = time.monotonic_ns() - start
    cpu = time.process_time_ns() - cpu
    after = main_thread_time(proc.pid)
    sock.sendall(PING)
    receive(sock, scratch, PONG)
    maps = depth * cycles
    return dict(depth=depth, maps=maps, bytes_per_map=len(reply),
                server_ns_per_map=thread_cost(before, after, maps),
                driver_ns_per_map=round(cpu / maps), wall_ns_per_map=round(elapsed / maps),
                maps_per_s=round(1e9 * maps / elapsed, 1))


def concurrent_get(port, probe, scratch, expected, readers, samples):
    """One small GET in flight alongside a fixed outstanding depth per map reader."""
    # Two zero bytes have CRC16 zero and always route to owner zero.
    key = b"\x00\x00"
    query = frame("GET", key)
    result = b"$3\r\nhit\r\n"
    probe.sendall(frame("SET", key, b"hit"))
    receive(probe, scratch, b"+OK\r\n")
    window = 4
    with ExitStack() as stack:
        selector = stack.enter_context(selectors.DefaultSelector())
        selector.register(probe, selectors.EVENT_READ)
        clients = [connect(stack, port) for _ in range(readers)]
        for sock in clients:
            sock.sendall(SLOTS * window)
        for i, sock in enumerate(clients):
            receive(sock, scratch, expected)
            sock.sendall(SLOTS)
            selector.register(sock, selectors.EVENT_READ, data=i)
        offsets = [0] * readers
        total = 0
        times = []
        started = sent = time.monotonic_ns()
        probe.sendall(query)
        while len(times) < samples:
            ready = selector.select(timeout=15)
            if not ready:
                raise TimeoutError("no discovery or GET progress")
            # Handle a readable probe before draining another map chunk.
            ready.sort(key=lambda item: item[0].data is not None)
            for event, _ in ready:
                if event.data is None:
                    receive(probe, scratch, result)
                    now = time.monotonic_ns()
                    times.append(now - sent)
                    if len(times) == samples:
                        break
                    sent = time.monotonic_ns()
                    probe.sendall(query)
                else:
                    sock = event.fileobj
                    i = event.data
                    at = offsets[i]
                    end = checked_chunk(sock, scratch, expected, at)
                    total += end - at
                    if end == len(expected):
                        sock.sendall(SLOTS)
                        end = 0
                    offsets[i] = end
            if time.monotonic_ns() - sent > 15_000_000_000:
                raise TimeoutError("no GET progress")
        elapsed = now - started
        # Verify every outstanding byte after timing. Each reader always
        # has exactly window replies including its current partial map.
        for sock, offset in zip(clients, offsets, strict=True):
            receive(sock, scratch, expected, offset)
            for _ in range(window - 1):
                receive(sock, scratch, expected)
            sock.sendall(PING)
            receive(sock, scratch, PONG)
        probe.sendall(PING)
        receive(probe, scratch, PONG)
        times.sort()
        return dict(readers=readers, outstanding_per_reader=window, samples=samples,
                    map_bytes=total, seconds=round(elapsed / 1e9, 6),
                    p50_us=round(median(times) / 1e3, 3),
                    p95_us=round(times[(95 * samples - 1) // 100] / 1e3, 3),
                    p99_us=round(times[(99 * samples - 1) // 100] / 1e3, 3),
                    maximum_us=round(times[-1] / 1e3, 3))


def redirects(proc, sock, scratch, hosts, base, keys, rounds):
    # Multiplication by an odd number permutes the 14-bit slot space.
    # Visit every remote slot once per round in a reproducible order.
    count = len(hosts)
    first = (16384 + count - 1) // count
    remote = [slot for i in range(16384) if (slot := i * 4051 % 16384) >= first]
    requests = []
    for start in range(0, len(remote), REDIRECT_DEPTH):
        tx = bytearray()
        rx = bytearray()
        for slot in remote[start:start + REDIRECT_DEPTH]:
            owner = slot * count // 16384
            tx.extend(frame("GET", keys[slot]))
            rx.extend(b"-MOVED %d %s:%d\r\n" % (slot, hosts[owner].encode(), base + owner))
        requests.append((tx, rx))

    def exchange():
        for query, expected in requests:
            sock.sendall(query)
            receive(sock, scratch, expected)

    exchange()
    before = main_thread_time(proc.pid)
    cpu = time.process_time_ns()
    start = time.monotonic_ns()
    for _ in range(rounds):
        exchange()
    elapsed = time.monotonic_ns() - start
    cpu = time.process_time_ns() - cpu
    after = main_thread_time(proc.pid)
    sock.sendall(PING)
    receive(sock, scratch, PONG)
    commands = rounds * len(remote)
    return dict(commands=commands, remote_slots=len(remote), depth=REDIRECT_DEPTH,
                server_ns_per_command=thread_cost(before, after, commands),
                driver_ns_per_command=round(cpu / commands, 2), wall_ns_per_command=round(elapsed / commands, 2))


def trial(opts, binary, count, include_memory):
    # All ports have five decimal digits so serialized lengths agree.
    base = free_range(1, minimum=10000)
    args = [binary, "--port", str(base), "--cluster", str(base), str(count),
            "--max-clients", str(opts.peers + sum(opts.readers) + 4)]
    hosts = ["127.0.0.1"] * count
    if opts.distinct_hosts:
        for i in range(1, count):
            hosts[i] = f"127.100.{100 + i // 128}.{100 + i % 128}"
        for i in range(0, count, 4096):
            args.extend(["--advertise", ",".join(hosts[i:i + 4096])])
    expected = slot_map(base, hosts)
    scratch = memoryview(bytearray(131072))
    with ExitStack() as stack:
        proc = stack.enter_context(running(
            args, base, preexec_fn=lambda: os.sched_setaffinity(0, {opts.cpus[0]})))
        row = {}
        if opts.redirect_rounds:
            row["startup"] = dict(thread_ns=main_thread_time(proc.pid), **sample([proc]))
        sock = connect(stack, base)
        costs = [timed(proc, sock, scratch, expected, d, opts.mib) for d in opts.depths]
        row["costs"] = costs
        if include_memory and opts.peers:
            row["retained"] = retained(proc, base, opts.peers, scratch, expected)
        if opts.readers:
            row["get"] = [concurrent_get(base, sock, scratch, expected, readers, opts.probes)
                          for readers in [0, *opts.readers]]
        if opts.redirect_rounds:
            row["redirects"] = redirects(proc, sock, scratch, hosts, base, opts.keys, opts.redirect_rounds)
        return row


def paired(rows, get):
    pairs = [(get(r["baseline"]), get(r["candidate"])) for r in rows]
    return round(median(a / b for a, b in pairs), 4) if all(a and b for a, b in pairs) else None


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--counts", type=int, nargs="+", default=[2, 97, 512, 16384])
    parser.add_argument("--depths", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--mib", type=int, default=16, help="approximate payload budget per timing")
    parser.add_argument("--peers", type=int, default=32, help="sample retained memory on first trial")
    parser.add_argument("--readers", type=int, nargs="+", default=[],
                        help="also measure small GET latency with this many active discovery clients")
    parser.add_argument("--probes", type=int, default=256, help="GET samples per reader count")
    parser.add_argument("--distinct-hosts", action="store_true",
                        help="advertise a unique loopback IPv4 address for each owner")
    parser.add_argument("--redirect-rounds", type=int, default=0,
                        help="also measure startup and MOVED for every remote slot this many times")
    parser.add_argument("--cpus", type=int, nargs=2, metavar=("SERVER", "CLIENT"))
    args = parser.parse_args()
    available = sorted(os.sched_getaffinity(0))
    args.cpus = args.cpus or available[:2]
    if len(set(args.cpus)) != 2 or not set(args.cpus) <= set(available):
        parser.error("need two available CPUs")
    if args.trials < 1 or args.mib < 1 or not 0 <= args.peers <= 512:
        parser.error("use positive trials and payload budget and at most 512 extra peers")
    if (args.probes < 1 or args.probes > 65536 or any(n < 1 or n > 32 for n in args.readers)
            or len(set(args.readers)) != len(args.readers)):
        parser.error("use distinct reader counts from 1 to 32 and 1 through 65,536 probes")
    if any(n < 2 or n > 16384 for n in args.counts) or any(d < 1 or d > 128 for d in args.depths):
        parser.error("use 2 through 16,384 owners and depths 1 through 128")
    if args.redirect_rounds < 0:
        parser.error("redirect rounds must be nonnegative")
    os.sched_setaffinity(0, {args.cpus[1]})
    if args.redirect_rounds:
        args.keys = slot_keys()
    bins = {"candidate": args.ratdis.resolve()}
    if args.baseline:
        bins["baseline"] = args.baseline.resolve()
    model = next((l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                  if l.startswith("model name")), "unknown")
    print(json.dumps(dict(cpus=args.cpus, model=model, kernel=platform.release(),
                          python=platform.python_version(), trials=args.trials,
                          peers=args.peers, depths=args.depths, mib=args.mib, readers=args.readers, probes=args.probes,
                          distinct_hosts=args.distinct_hosts, redirect_rounds=args.redirect_rounds,
                          sha256={k: sha256(v.read_bytes()).hexdigest() for k, v in bins.items()})), flush=True)
    for count in args.counts:
        rows = []
        for t in range(args.trials):
            order = list(bins) if t % 2 == 0 else list(reversed(bins))
            row = {k: trial(args, bins[k], count, t == 0) for k in order}
            rows.append(row)
            print(json.dumps(dict(owners=count, trial=t + 1, **row)), flush=True)
        if args.baseline:
            for i, depth in enumerate(args.depths):
                ratios = {field: paired(rows, lambda r, d=i, f=field: r["costs"][d][f])
                          for field in ("server_ns_per_map", "wall_ns_per_map")}
                print(json.dumps(dict(owners=count, depth=depth, paired_speedup=ratios)), flush=True)
            if args.redirect_rounds:
                ratios = {field: paired(rows, lambda r, f=field: r["redirects"][f])
                          for field in ("server_ns_per_command", "wall_ns_per_command")}
                ratios["startup_thread_ns"] = paired(rows, lambda r: r["startup"]["thread_ns"])
                print(json.dumps(dict(owners=count, redirect_speedup=ratios)), flush=True)


if __name__ == "__main__":
    main()
