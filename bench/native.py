#!/usr/bin/env python3
"""Paired, reply-checked native client. Each latency covers one complete pipeline."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
from itertools import chain, count
import json
import os
from pathlib import Path
import platform
import random
import socket
from statistics import median
import struct
import subprocess
import tempfile

from compare import KEYS, TRACE, check, cpu_seconds, generate, port_number, running
from test_cache import bucket
from test_cluster import free_range
from votes import INSPECT, OK, Voter, bootstrap


def balanced_keys(ways, key_size=None, seed=20261218, namespaces=None):
    """Fill each bucket to a chosen occupancy, or cap natural skew at 16."""
    groups = [[] for _ in range(4096)]
    target = len(groups) * ways if ways else KEYS
    remaining = target
    rng = random.Random(seed)
    for i in count():
        if namespaces:
            # Rotate on acceptance so each client can own an equal share,
            # even if a full bucket forces us to skip some candidates.
            prefix = b"app:%04x" % ((target - remaining) % namespaces)
            key = prefix + i.to_bytes(4, "little") + rng.randbytes((key_size or 12) - 12)
        elif key_size is None:
            key = b"key:%08x" % i
        else:
            # Misses replace the marker with '!'. The counter stays unique
            # even when there is no random suffix.
            key = b"\x80" + i.to_bytes(3, "little") + rng.randbytes(key_size - 4)
        group = groups[bucket(key)]
        if len(group) < (ways or 16):
            group.append(key)
            remaining -= 1
            if not remaining:
                return list(chain.from_iterable(groups))


def assign_keys(keys, seed, client_namespaces):
    if keys is None:
        return None
    shuffled = random.Random(seed).sample(keys, len(keys))
    if client_namespaces:
        # generate() gives client i keys[i::clients]. Preserve the random
        # order within each namespace and interleave one key from each.
        groups = {}
        for key in shuffled:
            groups.setdefault(key[:8], []).append(key)
        return list(chain.from_iterable(zip(*groups.values(), strict=True)))
    return shuffled


def compile_driver(directory):
    source = Path(__file__).resolve().with_name("driver.c")
    binary = Path(directory, "driver")
    subprocess.run(["gcc", "-std=c11", "-O3", "-Wall", "-Wextra", "-Werror",
                    "-o", binary, source], check=True)
    return binary


def stats(pid):
    io = Path("/proc", str(pid), "io")
    return dict((k, int(v)) for k, v in
                (line.split(": ") for line in io.read_text().splitlines()))


def main_thread_time(pid):
    try:
        return int(Path("/proc", str(pid), "schedstat").read_text().split()[0])
    except (OSError, IndexError, ValueError):
        return None


def thread_cost(before, after, commands):
    if before is None or after is None or after <= before:
        return None
    return round((after - before) / commands, 2)


def trial(driver, name, config, cpus, opts, preload, trace, batches):
    max_attempts = 4 if (name == "ratdis" and opts.ways is None and not opts.durable and not opts.quorum) else 1
    for attempt in range(max_attempts):
        try:
            result = _trial_once(driver, name, config, cpus, opts, preload, trace, batches)
            if attempt:
                result["oom_restarts"] = attempt
            return result
        except ValueError as exc:
            if attempt + 1 < max_attempts and "-OOM bucket full" in str(exc):
                continue
            raise


def _trial_once(driver, name, config, cpus, opts, preload, trace, batches):
    def pin():
        os.sched_setaffinity(0, {cpus[0]})

    port = free_range(4) if opts.quorum else port_number()
    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        args = [str(config), "--port", str(port)]
        voters, replicas = [], []
        if name == "redis":
            args += ["--bind", "127.0.0.1", "--save", "", "--io-threads", "1",
                     "--appendonly", "yes" if opts.durable else "no"]
            if opts.durable:
                args += ["--appendfsync", "always", "--auto-aof-rewrite-percentage", "0"]
        elif opts.durable:
            args += ["--dir", directory, "--init"]
        elif opts.quorum:
            paths = [Path(stack.enter_context(tempfile.TemporaryDirectory())) for _ in range(3)]
            group = bootstrap(paths, binary=config)
            args += ["--dir", directory, "--quorum", str(group)]
            for i, path in enumerate(paths):
                voter = Voter(path, port + i + 1, i, group=group, binary=config)
                voters.append(voter)
                replicas.append(stack.enter_context(voter.running(preexec_fn=pin)))
                args.append(voter.address())
        proc = stack.enter_context(running(args, port, cwd=directory, preexec_fn=pin))
        with socket.create_connection(("127.0.0.1", port), timeout=30) as sock:
            for offset in range(0, len(preload), 128):
                group = preload[offset:offset + 128]
                sock.sendall(b"".join(group))
                check(sock, b"+OK\r\n" * len(group))

        cmd = [driver, str(port), str(opts.clients), str(batches), str(opts.repeats), opts.order]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as load:
            try:
                load.stdin.write(trace)
                load.stdin.flush()
                if load.stdout.readline() != b"ready\n":
                    raise RuntimeError("warmup failed")
                initial = stats(proc.pid)
                cpu_before = cpu_seconds(proc.pid)
                voter_before = [main_thread_time(v.pid) for v in replicas]
                thread_before = main_thread_time(proc.pid)
                load.stdin.write(b"!")
                load.stdin.flush()
                elapsed, cpu = map(int, load.stdout.readline().split())
                thread_after = main_thread_time(proc.pid)
                voter_after = [main_thread_time(v.pid) for v in replicas]
                server = cpu_seconds(proc.pid) - cpu_before
                final = stats(proc.pid)
                load.stdin.write(b"!")
                load.stdin.flush()
                latency = [x / 1000 for x in map(int, load.stdout.readline().split())]
                if load.wait(timeout=10) or len(latency) != 5 or latency != sorted(latency):
                    raise RuntimeError("invalid latency result")
            finally:
                if load.poll() is None:
                    load.kill()
                    load.wait()
        if any(p.poll() is not None for p in [proc, *replicas]):
            raise RuntimeError(f"{name} stopped during measurement")
        seconds = elapsed / 1e9
        times = dict(zip(["p50", "p95", "p99", "p999", "max"], latency))
        commands = opts.commands * opts.repeats
        thread_ns = thread_cost(thread_before, thread_after, commands)
        extra = {}
        if replicas:
            states = [v.ask(INSPECT)[:3] for v in voters]
            code, promise, point = states[0]
            if len(set(states)) != 1 or code != OK or promise == 0 or promise != point[0]:
                raise RuntimeError(f"voters did not finish at one accepted position: {states}")
            extra["voter_ns_per_op"] = [thread_cost(start, end, commands)
                                        for start, end in zip(voter_before, voter_after)]
        return dict(ops_s=round(commands / seconds), seconds=round(seconds, 6),
                    main_thread_ns_per_op=thread_ns,
                    server_cpu=round(server / seconds, 3), client_cpu=round(cpu / elapsed, 3),
                    pipeline_us=times, samples=batches * opts.repeats,
                    process_io={k: final[k] - initial[k] for k in ("syscw", "wchar", "write_bytes")}, **extra)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("reference", type=Path, help="redis-server, or a second Ratdis with --baseline")
    parser.add_argument("--baseline", action="store_true", help="compare two Ratdis builds")
    parser.add_argument("--ways", type=int, choices=range(1, 17), metavar="1..16",
                        help="preload exactly this many keys per bucket")
    parser.add_argument("--key-size", type=int, metavar="4..512",
                        help="generate binary keys of this width instead of the default 12-byte labels")
    namespaces = parser.add_mutually_exclusive_group()
    namespaces.add_argument("--namespaces", type=int, metavar="N",
                            help="randomly mix N eight-byte namespace prefixes across clients")
    namespaces.add_argument("--client-namespaces", action="store_true",
                            help="assign one distinct eight-byte prefix to each client")
    parser.add_argument("--write-percent", type=int, default=10,
                        help="SET percentage for the mixed workload")
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--clients", type=int, default=16)
    parser.add_argument("--depth", type=int, default=128)
    parser.add_argument("--workload", choices=["mixed", "get", "set", "miss"], default="mixed")
    parser.add_argument("--hot-percent", type=int, default=0,
                        help="percentage of choices restricted to the hottest 1%% of keys")
    parser.add_argument("--ttl-ms", type=int, help="apply PX at preload and on every overwrite")
    parser.add_argument("--size", type=int, default=64, help="bytes per value")
    parser.add_argument("--commands", type=int, default=TRACE, help="commands per trace")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--durable", action="store_true")
    mode.add_argument("--quorum", action="store_true", help="run three colocated voters with each Ratdis owner")
    parser.add_argument("--order", choices=["round", "ready"], default="ready")
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--cpus", nargs=2, type=int, metavar=("SERVER", "CLIENT"))
    opts = parser.parse_args()
    if opts.key_size is not None and not 4 <= opts.key_size <= 512:
        parser.error("binary keys must contain between 4 and 512 bytes")
    if opts.ttl_ms is not None and opts.ttl_ms <= 0:
        parser.error("the lease duration must be positive")
    if opts.quorum and not opts.baseline:
        parser.error("--quorum requires two Ratdis builds with --baseline")
    cpus = opts.cpus or sorted(os.sched_getaffinity(0))[:2]
    key_count = 4096 * opts.ways if opts.ways else KEYS
    prefix_count = opts.clients if opts.client_namespaces else opts.namespaces
    if prefix_count is not None and (not 1 <= prefix_count <= key_count or (opts.key_size or 12) < 12):
        parser.error("require 1..keys namespaces and at least 12 bytes per key")
    if (len(set(cpus)) != 2 or opts.trials < 1 or not 1 <= opts.repeats <= 8192
            or not 1 <= opts.clients <= 128 or key_count % opts.clients != 0
            or not 1 <= opts.depth <= 4096 or not 0 <= opts.size <= 4096
            or not 0 <= opts.write_percent <= 100 or not 0 <= opts.hot_percent <= 100 or opts.commands < 1
            or opts.commands % (opts.clients * opts.depth) != 0):
        parser.error("require two CPUs, positive counts and a balanced assignment to clients")
    batches = opts.commands // opts.depth
    bound = opts.size + 128 + max(0, (opts.key_size or 12) - 12)
    if (batches > 2**20 or batches * opts.repeats > 2**24
            or bound * opts.depth > 2**20 or bound * opts.commands > 2**29):
        parser.error("reduce the depth, commands, repeats or value size to fit the native bounds")
    os.sched_setaffinity(0, {cpus[1]})
    reference = "baseline" if opts.baseline else "redis"
    bins = {"ratdis": opts.ratdis.resolve(), reference: opts.reference.resolve()}
    keys = (balanced_keys(opts.ways, opts.key_size, opts.seed, prefix_count)
            if opts.ways or opts.key_size or prefix_count else None)
    settings = {key: value for key, value in vars(opts).items() if key not in ("ratdis", "reference")}
    if opts.key_size is None:
        del settings["key_size"]
    if opts.namespaces is None:
        del settings["namespaces"]
    if not opts.client_namespaces:
        del settings["client_namespaces"]
    if not opts.quorum:
        del settings["quorum"]
    settings["keys"] = key_count
    settings["cpus"] = cpus
    with tempfile.TemporaryDirectory() as directory:
        driver = compile_driver(directory)
        hashes = {name: sha256(path.read_bytes()).hexdigest()
                  for name, path in dict(bins, driver=driver).items()}
        print(json.dumps(dict(settings=settings, sha256=hashes, kernel=platform.release(),
                              python=platform.python_version())), flush=True)
        results = {name: [] for name in bins}
        for i in range(opts.trials):
            # A client's key range must not always have the same probe length.
            shuffled = assign_keys(keys, opts.seed + i, opts.client_namespaces)
            preload, requests = generate(opts.workload, opts.depth, opts.clients, opts.seed + i,
                                         value_size=opts.size, trace=opts.commands,
                                         hot_percent=opts.hot_percent, keys=shuffled,
                                         write_percent=opts.write_percent, ttl_ms=opts.ttl_ms)
            trace = b"".join(struct.pack("!II", len(a), len(b)) + a + b for a, b in requests)
            del requests
            result = {}
            order = [reference, "ratdis"] if i % 2 == 0 else ["ratdis", reference]
            for name in order:
                entry = trial(driver, name, bins[name], cpus, opts, preload, trace, batches)
                results[name].append(entry["ops_s"])
                result[name] = entry
            print(json.dumps(dict(trial=i + 1, commands=opts.commands * opts.repeats, **result)),
                  flush=True)
            del trace, preload
        rates = {k: median(v) for k, v in results.items()}
        ratios = [x / y for x, y in zip(results["ratdis"], results[reference])]
        print(json.dumps(dict(median=rates, ratio=round(rates["ratdis"] / rates[reference], 4),
                              paired={name: round(fn(ratios), 4)
                                      for name, fn in [("min", min), ("median", median), ("max", max)]})))


if __name__ == "__main__":
    main()
