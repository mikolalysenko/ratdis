#!/usr/bin/env python3
"""Compare complete Redis slot queries and WAL recovery on two Ratdis binaries."""
import argparse
import binascii
import hashlib
import json
import os
from pathlib import Path
import random
import resource
import socket
import subprocess
import tempfile
import time

from compare import check, frame, running
from native import main_thread_time
from test_cluster import free_range
from test_journal import FRONTIER, boundary
from wire import Client, port_number


def child_cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def slot_batches(n, seed):
    # Uninterpreted binary keys, no braces. The scan must visit the last byte.
    rng = random.Random(seed)
    batches = []
    for _ in range(16):
        keys = [rng.randbytes(n).replace(b"{", b"\x00") for _ in range(128)]
        send = b"".join(frame("CLUSTER", "KEYSLOT", k) for k in keys)
        expected = b"".join(b":%d\r\n" % (binascii.crc_hqx(k, 0) % 16384) for k in keys)
        batches.append((send, expected))
    return batches


def slots(binary, pin, batches, repeats):
    before = child_cpu()
    base = free_range(2)
    argv = [binary, "--port", str(base), "--cluster", str(base), "2"]
    with running(argv, base, preexec_fn=pin) as proc:
        with socket.create_connection(("127.0.0.1", base), timeout=10) as sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            for turn in range(repeats + 1):
                if turn == 1:
                    cpu_start = main_thread_time(proc.pid)
                    start = time.monotonic()
                for request, response in batches:
                    sock.sendall(request)
                    check(sock, response)
            elapsed = time.monotonic() - start
            cpu_end = main_thread_time(proc.pid)
    requests = 128 * len(batches) * repeats
    thread_ns = None
    if cpu_start is not None and cpu_end is not None and cpu_end > cpu_start:
        thread_ns = round((cpu_end - cpu_start) / requests, 2)
    return dict(seconds=elapsed, cpu_seconds=child_cpu() - before, ops_per_sec=requests / elapsed,
                main_thread_ns_per_op=thread_ns)


def populate(binary, pin, directory, blocks):
    port = port_number()
    argv = [binary, "--port", str(port), "--dir", directory, "--init"]
    with running(argv, port, preexec_fn=pin), Client(port) as c:
        c.sock.settimeout(60)
        for i in range(blocks):
            # Repeated overwrites keep capacity and allocation costs stable.
            value = i.to_bytes(4, "little") * 1024
            c.sock.sendall(frame("SET", "key", value) * 32)
            check(c.sock, b"+OK\r\n" * 32)
    path = Path(directory) / "ratdis.wal"
    if path.stat().st_size != 16 + blocks * 32 * (28 + 3 + 4096):
        raise AssertionError("unexpected WAL length")
    return path, value


def recovery(binary, pin, path, last, restart):
    before = child_cpu()
    argv = [binary, "--dir", str(path.parent)]
    start = time.monotonic()
    if restart:
        port = port_number()
        with running([*argv, "--port", str(port)], port, preexec_fn=pin, startup_timeout=120):
            ready = time.monotonic()
            with Client(port) as c:
                if c.command("GET", "key") != last:
                    raise AssertionError("wrong value after replay")
    else:
        subprocess.run([*argv, "--check"], preexec_fn=pin, capture_output=True,
                       timeout=120, check=True)
        ready = time.monotonic()
    return dict(seconds=ready - start, cpu_seconds=child_cpu() - before,
                wal_bytes=path.stat().st_size)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("baseline", type=Path)
    p.add_argument("candidate", type=Path)
    p.add_argument("--scratch", type=Path, help="scratch volume for temporary WAL and restart copy")
    p.add_argument("--trials", type=int, default=6)
    p.add_argument("--blocks", type=int, default=512, help="32 overwrites of a 4 KiB value per block")
    p.add_argument("--repeats", type=int, default=128, help="2,048 timed KEYSLOT requests per repeat")
    p.add_argument("--seed", type=int, default=101)
    p.add_argument("--only", choices=("slots", "wal"), help="run one group of cases")
    args = p.parse_args()
    if not (0 < args.blocks <= 4000 and args.repeats > 0 and args.trials > 0):
        p.error("use 1–4000 blocks and positive trial and repeat counts")
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 2:
        p.error("two logical CPUs required")
    os.sched_setaffinity(0, {cpus[1]})

    def pin():
        os.sched_setaffinity(0, {cpus[0]})

    binaries = (args.baseline.resolve(), args.candidate.resolve())
    digests = [hashlib.sha256(path.read_bytes()).hexdigest() for path in binaries]
    keys = {n: slot_batches(n, args.seed) for n in (12, 64, 512)}
    print(json.dumps(dict(sha256=digests, server_cpu=cpus[0], client_cpu=cpus[1],
                          seed=args.seed, blocks=args.blocks, repeats=args.repeats, trials=args.trials)), flush=True)
    with tempfile.TemporaryDirectory(dir=args.scratch) as directory:
        cases = list(keys) if args.only != "wal" else []
        if args.only != "slots":
            cases.extend(["check", "restart"])
            path, last = populate(binaries[0], pin, directory, args.blocks)
            with path.open("rb") as f:
                original = hashlib.file_digest(f, "sha256").digest()
            frontier = boundary(path.stat().st_size)
        for trial in range(args.trials):
            for case in cases:
                results = {}
                for i in (trial % 2, 1 - trial % 2):
                    binary = binaries[i]
                    if case in keys:
                        stats = slots(binary, pin, keys[case], args.repeats)
                    else:
                        stats = recovery(binary, pin, path, last, case == "restart")
                        if os.getxattr(path, FRONTIER) != frontier:
                            raise AssertionError("recovery changed committed length")
                        with path.open("rb") as f:
                            if hashlib.file_digest(f, "sha256").digest() != original:
                                raise AssertionError("recovery changed WAL data")
                    results[("baseline", "candidate")[i]] = stats
                speedup = results["baseline"]["seconds"] / results["candidate"]["seconds"]
                print(json.dumps(dict(trial=trial, case=case, speedup=speedup, **results)), flush=True)


if __name__ == "__main__":
    main()
