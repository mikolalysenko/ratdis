"""Colliding controls, deleted positions and row movement under compaction."""
from pathlib import Path
import random
import struct
import time
from tempfile import TemporaryDirectory
import unittest

from test_cache import bucket, colliders
from wire import Client, Error, server


def tag(key):
    h = 14695981039346656037
    for byte in key:
        h = ((h ^ byte) * 1099511628211) & ((1 << 64) - 1)
    return max(1, ((h ^ (h >> 32)) >> 16) & 255)


class LookupFilter(unittest.TestCase):
    def test_prefix_hits_and_misses_keep_replay_addresses(self):
        # Start at the all-zero seed. Vary each byte of the prefix in turn
        # while preserving the suffix, then change the suffix independently.
        zero = bytes(8)
        prefixes = [zero[:i] + b"\xff" + zero[i + 1:] for i in range(8)]
        keys = [zero, zero + b"\x00", zero[:7], b""]
        for p in prefixes:
            keys.extend([p, p + b"\x00", p + bytes(504)])
        values = {k: i.to_bytes(2, "big") for i, k in enumerate(keys)}
        reads = [zero]
        for p in prefixes:
            reads.extend([p, zero, p, p + b"\x01", zero[:7], p + bytes(504), p + b"\x00"])
        with TemporaryDirectory() as directory:
            args = ["--dir", directory, "--compact-at-mib", "0"]
            with server(*args, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("SET", k, values[k]) for k in keys]), [b"OK"] * len(keys))
                self.assertEqual(c.pipeline([("GET", k) for k in reads]), [values.get(k) for k in reads])
            # Check each physical address against the whole-key reference.
            data = Path(directory, "ratdis.wal").read_bytes()
            offset = 16
            for k in keys:
                start, cell = struct.unpack_from("<II", data, offset)
                self.assertEqual((start, cell // 16), (offset, bucket(k)))
                offset += 28 + len(k) + len(values[k])
            self.assertEqual(offset, len(data))
            # Replay hashes whole keys independently of the command accelerator.
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", k) for k in reversed(reads)]),
                                 [values.get(k) for k in reversed(reads)])
                self.assertEqual(c.pipeline([("DEL", k) for k in reversed(keys)]), [1] * len(keys))
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", k) for k in reads]), [None] * len(reads))

    def test_binary_key_boundaries_and_replay(self):
        # Prefixes, embedded CRLF and zero bytes must survive both storage forms.
        data = bytes(range(256)) * 2
        keys = [data[:n] for n in (0, 1, 7, 8, 15, 16, 21, 22, 23, 24, 30, 31, 32, 63, 511, 512)]
        values = [bytes([i]) * (64 if i % 2 else 4096) for i in range(len(keys))]
        queries = [("GET", k) for k in keys]
        with TemporaryDirectory() as directory:
            args = ["--dir", directory, "--compact-at-mib", "0"]
            with server(*args, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("SET", k, v) for k, v in zip(keys, values)]),
                                 [b"OK"] * len(keys))
                self.assertEqual(c.pipeline(queries), values)
                newer = list(reversed(values))
                self.assertEqual(c.pipeline([("SET", k, v, "GET") for k, v in zip(keys, newer)]),
                                 values)
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline(queries), newer)
                self.assertEqual(c.pipeline([("DEL", k) for k in keys]), [1] * len(keys))
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline(queries), [None] * len(keys))

    def test_reuse_one_expired_position_across_key_sizes(self):
        guards = colliders(17)
        short, extra = guards[15:]
        guards = guards[:15]
        first, second, last = [bytes(range(254)) * 2 + n.to_bytes(4, "little")
                               for n in (7072, 8732, 8963)]
        keys = [first, short, second, last]
        self.assertEqual({bucket(k) for k in keys}, {0})
        # Keep fifteen positions live. Reuse the same hole across both storage
        # forms, then replace one 512-byte key with another sharing 508 bytes.
        with TemporaryDirectory() as directory:
            args = ["--dir", directory, "--compact-at-mib", "0"]
            with server(*args, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("SET", k, k) for k in guards]), [b"OK"] * 15)
                for key in keys[:-1]:
                    self.assertEqual(c.command("SET", key, bytes(4096), "PX", 10), b"OK")
                    time.sleep(.035)
                    self.assertIsNone(c.command("GET", key))
                self.assertEqual(c.command("SET", last, bytes(64)), b"OK")
                self.assertIsInstance(c.command("SET", extra, b"no space"), Error)
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", k) for k in guards + keys]),
                                 guards + [None, None, None, bytes(64)])
                self.assertIsInstance(c.command("SET", extra, b"no space"), Error)

    def test_all_sixteen_candidates_require_exact_keys(self):
        # These keys all map to bucket zero. The two raw tags 0 and 1
        # share the normalized tag 1, so every lane needs full equality.
        numbers = [645169, 1025883, 1243090, 2029044, 2497963, 2610645, 3008408,
                   3768226, 4660106, 5244390, 5935051, 6081477, 6627228, 7678855,
                   7717268, 8384922, 8386453]
        keys = [n.to_bytes(4, "little") for n in numbers]
        self.assertEqual({(bucket(k), tag(k)) for k in keys}, {(0, 1)})
        with TemporaryDirectory() as directory, \
                server("--dir", directory, "--init") as (port, _), Client(port) as c:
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
        # A fingerprint derived from a zero byte remains visible after
        # controls shift, even when every earlier vacancy is reused.
        key = (1243090).to_bytes(4, "little")
        self.assertEqual((bucket(key), tag(key)), (0, 1))
        keys[-1] = key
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

    def test_lease_refresh_preserves_expired_identity_and_other_lanes(self):
        # Change a minimum, invalidate it, then expose another minimum in
        # a full row. A new key can reuse any hole. An expired key must
        # reuse its own position even when a later lane is also vacant.
        keys = colliders(18)
        with TemporaryDirectory() as directory:
            args = ["--dir", directory]
            with server(*args, "--init") as (port, _), Client(port) as c:
                fill = [("SET", k, k, "EX", 600) for k in keys[:16]]
                self.assertEqual(c.pipeline(fill), [b"OK"] * 16)
                self.assertIsInstance(c.command("SET", keys[16], b"full"), Error)
                self.assertEqual(c.pipeline([("SET", keys[i], keys[i], "PX", 10)
                                             for i in (2, 5, 12)]), [b"OK"] * 3)
                self.assertEqual(c.command("SET", keys[5], b"renewed", "EX", 600), b"OK")
                time.sleep(.035)
                self.assertEqual(c.pipeline([("GET", keys[5]), ("GET", keys[2]), ("GET", keys[12])]),
                                 [b"renewed", None, None])
                self.assertEqual(c.pipeline([("SET", keys[2], b"again", "EX", 600),
                                             ("SET", keys[16], b"fresh")]), [b"OK"] * 2)
                self.assertIsInstance(c.command("SET", keys[17], b"full"), Error)
                self.assertEqual(c.command("SET", keys[15], b"last", "PX", 10), b"OK")
                time.sleep(.035)
                self.assertEqual(c.command("SET", keys[17], b"last"), b"OK")
            expected = list(keys)
            expected[2], expected[5], expected[12], expected[15] = b"again", b"renewed", None, None
            expected[16:] = [b"fresh", b"last"]
            with server(*args) as (port, _), Client(port) as c:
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
