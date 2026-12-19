#!/usr/bin/env python3
"""Measure checked APPEND replies and replay for temporary single voters on Linux."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import random
import resource
import socket
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from native import balanced_keys, main_thread_time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_journal import crc32c
from test_recovery import encode
from votes import APPEND, FETCH, HEAD, INSTALL, OK, PREPARE, Voter, bootstrap, wal
from wire import port_number


def trace(ways, batch, batches, seed, finite):
    """One complete, densely packed snapshot, then random existing-key updates."""
    keys = balanced_keys(ways)
    rng = random.Random(seed)
    deadline = 2**63 - 1 if finite else 2**64 - 1
    image = bytearray(wal())
    for i, key in enumerate(keys):
        image += encode(len(image), i % ways, key, rng.randbytes(8), deadline)

    blocks = []
    at = len(image)
    for _ in range(batches):
        block = bytearray()
        for _ in range(batch):
            i = rng.randrange(len(keys))
            block += encode(at + len(block), i % ways, keys[i], rng.randbytes(8), deadline)
        blocks.append((bytes(block), crc32c(block)))
        at += len(block)
    return bytes(image), blocks


def cpu_time_ns():
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return round((used.ru_utime + used.ru_stime) * 1e9)


def trial(binary, image, blocks, records, cpu):
    def pin():
        os.sched_setaffinity(0, {cpu})

    with tempfile.TemporaryDirectory() as work:
        paths = [Path(work, str(i)) for i in range(3)]
        for path in paths:
            path.mkdir(mode=0o700)
        group = bootstrap(paths, binary=binary)
        voter = Voter(paths[0], port_number(), group=group, binary=binary)
        start = (1, 0, len(image))
        end = start
        packets = []
        for block, checksum in blocks:
            packet = voter.packet(APPEND, 1, end, block, checksum=checksum)
            end = (1, 0, end[2] + len(block))
            packets.append((packet, voter.packet(OK, 1, end)))

        with voter.running(preexec_fn=pin) as proc:
            if voter.ask(PREPARE, 1) != (OK, 1, (0, 0, 16), 0, b""):
                raise RuntimeError("PREPARE failed")
            if voter.ask(INSTALL, 1, start, image) != (OK, 1, start, 0, b""):
                raise RuntimeError("INSTALL failed")
            with socket.create_connection(("127.0.0.1", voter.port), timeout=10) as sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with sock.makefile("rb") as stream:
                    before = main_thread_time(proc.pid)
                    then = perf_counter_ns()
                    for packet, reply in packets:
                        sock.sendall(packet)
                        if stream.read(HEAD.size) != reply:
                            raise RuntimeError("unexpected APPEND reply")
                    elapsed = perf_counter_ns() - then
                    after = main_thread_time(proc.pid)
            contents = image + b"".join(block for block, _ in blocks)
            if voter.ask(FETCH, 1, end) != (OK, 1, end, 0, contents):
                raise RuntimeError("FETCH did not return the exact accepted log")

        # The voter was killed with the acknowledged file still in place.
        before_check = cpu_time_ns()
        then = perf_counter_ns()
        subprocess.run([*voter.args(), "--check"], check=True, capture_output=True,
                       preexec_fn=pin, timeout=15)
        check_time = perf_counter_ns() - then
        check_cpu = cpu_time_ns() - before_check
        with voter.running(preexec_fn=pin):
            if voter.ask(FETCH, 1, end) != (OK, 1, end, 0, contents):
                raise RuntimeError("reopened voter lost or changed acknowledged bytes")
        cpu_ns = None
        if before is not None and after is not None and after > before:
            cpu_ns = round((after - before) / records, 2)
        return dict(records_s=round(records * 1e9 / elapsed),
                    main_thread_ns_per_record=cpu_ns,
                    check_ms=round(check_time / 1e6, 3),
                    check_cpu_ms=round(check_cpu / 1e6, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--ways", type=int, choices=range(1, 17), default=16, metavar="1..16")
    parser.add_argument("--records", type=int, default=4096, help="records per APPEND")
    parser.add_argument("--batches", type=int, default=16)
    parser.add_argument("--trials", type=int, default=6)
    parser.add_argument("--seed", type=int, default=20261219)
    parser.add_argument("--finite", action="store_true", help="set finite deadlines on all records")
    parser.add_argument("--cpus", nargs=2, type=int, metavar=("SERVER", "CLIENT"))
    opts = parser.parse_args()
    cpus = opts.cpus or sorted(os.sched_getaffinity(0))[:2]
    count = opts.records * opts.batches
    if (len(set(cpus)) != 2 or opts.trials <= 0 or not 1 <= opts.records <= 1048576 // 48
            or opts.batches <= 0 or count > 2**18):
        parser.error("use two CPUs, positive counts, ≤1 MiB per batch and ≤262,144 records in total")
    os.sched_setaffinity(0, {cpus[1]})
    binaries = {key: path.resolve() for key, path in
                (("candidate", opts.candidate), ("baseline", opts.baseline))}
    settings = {k: v for k, v in vars(opts).items() if k not in binaries}
    settings["cpus"] = cpus
    hashes = {k: sha256(path.read_bytes()).hexdigest() for k, path in binaries.items()}
    image, blocks = trace(opts.ways, opts.records, opts.batches, opts.seed, opts.finite)
    print(json.dumps(dict(settings=settings, sha256=hashes, kernel=platform.release(),
                          python=platform.python_version(), image_bytes=len(image),
                          append_bytes=sum(len(b) for b, _ in blocks))), flush=True)

    ratios = []
    for i in range(opts.trials):
        order = ["baseline", "candidate"] if i % 2 == 0 else ["candidate", "baseline"]
        pair = {key: trial(binaries[key], image, blocks, count, cpus[0]) for key in order}
        ratio = pair["candidate"]["records_s"] / pair["baseline"]["records_s"]
        ratios.append(ratio)
        print(json.dumps(dict(trial=i + 1, ratio=round(ratio, 4), **pair)), flush=True)
    print(json.dumps(dict(paired={name: round(fn(ratios), 4)
                                  for name, fn in [("min", min), ("median", median), ("max", max)]})))


if __name__ == "__main__":
    main()
