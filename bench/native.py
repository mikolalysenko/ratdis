#!/usr/bin/env python3
"""Paired, reply-checked native client. Each latency covers one complete pipeline."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import socket
from statistics import median
import struct
import subprocess
import tempfile

from compare import KEYS, TRACE, check, cpu_seconds, generate, port_number, running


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


def trial(driver, name, config, cpus, opts, preload, trace, batches):
    port = port_number()
    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        args = [str(config), "--port", str(port)]
        if name == "redis":
            args += ["--bind", "127.0.0.1", "--save", "", "--io-threads", "1",
                     "--appendonly", "yes" if opts.durable else "no"]
            if opts.durable:
                args += ["--appendfsync", "always", "--auto-aof-rewrite-percentage", "0"]
        elif opts.durable:
            args += ["--dir", directory, "--init"]
        proc = stack.enter_context(running(args, port, cwd=directory,
                                   preexec_fn=lambda: os.sched_setaffinity(0, {cpus[0]})))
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
                load.stdin.write(b"!")
                load.stdin.flush()
                elapsed, cpu = map(int, load.stdout.readline().split())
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
        if proc.poll() is not None:
            raise RuntimeError(f"{name} stopped during measurement")
        seconds = elapsed / 1e9
        times = dict(zip(["p50", "p95", "p99", "p999", "max"], latency))
        return dict(ops_s=round(opts.commands * opts.repeats / seconds), seconds=round(seconds, 6),
                    server_cpu=round(server / seconds, 3), client_cpu=round(cpu / elapsed, 3),
                    pipeline_us=times, samples=batches * opts.repeats,
                    process_io={k: final[k] - initial[k] for k in ("syscw", "wchar", "write_bytes")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("redis", type=Path)
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--clients", type=int, default=16)
    parser.add_argument("--depth", type=int, default=128)
    parser.add_argument("--workload", choices=["mixed", "get", "set", "miss"], default="mixed")
    parser.add_argument("--hot-percent", type=int, default=0,
                        help="percentage of choices restricted to the hottest 1%% of keys")
    parser.add_argument("--size", type=int, default=64, help="bytes per value")
    parser.add_argument("--commands", type=int, default=TRACE, help="commands per trace")
    parser.add_argument("--durable", action="store_true")
    parser.add_argument("--order", choices=["round", "ready"], default="ready")
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--cpus", nargs=2, type=int, metavar=("SERVER", "CLIENT"))
    opts = parser.parse_args()
    cpus = opts.cpus or sorted(os.sched_getaffinity(0))[:2]
    if (len(set(cpus)) != 2 or opts.trials < 1 or not 1 <= opts.repeats <= 8192
            or not 1 <= opts.clients <= 128 or KEYS % opts.clients != 0
            or not 1 <= opts.depth <= 4096 or not 0 <= opts.size <= 4096
            or not 0 <= opts.hot_percent <= 100 or opts.commands < 1
            or opts.commands % (opts.clients * opts.depth) != 0):
        parser.error("require two CPUs, positive counts and a balanced assignment to clients")
    batches = opts.commands // opts.depth
    if (batches > 2**20 or batches * opts.repeats > 2**24
            or (opts.size + 128) * opts.depth > 2**20
            or (opts.size + 128) * opts.commands > 2**29):
        parser.error("reduce the depth, commands, repeats or value size to fit the native bounds")
    os.sched_setaffinity(0, {cpus[1]})
    bins = {"ratdis": opts.ratdis.resolve(), "redis": opts.redis.resolve()}
    settings = {key: value for key, value in vars(opts).items() if key not in bins}
    settings["cpus"] = cpus
    with tempfile.TemporaryDirectory() as directory:
        driver = compile_driver(directory)
        hashes = {name: sha256(path.read_bytes()).hexdigest()
                  for name, path in dict(bins, driver=driver).items()}
        print(json.dumps(dict(settings=settings, sha256=hashes, kernel=platform.release(),
                              python=platform.python_version())), flush=True)
        results = {name: [] for name in bins}
        for i in range(opts.trials):
            preload, requests = generate(opts.workload, opts.depth, opts.clients, opts.seed + i,
                                         value_size=opts.size, trace=opts.commands,
                                         hot_percent=opts.hot_percent)
            trace = b"".join(struct.pack("!II", len(a), len(b)) + a + b for a, b in requests)
            del requests
            result = {}
            order = ["redis", "ratdis"] if i % 2 == 0 else ["ratdis", "redis"]
            for name in order:
                entry = trial(driver, name, bins[name], cpus, opts, preload, trace, batches)
                results[name].append(entry["ops_s"])
                result[name] = entry
            print(json.dumps(dict(trial=i + 1, commands=opts.commands * opts.repeats, **result)),
                  flush=True)
            del trace, preload
        rates = {k: median(v) for k, v in results.items()}
        print(json.dumps(dict(median=rates, ratio=round(rates["ratdis"] / rates["redis"], 4))))


if __name__ == "__main__":
    main()
