"""Construct the exact maximum snapshot, compact it and read every entry twice.

Allow at least 1 GiB of scratch space and 1 GiB of RAM. Use a private,
disposable directory. The server is stopped between all three generations.
"""
import argparse
from itertools import chain, count
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest

from test_journal import FRONTIER, boundary
from wire import Client, server


ROWS, WAYS = 4096, 16
COUNT = ROWS * WAYS
WIDTH = 28 + 512 + 4096
CEILING = 16 + 28 + COUNT * WIDTH
CHUNK = 32
HEAD = bytes(range(252)) * 2


def extend(h, data):
    for byte in data:
        h = ((h ^ byte) * 1099511628211) & ((1 << 64) - 1)
    return h


def populate():
    # Reuse the hash of the common prefix. Stop only when all sixteen
    # physical slots of every bucket have a different 512-byte key.
    rows = [[] for _ in range(ROWS)]
    base = extend(14695981039346656037, HEAD)
    remaining = COUNT
    for n in count():
        suffix = n.to_bytes(8, "little")
        h = extend(base, suffix)
        row = rows[(h ^ (h >> 32)) & (ROWS - 1)]
        if len(row) < WAYS:
            row.append(HEAD + suffix)
            remaining -= 1
            if not remaining:
                return list(chain.from_iterable(rows))


def value(i):
    return i.to_bytes(8, "little") * 512


def startup_high_water(pid):
    # Read the server's own high-water mark immediately after its first
    # PING. RUSAGE_CHILDREN would also include the filling process.
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    except (FileNotFoundError, PermissionError):
        return None
    for line in lines:
        if line.startswith("VmHWM:"):
            return int(line.split()[1])
    return None


class FullTable(unittest.TestCase):
    def test_exact_ceiling(self):
        keys = populate()
        self.assertEqual(CEILING, 303824940)
        start = time.monotonic()
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            path = Path(directory) / "ratdis.wal"
            args = ("--dir", directory, "--compact-at-mib")
            with server(*args, "0", "--init") as (port, _), Client(port) as client:
                client.sock.settimeout(60)
                self.assertEqual(client.command("SET", keys[0], value(0), "EX", 86400), b"OK")
                for lo in range(1, COUNT, CHUNK):
                    batch = [("SET", keys[i], value(i)) for i in range(lo, min(COUNT, lo + CHUNK))]
                    self.assertEqual(client.pipeline(batch), [b"OK"] * len(batch))
                self.assertEqual(path.stat().st_size, CEILING)
                self.assertEqual(client.command("SET", "extra", "x"), b"OOM bucket full")
                self.assertEqual(client.command("SET", keys[-1], value(COUNT)), b"OK")
                self.assertEqual(path.stat().st_size, CEILING + WIDTH)
            with path.open("rb") as wal:
                wal.seek(16 + 28 + 8)
                deadline, = struct.unpack("<Q", wal.read(8))
                self.assertGreater(deadline, 0)
                self.assertLessEqual(deadline, (1 << 63) - 1)
            written = time.monotonic()
            timings = []
            for interval in ["1", "0"]:
                before = time.monotonic()
                with server(*args, interval, startup_timeout=150) as (port, proc), Client(port) as client:
                    ready = time.monotonic()
                    peak = startup_high_water(proc.pid)
                    verification = time.monotonic()
                    self.assertEqual(path.stat().st_size, CEILING)
                    self.assertEqual(os.getxattr(path, FRONTIER), boundary(CEILING))
                    self.assertFalse(path.with_name("ratdis.wal.next").exists())
                    with path.open("rb") as wal:
                        wal.seek(16 + 28 + 8)
                        self.assertEqual(wal.read(8), struct.pack("<Q", deadline))
                    for lo in range(0, COUNT, CHUNK):
                        got = client.pipeline([("GET", key) for key in keys[lo:lo + CHUNK]])
                        for i, payload in enumerate(got, lo):
                            self.assertEqual(payload, value(COUNT if i == COUNT - 1 else i), i)
                    timings.append({"restart_s": round(ready - before, 3),
                                    "startup_peak_kib": peak,
                                    "verify_s": round(time.monotonic() - verification, 3)})
            print(json.dumps({"entries": COUNT, "bytes": CEILING, "fill_s": round(written - start, 3),
                              "compaction": timings[0], "reopen": timings[1]}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scratch", type=Path)
    FullTable.scratch = parser.parse_args().scratch
    unittest.main(argv=["full_table.py"])
