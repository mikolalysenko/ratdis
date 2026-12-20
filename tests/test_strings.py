"""Single-key string and TTL commands across RESP2/3, WAL, batching, cluster and quorum."""
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from test_cache import colliders
from test_cluster import free_range, moved, slot
from wire import Client, Error, frame, port_number, redis, running, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")
STRING_CMDS = (
    "SETEX", "PSETEX", "SETNX", "GETSET", "GETRANGE", "APPEND",
    "INCR", "DECR", "INCRBY", "DECRBY",
    "EXPIRE", "PEXPIRE", "EXPIREAT", "PEXPIREAT", "PERSIST",
)


class Strings(unittest.TestCase):
    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_differential_strings_and_ttl(self):
        k = b"str:\x00\xff\r\n"
        with redis(REDIS) as rp, server() as (port, _), Client(rp) as ref, Client(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                cmds = [
                    # Arity errors
                    ("sEtEx",), ("sEtEx", k, "10"), ("sEtEx", k, "10", "v", "x"),
                    ("pSeTeX",), ("pSeTeX", k, "10"), ("pSeTeX", k, "10", "v", "x"),
                    ("sEtNx",), ("sEtNx", k), ("sEtNx", k, "v", "x"),
                    ("gEtSeT",), ("gEtSeT", k), ("gEtSeT", k, "v", "x"),
                    ("gEtRaNgE",), ("gEtRaNgE", k, "0"), ("gEtRaNgE", k, "0", "1", "x"),
                    ("aPpEnD",), ("aPpEnD", k), ("aPpEnD", k, "a", "b"),
                    ("iNcR",), ("iNcR", k, "1"),
                    ("dEcR",), ("dEcR", k, "1"),
                    ("iNcRbY",), ("iNcRbY", k), ("iNcRbY", k, "1", "2"),
                    ("dEcRbY",), ("dEcRbY", k), ("dEcRbY", k, "1", "2"),
                    ("eXpIrE",), ("eXpIrE", k),
                    ("pExPiRe",), ("pExPiRe", k),
                    ("eXpIrEaT",), ("eXpIrEaT", k),
                    ("pExPiReAt",), ("pExPiReAt", k),
                    ("pErSiSt",), ("pErSiSt", k, "x"),
                    # SETEX / PSETEX errors
                    ("SETEX", k, "0", "v"), ("SETEX", k, "-1", "v"),
                    ("SETEX", k, "-9223372036854775808", "v"),
                    ("SETEX", k, "9223372036854775", "v"),
                    ("SETEX", k, "9223372036854776", "v"),
                    ("SETEX", k, "9223372036854775808", "v"),
                    ("SETEX", k, "01", "v"), ("SETEX", k, "+1", "v"), ("SETEX", k, "abc", "v"),
                    ("PSETEX", k, "0", "v"), ("PSETEX", k, "-1", "v"),
                    ("PSETEX", k, "9223372036854775807", "v"),
                    ("PSETEX", k, "9223372036854775808", "v"),
                    ("PSETEX", k, "abc", "v"),
                    # SETNX / GETSET
                    ("DEL", k),
                    ("SETNX", k, b"v1\x00"),
                    ("SETNX", k, b"v2"),
                    ("GET", k),
                    ("DEL", k),
                    ("GETSET", k, b"gs1"),
                    ("SETEX", k, "600", b"gs2"),
                    ("GETSET", k, b"gs3"),
                    ("TTL", k),
                    ("GET", k),
                    # GETRANGE
                    ("DEL", k),
                    ("GETRANGE", k, "0", "10"),
                    ("GETRANGE", k, "abc", "1"),
                    ("GETRANGE", k, "0", "01"),
                    ("SET", k, b"hello"),
                    ("GETRANGE", k, "1", "3"),
                    ("GETRANGE", k, "-3", "-1"),
                    ("GETRANGE", k, "0", "-1"),
                    ("GETRANGE", k, "0", "-100"),
                    ("GETRANGE", k, "-100", "-100"),
                    ("GETRANGE", k, "-100", "-1"),
                    ("GETRANGE", k, "-5", "-6"),
                    ("GETRANGE", k, "-5", "-10"),
                    ("GETRANGE", k, "4", "100"),
                    ("GETRANGE", k, "5", "100"),
                    ("GETRANGE", k, "3", "1"),
                    ("GETRANGE", k, "9223372036854775807", "9223372036854775807"),
                    ("GETRANGE", k, "-9223372036854775808", "-1"),
                    ("SET", k, b""),
                    ("GETRANGE", k, "0", "0"),
                    ("GETRANGE", k, "-1", "0"),
                    # APPEND
                    ("DEL", k),
                    ("APPEND", k, b""),
                    ("GET", k),
                    ("APPEND", k, b"ab\x00"),
                    ("APPEND", k, b"cd\xff"),
                    ("GET", k),
                    # INCR / DECR / INCRBY / DECRBY
                    ("DEL", k),
                    ("INCR", k), ("INCR", k), ("DECR", k),
                    ("INCRBY", k, "10"), ("DECRBY", k, "3"), ("INCRBY", k, "-8"),
                    ("DECRBY", k, "-5"), ("INCRBY", k, "0"), ("DECRBY", k, "0"),
                    ("DEL", k), ("INCRBY", k, "0"), ("GET", k),
                    ("DEL", k), ("DECRBY", k, "0"), ("GET", k),
                    ("DEL", k), ("INCRBY", k, "9223372036854775807"),
                    ("INCR", k), ("INCRBY", k, "1"), ("DECRBY", k, "-1"),
                    ("DECRBY", k, "-9223372036854775808"),
                    ("SET", k, "-9223372036854775808"),
                    ("DECR", k), ("DECRBY", k, "1"), ("INCRBY", k, "-1"),
                    ("DEL", k), ("INCRBY", k, "-9223372036854775808"), ("GET", k),
                    ("INCRBY", k, "01"), ("INCRBY", k, "+1"), ("INCRBY", k, "-0"),
                    ("INCRBY", k, "9223372036854775808"),
                    ("DECRBY", k, "abc"),
                    ("SET", k, "01"), ("INCR", k),
                    ("SET", k, "+1"), ("INCR", k),
                    ("SET", k, " 1"), ("INCR", k),
                    ("SET", k, "-0"), ("DECR", k),
                    ("SET", k, "00"), ("INCR", k),
                    ("SET", k, ""), ("INCR", k),
                    ("SET", k, "9223372036854775808"), ("INCR", k),
                    ("SET", k, "12a"), ("INCRBY", k, "0"),
                    # EXPIRE / PEXPIRE / EXPIREAT / PEXPIREAT / PERSIST
                    ("DEL", k),
                    ("EXPIRE", k, "abc"), ("EXPIRE", k, "01"), ("EXPIRE", k, "+1"),
                    ("EXPIRE", k, "9223372036854775808"),
                    ("EXPIRE", k, "9223372036854775"), ("EXPIRE", k, "9223372036854776"),
                    ("PEXPIRE", k, "9223372036854775807"),
                    ("EXPIREAT", k, "9223372036854776"),
                    ("PEXPIREAT", k, "9223372036854775808"),
                    ("EXPIRE", k, "0"), ("EXPIRE", k, "-5"),
                    ("PEXPIRE", k, "0"), ("PEXPIRE", k, "-5"),
                    ("EXPIREAT", k, "0"), ("EXPIREAT", k, "1"),
                    ("PEXPIREAT", k, "0"), ("PEXPIREAT", k, "1"),
                    ("PERSIST", k),
                    ("SET", k, "v"), ("PERSIST", k),
                    ("EXPIRE", k, "0"), ("GET", k),
                    ("SET", k, "v"), ("EXPIRE", k, "-5"), ("GET", k),
                    ("SET", k, "v"), ("PEXPIRE", k, "0"), ("GET", k),
                    ("SET", k, "v"), ("EXPIREAT", k, "1"), ("GET", k),
                    ("SET", k, "v"), ("PEXPIREAT", k, "1"), ("GET", k),
                    ("SET", k, "v"), ("EXPIRE", k, "60"), ("PERSIST", k), ("PERSIST", k), ("TTL", k),
                ]
                want = ref.pipeline(cmds)
                got = c.pipeline(cmds)
                for cmd, w, g in zip(cmds, want, got, strict=True):
                    self.assertIs(type(g), type(w), (mode, cmd, g, w))
                    self.assertEqual(g, w, (mode, cmd, g, w))

    def test_keepttl_and_bounds(self):
        with server() as (port, _), Client(port) as c:
            self.assertEqual(c.command("SETEX", "n", "600", "10"), b"OK")
            d0 = c.command("PEXPIRETIME", "n")
            self.assertEqual(c.pipeline([("INCR", "n"), ("DECR", "n"), ("INCRBY", "n", "5"),
                                         ("DECRBY", "n", "2"), ("APPEND", "n", "0")]),
                             [11, 10, 15, 13, 3])
            self.assertEqual(c.command("GET", "n"), b"130")
            self.assertEqual(c.command("PEXPIRETIME", "n"), d0)
            # Append boundary: 4096 ok, 4097 rejected without mutation.
            self.assertEqual(c.command("SET", "big", b"a" * 4090), b"OK")
            self.assertEqual(c.command("APPEND", "big", b"b" * 6), 4096)
            self.assertEqual(c.command("APPEND", "big", b"x"), b"ERR item too large")
            self.assertEqual(c.command("STRLEN", "big"), 4096)
            # Oversize key/value rejected for all commands.
            k513 = b"k" * 513
            v4097 = b"v" * 4097
            self.assertEqual(c.command("SETEX", k513, "10", "v"), b"ERR item too large")
            self.assertEqual(c.command("SETEX", "k", "10", v4097), b"ERR item too large")
            self.assertEqual(c.command("PSETEX", k513, "10", "v"), b"ERR item too large")
            self.assertEqual(c.command("PSETEX", "k", "10", v4097), b"ERR item too large")
            self.assertEqual(c.command("SETNX", k513, "v"), b"ERR item too large")
            self.assertEqual(c.command("SETNX", "k", v4097), b"ERR item too large")
            self.assertEqual(c.command("GETSET", k513, "v"), b"ERR item too large")
            self.assertEqual(c.command("GETSET", "k", v4097), b"ERR item too large")
            self.assertEqual(c.command("APPEND", k513, "v"), b"ERR item too large")
            self.assertEqual(c.command("APPEND", "k", v4097), b"ERR item too large")
            self.assertEqual(c.command("GETRANGE", k513, "0", "1"), b"ERR item too large")
            self.assertEqual(c.command("INCR", k513), b"ERR item too large")
            self.assertEqual(c.command("DECR", k513), b"ERR item too large")
            self.assertEqual(c.command("INCRBY", k513, "1"), b"ERR item too large")
            self.assertEqual(c.command("DECRBY", k513, "1"), b"ERR item too large")
            self.assertEqual(c.command("EXPIRE", k513, "10"), b"ERR item too large")
            self.assertEqual(c.command("PEXPIRE", k513, "10"), b"ERR item too large")
            self.assertEqual(c.command("EXPIREAT", k513, "10"), b"ERR item too large")
            self.assertEqual(c.command("PEXPIREAT", k513, "10"), b"ERR item too large")
            self.assertEqual(c.command("PERSIST", k513), b"ERR item too large")
            # Full bucket check (durable mode uses deterministic FNV-1a).
            keys = colliders(17)
            with tempfile.TemporaryDirectory() as d, server("--dir", d, "--init") as (dport, _), Client(dport) as dc:
                self.assertEqual(dc.pipeline([("SET", k, "1") for k in keys[:16]]), [b"OK"] * 16)
                self.assertEqual(dc.command("SETNX", keys[-1], "v"), b"OOM bucket full")
                self.assertEqual(dc.command("INCR", keys[-1]), b"OOM bucket full")
                self.assertEqual(dc.command("APPEND", keys[-1], "v"), b"OOM bucket full")
                self.assertEqual(dc.command("EXPIRE", keys[-1], "10"), 0)
                self.assertEqual(dc.command("INCR", keys[0]), 2)
                self.assertEqual(dc.command("EXPIRE", keys[0], "0"), 1)

    def test_durability_restart_and_wal_invariants(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ratdis.wal"
            with server("--dir", d, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SETEX", "sx", "600", "a"), b"OK")
                d_sx = c.command("PEXPIRETIME", "sx")
                self.assertEqual(c.command("PSETEX", "px", "600000", "b"), b"OK")
                d_px = c.command("PEXPIRETIME", "px")
                self.assertEqual(c.command("SETNX", "nx", "c"), 1)
                self.assertEqual(c.command("SETNX", "nx", "no"), 0)
                self.assertEqual(c.command("GETSET", "gs", "d"), None)
                self.assertEqual(c.command("GETSET", "gs", "e"), b"d")
                self.assertEqual(c.command("APPEND", "ap", "hi"), 2)
                self.assertEqual(c.command("APPEND", "ap", "!"), 3)
                self.assertEqual(c.command("SET", "cnt", "5", "EX", "600"), b"OK")
                d_cnt = c.command("PEXPIRETIME", "cnt")
                self.assertEqual(c.command("INCR", "cnt"), 6)
                self.assertEqual(c.command("DECRBY", "cnt", "10"), -4)
                self.assertEqual(c.command("SET", "per", "z", "EX", "600"), b"OK")
                self.assertEqual(c.command("PERSIST", "per"), 1)
                self.assertEqual(c.command("SET", "gone", "v"), b"OK")
                self.assertEqual(c.command("EXPIRE", "gone", "0"), 1)
                # No-ops do not grow WAL.
                before = path.read_bytes()
                self.assertEqual(c.command("PERSIST", "per"), 0)
                self.assertEqual(c.command("EXPIRE", "missing", "60"), 0)
                self.assertEqual(c.command("GETRANGE", "ap", "0", "1"), b"hi")
                self.assertEqual(c.command("INCR", "ap"), b"ERR value is not an integer or out of range")
                self.assertEqual(path.read_bytes(), before)
                # Expired observation in EXPIRE writes only a 28-byte clock tick.
                self.assertEqual(c.command("SET", "exp", "v", "PX", "10"), b"OK")
                size0 = path.stat().st_size
                time.sleep(.05)
                self.assertEqual(c.command("EXPIRE", "exp", "60"), 0)
                self.assertEqual(path.stat().st_size, size0 + 28)
            with server("--dir", d) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "sx"), b"a")
                self.assertEqual(c.command("PEXPIRETIME", "sx"), d_sx)
                self.assertEqual(c.command("GET", "px"), b"b")
                self.assertEqual(c.command("PEXPIRETIME", "px"), d_px)
                self.assertEqual(c.command("GET", "nx"), b"c")
                self.assertEqual(c.command("GET", "gs"), b"e")
                self.assertEqual(c.command("GET", "ap"), b"hi!")
                self.assertEqual(c.command("GET", "cnt"), b"-4")
                self.assertEqual(c.command("PEXPIRETIME", "cnt"), d_cnt)
                self.assertEqual(c.command("GET", "per"), b"z")
                self.assertEqual(c.command("PTTL", "per"), -1)
                self.assertIsNone(c.command("GET", "gone"))
                self.assertIsNone(c.command("GET", "exp"))

    def test_pipeline_budget_split_retime(self):
        # 200 EXPIREs on a 4096-byte value exceed the 12072-byte per-turn budget;
        # all 200 must still drain cleanly without stalling.
        with tempfile.TemporaryDirectory() as d:
            with server("--dir", d, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "big", b"x" * 4096), b"OK")
                cmds = [("EXPIRE", "big", "600") for _ in range(200)] + [("PING",)]
                res = c.pipeline(cmds)
                self.assertEqual(res, [1] * 200 + [b"PONG"])

    def test_cluster_redirects_and_discovery(self):
        base = free_range(3)
        with server("--cluster", str(base), "3", port=base), Client(base) as c:
            k = b"{foo}strings"
            dest = base + slot(k) * 3 // 16384
            self.assertNotEqual(base, dest)
            want = moved(slot(k), dest)
            cases = [
                ("SETEX", k, "10", "v"), ("PSETEX", k, "10", "v"),
                ("SETNX", k, "v"), ("GETSET", k, "v"),
                ("GETRANGE", k, "0", "1"), ("APPEND", k, "v"),
                ("INCR", k), ("DECR", k), ("INCRBY", k, "2"), ("DECRBY", k, "2"),
                ("EXPIRE", k, "10"), ("PEXPIRE", k, "10"),
                ("EXPIREAT", k, "9999999999"), ("PEXPIREAT", k, "9999999999000"),
                ("PERSIST", k),
            ]
            for cmd in cases:
                self.assertEqual(c.command(*cmd), want, cmd)
            for start in range(0, len(STRING_CMDS), 5):
                chunk = STRING_CMDS[start:start + 5]
                infos = c.command("COMMAND", "INFO", *chunk)
                self.assertEqual(len(infos), len(chunk), chunk)
                for name, info in zip(chunk, infos, strict=True):
                    self.assertIsInstance(info, list, name)
                    self.assertEqual(info[0], name.lower().encode())
            rows = c.command("COMMAND")
            self.assertEqual(len(rows), c.command("COMMAND", "COUNT"))

    def test_quorum_replication_and_failover(self):
        from contextlib import ExitStack
        import subprocess
        from votes import Voter, bootstrap
        with ExitStack() as stack:
            def tmp():
                return Path(stack.enter_context(tempfile.TemporaryDirectory()))
            port = free_range(4)
            paths = [tmp() for _ in range(3)]
            group = bootstrap(paths)
            voters = [Voter(p, port + 1 + i, i, group=group) for i, p in enumerate(paths)]
            for v in voters:
                stack.enter_context(v.running())
            config = ["--quorum", str(group), *(v.address() for v in voters)]
            with server(*config, "--dir", tmp(), port=port) as (p, _), Client(p) as c:
                self.assertEqual(c.command("SETEX", "sx", "600", "hello"), b"OK")
                d_sx = c.command("PEXPIRETIME", "sx")
                self.assertEqual(c.command("SETNX", "nx", "10"), 1)
                self.assertEqual(c.command("SETNX", "nx", "99"), 0)
                self.assertEqual(c.command("INCR", "nx"), 11)
                self.assertEqual(c.command("DECRBY", "nx", "4"), 7)
                self.assertEqual(c.command("EXPIRE", "nx", "600"), 1)
                d_nx = c.command("PEXPIRETIME", "nx")
                self.assertEqual(c.command("APPEND", "sx", "!"), 6)
                self.assertEqual(c.command("PERSIST", "sx"), 1)
                self.assertEqual(c.command("GETSET", "gs", "val"), None)
            # Restart a standby owner on the same port and verify all replicated state.
            with server(*config, "--dir", tmp(), "--standby", port=port) as (p, _), Client(p) as c:
                self.assertEqual(c.command("GET", "sx"), b"hello!")
                self.assertEqual(c.command("PTTL", "sx"), -1)
                self.assertEqual(c.command("GET", "nx"), b"7")
                self.assertEqual(c.command("PEXPIRETIME", "nx"), d_nx)
                self.assertEqual(c.command("GET", "gs"), b"val")
                self.assertEqual(c.command("GETRANGE", "sx", "1", "4"), b"ello")
