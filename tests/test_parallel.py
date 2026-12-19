"""Projection of fixed, persistent single-key workloads onto owner queues."""
from contextlib import ExitStack
from pathlib import Path
import random
import tempfile
import unittest

from test_cache import bucket
from test_cluster import free_range, slot
from wire import Client, server


def group(owner):
    # Saturate one local bucket with a fixed tag. The next key is
    # rejected, then succeeds when a DEL makes one lane available.
    tag = next(b"{queue%d}" % n for n in range(256) if slot(b"{queue%d}" % n) * 3 // 16384 == owner)
    rows = {}
    for n in range(250000):
        key = tag + n.to_bytes(4, "little")
        keys = rows.setdefault(bucket(key), [])
        keys.append(key)
        if len(keys) == 17:
            return keys
    raise AssertionError("no complete bucket")


class Parallel(unittest.TestCase):
    def test_order_preserving_shuffle_and_missing_owner(self):
        keys = [group(i) for i in range(3)]
        scripts = []
        answers = []
        for i, row in enumerate(keys):
            values = [bytes([i, j, 0, 13, 10, 255]) for j in range(17)]
            scripts.append([("SET", k, v) for k, v in zip(row, values)] + [
                ("GET", row[16]), ("DEL", row[3]), ("SET", row[16], values[16]),
                ("GET", row[3]), ("GET", row[16]), ("GETDEL", row[10]),
                ("UNLINK", row[10]), ("GET", row[0])])
            answers.append([b"OK"] * 16 + [b"OOM bucket full", None, 1, b"OK",
                                             None, values[16], values[10], 0, values[0]])

        def execute(order):
            with tempfile.TemporaryDirectory() as root:
                owners = sorted(set(order))
                paths = {i: Path(root) / str(i) for i in owners}
                replies = {i: [] for i in owners}
                with ExitStack() as stack:
                    base = free_range(3)
                    clients = {}
                    for i in owners:
                        paths[i].mkdir(mode=0o700)
                        stack.enter_context(server("--dir", paths[i], "--init",
                                                   "--cluster", str(base), "3", port=base + i))
                        clients[i] = stack.enter_context(Client(base + i))
                    for i in order:
                        cmd = scripts[i][len(replies[i])]
                        replies[i].append(clients[i].command(*cmd))
                # Persistent-only actions emit no sampled clock values.
                # The entire committed file can therefore be compared.
                return {i: (replies[i], (paths[i] / "ratdis.wal").read_bytes()) for i in owners}

        order = [i for i, script in enumerate(scripts) for _ in script]
        serial = execute(order)
        for i in range(3):
            self.assertEqual(serial[i][0], answers[i])
        random.Random(20261219).shuffle(order)
        self.assertEqual(execute(order), serial)
        self.assertEqual(execute([i for i in order if i != 1]), {i: serial[i] for i in (0, 2)})
