"""Colliding controls, deleted positions and row movement under compaction."""
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from test_cache import bucket, colliders
from wire import Client, Error, server


def tag(key):
    h = 14695981039346656037
    for byte in key:
        h = ((h ^ byte) * 1099511628211) & ((1 << 64) - 1)
    return (h >> 16) & 255


class LookupFilter(unittest.TestCase):
    def test_all_sixteen_candidates_require_exact_keys(self):
        # Enumerating 4-byte little-endian integers in bucket 0 gives this
        # first group of 17 equal 8-bit tags. Keep discovery out of CI.
        numbers = [498151, 1054737, 1060926, 1276845, 1886795, 2389935, 4119013,
                   4539179, 4963100, 6194352, 6565447, 6578042, 7838408, 8616086,
                   8658220, 8757704, 9829810]
        keys = [n.to_bytes(4, "little") for n in numbers]
        self.assertEqual({(bucket(k), tag(k)) for k in keys}, {(0, 98)})
        with server() as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", k, k) for k in keys[:16]]), [b"OK"] * 16)
            self.assertIsInstance(c.command("SET", keys[16], b"wrong"), Error)
            self.assertEqual(c.pipeline([("GET", k) for k in keys]), keys[:16] + [None])
            self.assertEqual(c.pipeline([("DEL", keys[0]), ("SET", keys[15], b"same"),
                                         ("SET", keys[16], b"hole"), ("GET", keys[0])]),
                             [1, b"OK", b"OK", None])
            self.assertEqual(c.pipeline([("GET", k) for k in keys[1:]]),
                             keys[1:15] + [b"same", b"hole"])

    def test_control_movement_and_replay(self):
        keys = colliders(16)
        # Zero is also the control for cleared cells and finite deadlines.
        zero = (227617).to_bytes(4, "little")
        self.assertEqual((bucket(zero), tag(zero)), (0, 0))
        keys[-1] = zero
        holes = [0, 4, 10, 14]
        expected = [None if i in holes else k for i, k in enumerate(keys)]
        with TemporaryDirectory() as directory:
            args = ["--dir", directory]
            path = Path(directory, "ratdis.wal")
            with server(*args, "--init", "--compact-at-mib", "0") as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("SET", k, k) for k in keys]), [b"OK"] * 16)
                self.assertEqual(c.pipeline([("DEL", keys[i]) for i in holes]), [1] * len(holes))
                self.assertEqual(c.command("SET", keys[6], keys[6], "EX", 86400), b"OK")
                self.assertEqual(c.pipeline([("SET", "pad", bytes(4096))] * 256), [b"OK"] * 256)
            self.assertGreater(path.stat().st_size, 1 << 20)
            for limit in ("1", "0"):
                with server(*args, "--compact-at-mib", limit) as (port, _), Client(port) as c:
                    self.assertEqual(c.pipeline([("GET", k) for k in keys]), expected)
                    self.assertLess(path.stat().st_size, 8192)
                    if limit == "1":
                        for i in holes:
                            self.assertEqual(c.command("SET", keys[i], keys[i]), b"OK")
                            expected[i] = keys[i]
                        self.assertEqual(c.command("SET", keys[6], keys[6]), b"OK")
                        self.assertEqual(c.pipeline([("GET", k) for k in keys]), expected)

    def test_churn_in_one_bucket_survives_repeated_restarts(self):
        rng = random.Random(20261219)
        keys = colliders(24) + [(227617).to_bytes(4, "little")]
        self.assertEqual(len(set(keys)), len(keys))
        state = {}
        with TemporaryDirectory() as directory:
            for boot in range(4):
                args = ["--dir", directory, "--compact-at-mib", "1"]
                if boot == 0:
                    args.append("--init")
                with server(*args) as (port, _), Client(port) as c:
                    self.assertEqual(c.pipeline([("GET", k) for k in keys]),
                                     [state.get(k) for k in keys])
                    for _ in range(8):
                        commands, replies = [], []
                        for _ in range(64):
                            k = rng.choice(keys)
                            op = rng.randrange(5)
                            if op == 0:
                                commands.append(("GET", k))
                                replies.append(state.get(k))
                            elif op == 1:
                                commands.append(("DEL", k))
                                replies.append(int(k in state))
                                state.pop(k, None)
                            else:
                                value = rng.randbytes(rng.choice([0, 1, 7, 63, 256, 4096]))
                                expiry = ("EX", 86400) if op == 2 else ()
                                commands.append(("SET", k, value, *expiry))
                                if k not in state and len(state) == 16:
                                    replies.append(Error(b"OOM bucket full"))
                                else:
                                    state[k] = value
                                    replies.append(b"OK")
                        self.assertEqual(c.pipeline(commands), replies)
                    self.assertEqual(c.pipeline([("GET", k) for k in keys]),
                                     [state.get(k) for k in keys])
