"""Cross-read and compact journals from two Ratdis builds with the same WAL format."""
from argparse import ArgumentParser
from collections import Counter
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import os
import random
import struct
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest import TestCase

from test_cache import bucket
from test_journal import FRONTIER, boundary
from wire import Client, port_number, running

CHECK = TestCase()
LONG = b"expires:\0long"
SHORT = b"expires:\0short"
LEASE = 86_400_000
BRIEF = 30


def sample():
    rng = random.Random(20261219)
    widths = [0, 1, 4, 7, 8, 9, 10, 15, 16, 23, 24, 30, 31, 32, 63, 64, 65, 127, 128, 255, 256, 511, 512]
    prefixes = [bytes(8)] + [bytes(j) + b"\xff" + bytes(7 - j) for j in range(8)] + [b"\r\n{\0}\0ab"]
    keys = {}
    counts = Counter(map(bucket, (LONG, SHORT)))
    for i in range(4096):
        width = widths[i % len(widths)]
        prefix = rng.randbytes(8) if i % 3 else prefixes[i % len(prefixes)]
        key = (prefix + rng.randbytes(width))[:width]
        b = bucket(key)
        if key in keys or key in (LONG, SHORT) or counts[b] == 16:
            continue
        keys[key] = None
        counts[b] += 1
    values = [rng.randbytes([0, 8, 22, 30, 64, 127, 4096][i % 7]) for i in range(len(keys))]
    return list(keys), values


def records(data, offset=16):
    floor = 0
    while offset < len(data):
        start, cell, deadline, kn, vn = struct.unpack_from("<IIQHH", data, offset)
        CHECK.assertEqual(start, offset)
        offset += 28
        key = data[offset:offset + kn]
        value = data[offset + kn:offset + kn + vn]
        offset += kn + vn
        if cell == 65536:
            CHECK.assertEqual((kn, vn), (0, 0))
            CHECK.assertGreater(deadline, floor)
            floor = deadline
        else:
            CHECK.assertEqual(cell // 16, bucket(key))
            yield key, value, deadline, floor
    CHECK.assertEqual(offset, len(data))


def checked(client, requests, expected):
    for i in range(0, len(requests), 32):
        CHECK.assertEqual(client.pipeline(requests[i:i + 32]), expected[i:i + 32])


def exercise(binaries, directory, keys, values):
    path = directory / "ratdis.wal"
    updated = values[::-1]
    current = [v if i % 2 else None for i, v in enumerate(updated)]
    deterministic = []
    for step in range(6):
        compact = step in (2, 4)
        before = path.stat() if step else None
        port = port_number()
        args = [binaries[step % 2], "--port", str(port), "--dir", directory,
                "--compact-at-mib", "1" if compact else "0"]
        if step == 0:
            args.append("--init")
        # running kills this process after the last acknowledged reply.
        with running(args, port), Client(port) as client:
            if step == 0:
                checked(client, [("SET", k, v) for k, v in zip(keys, values)], [b"OK"] * len(keys))
            if step == 1:
                checked(client, [("GET", k) for k in keys], values)
                checked(client, [("SET", k, v) for k, v in zip(keys, updated)], [b"OK"] * len(keys))
                checked(client, [("DEL", k) for k in keys[::2]], [1] * len(keys[::2]))
            if step == 3:
                CHECK.assertEqual(client.pipeline([("SET", LONG, "keep", "PX", LEASE),
                                                   ("SET", SHORT, "drop", "PX", BRIEF)]), [b"OK", b"OK"])
                end = time.monotonic() + 5
                while client.command("GET", SHORT) is not None:
                    CHECK.assertLess(time.monotonic(), end, "short lease did not expire")
                    time.sleep(.01)
            if step >= 3:
                CHECK.assertEqual(client.pipeline([("GET", LONG), ("GET", SHORT)]), [b"keep", None])
            checked(client, [("GET", k) for k in reversed(keys)], (current if step else values)[::-1])

        data = path.read_bytes()
        CHECK.assertEqual(os.getxattr(path, FRONTIER), boundary(len(data)))
        for binary in binaries:
            result = subprocess.run([binary, "--dir", directory, "--check"], capture_output=True, timeout=30)
            CHECK.assertEqual(result.returncode, 0, result)
            CHECK.assertTrue(path.read_bytes() == data, "--check rewrote a committed WAL")
            CHECK.assertEqual(os.getxattr(path, FRONTIER), boundary(len(data)))
        if compact:
            CHECK.assertNotEqual(before.st_ino, path.stat().st_ino, "expected restart compaction")
        if step < 3:
            deterministic.append(data)
            if step == 0:
                CHECK.assertEqual([(k, v) for k, v, _, _ in records(data)], list(zip(keys, values)))
        elif step == 3:
            # Sample times can differ between runs. Compare both deadlines
            # against their own persisted clock, then demand exact replay.
            writes = list(records(data, before.st_size))
            CHECK.assertEqual([(k, v, d - floor) for k, v, d, floor in writes],
                              [(LONG, b"keep", LEASE), (SHORT, b"drop", BRIEF)])
            expires = writes[0][2]
        else:
            timed = [(k, v, d) for k, v, d, _ in records(data) if d != 2**64 - 1]
            CHECK.assertEqual(timed, [(LONG, b"keep", expires)])
    return deterministic


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--scratch", type=Path, help="parent of two temporary data directories")
    opts = parser.parse_args()
    versions = [opts.candidate.resolve(strict=True), opts.baseline.resolve(strict=True)]
    keys, values = sample()
    with ExitStack() as stack:
        paths = [Path(stack.enter_context(TemporaryDirectory(dir=opts.scratch))) for _ in versions]
        forward = exercise(versions, paths[0], keys, values)
        reverse = exercise(versions[::-1], paths[1], keys, values)
        for stage, (first, second) in enumerate(zip(forward, reverse, strict=True)):
            CHECK.assertTrue(first == second, f"deterministic WAL differs at stage {stage}")
            print(stage, len(first), sha256(first).hexdigest())
    print(f"checked {len(keys)} binary keys, expiry and compaction in both directions")


if __name__ == "__main__":
    main()
