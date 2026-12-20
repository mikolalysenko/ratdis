"""Conditional SET, retained deadlines and the old-value reply."""
import ctypes
from concurrent.futures import ThreadPoolExecutor
import itertools
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest

from test_cache import colliders
from test_cluster import free_range, moved, slot
from test_journal import FRONTIER, boundary, fail_sync
from test_release import cli
from wire import Client, Error, SERVER, frame, port_number, redis, running, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")


class SetOptions(unittest.TestCase):
    def test_raw_responses_and_alignment(self):
        with server() as (port, _), Client(port) as c:
            for protocol, null in [(2, b"$-1\r\n"), (3, b"_\r\n")]:
                c.command("HELLO", protocol)
                key, value = b"\0" * 512, bytes(range(256)) * 16
                bulk = b"$4096\r\n" + value + b"\r\n"
                commands = [("SET", key, "no", "xx"), ("SET", key, value, "GET", "nx"),
                            ("SET", key, b"", "nx"), ("SET", key, "no", "NX", "GET"),
                            ("SET", key, b"", "gEt", "Ex", 600, "xX"),
                            ("SET", key, b"", "GET", "keepttl"), ("GETDEL", key), ("PING",)]
                expected = null * 3 + bulk * 2 + b"$0\r\n\r\n" * 2 + b"+PONG\r\n"
                c.sock.sendall(b"".join(frame(*cmd) for cmd in commands))
                self.assertEqual(c.file.read(len(expected)), expected)

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_permutations_match_redis(self):
        # Include malformed combinations, repeats, both syntaxes for a
        # failed predicate, and every supported order before and after GET.
        tokens = [("Nx",), ("xX",), ("GET",), ("kEEpttl",), ("ex", 600), ("Px", 800000)]
        tails = [tuple(itertools.chain.from_iterable(group))
                 for n in range(5) for group in itertools.product(tokens, repeat=n)
                 if sum(map(len, group)) <= 4]
        tails += [("EX",), ("NX", "PX"), ("GET", "bad"), ("PX", "XX", "GET"),
                  ("EX", 0, "XX"), ("EX", 0, "bad"), ("PX", "bad", "PX", 800000),
                  ("PX", "invalid", "GET"), ("EX", 1, "EX", 600),
                  ("PX", 9223372036854775807, "NX")]
        key = b"options:\xff"
        with server() as (port, _), Client(port) as c, redis(REDIS) as rp, Client(rp) as ref:
            for protocol in (2, 3):
                for target in (c, ref):
                    target.command("HELLO", protocol)
                for initial in [("DEL", key), ("SET", key, b"old\0"), ("SET", key, b"old\0", "EX", 3600)]:
                    for offset in range(0, len(tails), 64):
                        cmds = []
                        for tail in tails[offset:offset + 64]:
                            cmds.extend([initial, ("SET", key, b"new\r\n", *tail), ("GET", key), ("PTTL", key)])
                        want, got = ref.pipeline(cmds), c.pipeline(cmds)
                        for i in range(0, len(cmds), 4):
                            for j in (i + 1, i + 2):
                                self.assertIs(type(got[j]), type(want[j]), (initial, cmds[i + 1]))
                                self.assertEqual(got[j], want[j], (initial, cmds[i + 1]))
                            actual, expected = got[i + 3], want[i + 3]
                            if expected < 0:
                                self.assertEqual(actual, expected, (initial, cmds[i + 1]))
                            else:
                                self.assertAlmostEqual(actual, expected, delta=10000,
                                                       msg=(initial, cmds[i + 1]))

    def test_short_dispatch_accepts_only_complete_ascii_names(self):
        # All 256 byte choices at each position. A packed equality must
        # never accept a control or high-bit character as an ASCII letter.
        cases = []
        for word in (b"GET", b"SET", b"DEL"):
            for i in range(3):
                cases.extend(word[:i] + bytes([v]) + word[i + 1:] for v in range(256))
            cases.extend(bytes(letters) for letters in itertools.product(*zip(word, word.lower())))
            cases.extend((word[:1], word[:2], word + b"\0", word + b"\xff"))
        key = b"short\x00key"
        with server() as (port, _), Client(port) as c:
            for start in range(0, len(cases), 64):
                commands, want = [], []
                for name in cases[start:start + 64]:
                    normalized = name.upper()
                    args = (name, key, "new") if normalized == b"SET" else (name, key)
                    commands.extend((("SET", key, "old"), args, ("GET", key)))
                    value, after = {b"GET": (b"old", b"old"), b"SET": (b"OK", b"new"),
                                    b"DEL": (1, None)}.get(normalized, (Error(b"ERR unknown command"), b"old"))
                    want.extend((b"OK", value, after))
                for expected, actual, cmd in zip(want, c.pipeline(commands), commands, strict=True):
                    self.assertIs(type(actual), type(expected), cmd)
                    self.assertEqual(actual, expected, cmd)

    def test_full_option_word_required(self):
        # A Redis keyword has no embedded NUL. Never silently truncate a
        # token and execute an unexpected write, even if a C client would.
        with server() as (port, _), Client(port) as c:
            for word in (b"get\0", b"xx\0other", b"NX\0XX", b"KEEPTTL\0"):
                self.assertEqual(c.command("SET", "k", "old"), b"OK")
                result = c.command("SET", "k", "new", word)
                self.assertIsInstance(result, Error)
                self.assertEqual(result, b"ERR syntax error")
                self.assertEqual(c.command("GET", "k"), b"old")

    def test_same_expiration_after_restart_and_conditional_miss(self):
        with tempfile.TemporaryDirectory() as d:
            args = ["--dir", d]
            path = Path(d) / "ratdis.wal"
            with server(*args, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", b"", b"", "NX", "PX", 600000), b"OK")
                deadline = c.command("PEXPIRETIME", b"")
                self.assertGreater(deadline, 0)
                before = path.read_bytes()
                self.assertEqual(c.pipeline([("SET", b"", "no", "NX", "PX", 60),
                                             ("SET", b"", "no", "GET", "NX", "KEEPTTL"),
                                             ("SET", "absent", "no", "XX", "EX", 120),
                                             ("SET", "absent", "no", "GET", "XX")]),
                                 [None, b"", None, None])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(c.command("SET", b"", "kept", "XX", "GET", "KEEPTTL"), b"")
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", b""), ("PEXPIRETIME", b"")]), [b"kept", deadline])
                self.assertEqual(c.command("SET", b"", "gone", "XX", "PX", 10), b"OK")
                prior = path.stat().st_size
                time.sleep(.05)
                self.assertIsNone(c.command("SET", b"", b"no", "XX", "GET"))
                # Observing expiration persists a clock, never the refused payload.
                self.assertEqual(path.stat().st_size, prior + 28)
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", b""), ("SET", b"", "fresh", "nx", "KEEPTTL"),
                                             ("PTTL", b"")]), [None, b"OK", -1])

    def test_condition_before_capacity_and_after_routing(self):
        keys = colliders(17)
        with tempfile.TemporaryDirectory() as d, server("--dir", d, "--init") as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", k, k) for k in keys[:16]]), [b"OK"] * 16)
            self.assertIsNone(c.command("SET", keys[-1], "no", "XX"))
            self.assertIsNone(c.command("SET", keys[-1], "no", "XX", "GET"))
            self.assertEqual(c.command("SET", keys[0], "no", "NX", "GET"), keys[0])
            self.assertEqual(c.command("SET", keys[-1], "no", "NX", "GET"), b"OOM bucket full")
            self.assertEqual(c.command("SET", keys[0], "yes", "XX", "GET"), keys[0])
            self.assertEqual(c.command("GET", keys[0]), b"yes")
        base = free_range(3)
        with server("--cluster", str(base), "3", port=base), Client(base) as c:
            key = b"{foo}conditional"
            dest = base + slot(key) * 3 // 16384
            self.assertNotEqual(base, dest)
            self.assertEqual(c.command("SET", key, "x", "GET", "XX", "EX", 12), moved(slot(key), dest))

    def test_atomic_create_and_swap_survive_kill(self):
        values = [b"v%d" % i for i in range(12)]
        with tempfile.TemporaryDirectory() as d, ThreadPoolExecutor(len(values)) as pool:
            with server("--dir", d, "--init") as (port, _):
                def race(cmd):
                    barrier = threading.Barrier(len(values), timeout=10)

                    def send(v):
                        with Client(port) as c:
                            barrier.wait()
                            return c.command("SET", "lock", v, *cmd)
                    return list(pool.map(send, values))
                replies = race(["NX", "EX", 300])
                self.assertEqual(replies.count(b"OK"), 1)
                self.assertEqual(replies.count(None), len(values) - 1)
                winner = values[replies.index(b"OK")]
                previous = race(["GET", "XX", "KEEPTTL"])
                with Client(port) as c:
                    last = c.command("GET", "lock")
                    self.assertCountEqual(previous + [last], values + [winner])
                    deadline = c.command("PEXPIRETIME", "lock")
                    self.assertGreater(deadline, 0)
            with server("--dir", d) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", "lock"), ("PEXPIRETIME", "lock")]), [last, deadline])

    def test_old_value_withheld_until_sync(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        with tempfile.TemporaryDirectory() as d:
            args = ["--dir", d]
            with server(*args, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "k", "before"), b"OK")
            path = Path(d) / "ratdis.wal"
            before = path.read_bytes()
            port = port_number()
            with running([SERVER, "--port", str(port), *args], port, preexec_fn=fail_sync) as proc, \
                    Client(port) as c:
                c.sock.sendall(frame("SET", "k", "after", "XX", "GET") + frame("GET", "k"))
                self.assertEqual(c.file.read(1), b"")
                self.assertGreater(proc.wait(timeout=4), 0)
            self.assertEqual(os.getxattr(path, FRONTIER), boundary(len(before)))
            self.assertEqual(cli(*args, "--recover").returncode, 0)
            self.assertEqual(path.read_bytes(), before)
