#!/usr/bin/env python3
"""Cross-check pipelined SET and GET using Redis's own benchmark client."""
from argparse import ArgumentParser
import csv
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import tempfile

from compare import KEYS, check
from wire import Client, frame, port_number, running


def measure(name, binary, tool, cpu):
    max_attempts = 4 if name == "ratdis" else 1
    for attempt in range(max_attempts):
        try:
            result = _measure_once(name, binary, tool, cpu)
            if attempt:
                result["oom_restarts"] = attempt
            return result
        except ValueError as exc:
            if attempt + 1 < max_attempts and "-OOM bucket full" in str(exc):
                continue
            raise


def _measure_once(name, binary, tool, cpu):
    port = port_number()
    argv = [str(binary), "--port", str(port)]
    if name == "redis":
        argv += ["--bind", "127.0.0.1", "--io-threads", "1", "--save", "",
                 "--appendonly", "no"]
    keys = [b"key:%012d" % i for i in range(KEYS)]
    with tempfile.TemporaryDirectory() as directory, running(
            argv, port, cwd=directory, preexec_fn=lambda: os.sched_setaffinity(0, {cpu})):
        # Stock -r uses 12 decimal digits. Preload all keys for hit-only GETs.
        with Client(port) as c:
            for i in range(0, KEYS, 128):
                block = b"".join(frame("SET", k, b"x" * 64) for k in keys[i:i+128])
                c.sock.sendall(block)
                check(c.sock, b"+OK\r\n" * 128)
        args = [str(tool), "-p", str(port), "-c", "16", "-P", "128", "-d", "64",
                "-r", str(KEYS), "-t", "set,get", "--csv", "-n"]
        for count in [163840, 3276800]:
            result = subprocess.run([*args, str(count)], cwd=directory, text=True,
                                    capture_output=True, check=True, timeout=120)
            # ratdis has no CONFIG command. Redis can still run both tests.
            if result.stderr.strip() not in ("", "WARNING: Could not fetch server CONFIG"):
                raise RuntimeError(result.stderr)
        table = {r["test"]: round(float(r["rps"])) for r in csv.DictReader(StringIO(result.stdout))}
        if set(table) != {"SET", "GET"}:
            raise ValueError(result.stdout[:200])
        with Client(port) as c:
            for i in range(0, KEYS, 128):
                values = c.pipeline([("GET", k) for k in keys[i:i+128]])
                if any(type(v) is not bytes or len(v) != 64 for v in values):
                    raise ValueError("missing or invalid key after benchmark")
        return table


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("redis_src", type=Path, help="directory with redis-server and redis-benchmark")
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--cpus", nargs=2, type=int, metavar=("SERVER", "CLIENT"))
    args = parser.parse_args()
    cpus = args.cpus or sorted(os.sched_getaffinity(0))[:2]
    if len(set(cpus)) != 2 or args.trials < 1:
        parser.error("need two CPUs and at least one trial")
    os.sched_setaffinity(0, {cpus[1]})
    tool = args.redis_src.resolve() / "redis-benchmark"
    bins = dict(ratdis=args.ratdis.resolve(), redis=args.redis_src.resolve() / "redis-server")
    hashes = {k: sha256(p.read_bytes()).hexdigest() for k, p in dict(**bins, tool=tool).items()}
    print(json.dumps(dict(sha256=hashes, cpus=cpus)), flush=True)
    results = []
    for i in range(args.trials):
        order = ["ratdis", "redis"] if i % 2 == 0 else ["redis", "ratdis"]
        row = {name: measure(name, bins[name], tool, cpus[0]) for name in order}
        results.append(row)
        print(json.dumps(dict(trial=i+1, **row)), flush=True)
    for cmd in ["SET", "GET"]:
        m = {name: median(r[name][cmd] for r in results) for name in bins}
        print(json.dumps(dict(workload=cmd, median=m, ratio=round(m["ratdis"] / m["redis"], 4))))


if __name__ == "__main__":
    main()
