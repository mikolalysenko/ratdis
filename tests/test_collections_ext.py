"""Live differential tests for the 20 extended collection and keyspace commands."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from test_cluster import free_range, moved, slot
from test_collections_live import RawClient
from wire import Client, Error, redis, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")

EXT_COLL_CMDS = (
    "HKEYS", "HVALS", "HSETNX", "HSTRLEN",
    "LSET", "LTRIM", "LREM",
    "SMISMEMBER", "SUNION", "SINTER", "SDIFF",
    "ZINCRBY", "ZRANK", "ZREVRANK", "ZREVRANGE", "ZCOUNT",
)
KEYSPACE_CMDS = ("RENAME", "RENAMENX", "FLUSHDB", "FLUSHALL")
WRONGTYPE = Error(b"WRONGTYPE Operation against a key holding the wrong kind of value")
NOT_VOLATILE = Error(b"ERR collections require volatile mode")
KS_NOT_VOLATILE = Error(b"ERR keyspace commands require volatile mode")
CROSSSLOT = Error(b"CROSSSLOT Keys in request don't hash to the same slot")


class CollectionsExtTest(unittest.TestCase):
    def _assert_same(self, cmd, got, want, mode):
        op = cmd[0].upper() if isinstance(cmd[0], str) else cmd[0].decode().upper()
        if op in ("HKEYS", "HVALS", "SUNION", "SINTER", "SDIFF") and isinstance(want, list):
            self.assertIs(type(got), type(want), (mode, cmd, got, want))
            self.assertEqual(sorted(got), sorted(want), (mode, cmd, got, want))
        elif op in ("TTL", "EXPIRETIME") and isinstance(want, int) and want >= 0:
            self.assertIsInstance(got, int)
            self.assertLessEqual(abs(got - want), 2, (mode, cmd, got, want))
        elif op in ("PTTL", "PEXPIRETIME") and isinstance(want, int) and want >= 0:
            self.assertIsInstance(got, int)
            self.assertLessEqual(abs(got - want), 2000, (mode, cmd, got, want))
        else:
            self.assertIs(type(got), type(want), (mode, cmd, got, want))
            self.assertEqual(got, want, (mode, cmd, got, want))

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_differential_all_20_commands_resp2_and_resp3(self):
        with redis(REDIS) as rp, server() as (port, _), RawClient(rp) as ref, RawClient(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                tag = f"e{mode}:"
                h = tag + "h"
                l = tag + "l"
                s1, s2, s3 = tag + "s1", tag + "s2", tag + "s3"
                z = tag + "z"
                miss = tag + "miss"
                r1, r2, r3 = tag + "r1", tag + "r2", tag + "r3"
                cmds = [
                    # Hash: HKEYS, HVALS, HSETNX, HSTRLEN
                    ("HKEYS", miss),
                    ("HVALS", miss),
                    ("HSTRLEN", miss, "f"),
                    ("HSETNX", h, "b", "hello"),
                    ("HSETNX", h, "b", "ignored"),
                    ("HSETNX", h, "a", b"\x00\xff"),
                    ("HKEYS", h),
                    ("HVALS", h),
                    ("HSTRLEN", h, "b"),
                    ("HSTRLEN", h, "a"),
                    ("HSTRLEN", h, "nope"),
                    ("HGET", h, "b"),
                    ("HKEYS",), ("HKEYS", h, "x"),
                    ("HVALS",), ("HVALS", h, "x"),
                    ("HSETNX", h), ("HSETNX", h, "k"), ("HSETNX", h, "k", "v", "x"),
                    ("HSTRLEN", h), ("HSTRLEN", h, "k", "x"),

                    # List: LSET, LTRIM, LREM
                    ("LSET", miss, "0", "x"),
                    ("LSET", miss, "abc", "x"),
                    ("LTRIM", miss, "0", "1"),
                    ("LTRIM", miss, "abc", "1"),
                    ("LREM", miss, "0", "a"),
                    ("LREM", miss, "abc", "a"),
                    ("LREM", miss, "-9223372036854775808", "a"),
                    ("RPUSH", l, "a", "b", "a", "c", "a"),
                    ("RPUSH", l, "d", "a"),
                    ("LSET", l, "1", "B"),
                    ("LSET", l, "-1", "A"),
                    ("LSET", l, "7", "oob"),
                    ("LSET", l, "-8", "oob"),
                    ("LSET", l, "abc", "x"),
                    ("LRANGE", l, "0", "-1"),
                    ("LREM", l, "1", "a"),
                    ("LRANGE", l, "0", "-1"),
                    ("LREM", l, "-1", "a"),
                    ("LRANGE", l, "0", "-1"),
                    ("LREM", l, "0", "a"),
                    ("LRANGE", l, "0", "-1"),
                    ("LREM", l, "2", "missing"),
                    ("LTRIM", l, "1", "2"),
                    ("LRANGE", l, "0", "-1"),
                    ("LTRIM", l, "-100", "-1"),
                    ("LRANGE", l, "0", "-1"),
                    ("LTRIM", l, "0", "-10"),
                    ("TYPE", l),
                    ("RPUSH", l, "only"),
                    ("LREM", l, "0", "only"),
                    ("TYPE", l),
                    ("LSET", l, "0"), ("LSET", l, "0", "x", "y"),
                    ("LTRIM", l, "0"), ("LTRIM", l, "0", "1", "2"),
                    ("LREM", l, "0"), ("LREM", l, "0", "a", "b"),

                    # Set: SMISMEMBER, SUNION, SINTER, SDIFF
                    ("SMISMEMBER", miss, "a", "b", "c"),
                    ("SADD", s1, "a", "b", "c"),
                    ("SADD", s2, "b", "c", "d"),
                    ("SADD", s3, "c", "e"),
                    ("SMISMEMBER", s1, "a"),
                    ("SMISMEMBER", s1, "a", "x", "c", "a", b"\x00"),
                    ("SUNION", s1),
                    ("SUNION", s1, s2, s3, miss, s1),
                    ("SUNION", miss),
                    ("SINTER", s1),
                    ("SINTER", s1, s2),
                    ("SINTER", s1, s2, s3),
                    ("SINTER", s1, miss),
                    ("SINTER", miss, s1),
                    ("SDIFF", s1),
                    ("SDIFF", s1, s2),
                    ("SDIFF", s1, s2, s3),
                    ("SDIFF", miss, s1),
                    ("SDIFF", s1, miss),
                    ("SMISMEMBER", s1),
                    ("SUNION",), ("SINTER",), ("SDIFF",),

                    # ZSet: ZINCRBY, ZRANK, ZREVRANK, ZREVRANGE, ZCOUNT
                    ("ZINCRBY", z, "bad", "m"),
                    ("ZINCRBY", z, "5", "m1"),
                    ("ZINCRBY", z, "-2", "m1"),
                    ("ZINCRBY", z, "1", "m0"),
                    ("ZINCRBY", z, "10", "m2"),
                    ("ZADD", z, "3", "m1b"),
                    ("ZRANK", miss, "m1"),
                    ("ZREVRANK", miss, "m1"),
                    ("ZRANK", z, "m0"),
                    ("ZRANK", z, "m1"),
                    ("ZRANK", z, "m1b"),
                    ("ZRANK", z, "m2"),
                    ("ZRANK", z, "nope"),
                    ("ZREVRANK", z, "m0"),
                    ("ZREVRANK", z, "m1"),
                    ("ZREVRANK", z, "m1b"),
                    ("ZREVRANK", z, "m2"),
                    ("ZREVRANK", z, "nope"),
                    ("ZREVRANGE", miss, "0", "-1"),
                    ("ZREVRANGE", z, "0", "-1"),
                    ("ZREVRANGE", z, "0", "-1", "WITHSCORES"),
                    ("ZREVRANGE", z, "0", "1"),
                    ("ZREVRANGE", z, "0", "-10"),
                    ("ZREVRANGE", z, "-100", "-4"),
                    ("ZREVRANGE", z, "-100", "0"),
                    ("ZREVRANGE", z, "2", "1"),
                    ("ZREVRANGE", z, "0", "abc"),
                    ("ZREVRANGE", z, "0", "-1", "BAD"),
                    ("ZCOUNT", miss, "-inf", "+inf"),
                    ("ZCOUNT", miss, "bad", "1"),
                    ("ZCOUNT", z, "-inf", "+inf"),
                    ("ZCOUNT", z, "-INF", "+INF"),
                    ("ZCOUNT", z, "(-inf", "(+inf"),
                    ("ZCOUNT", z, "inf", "+inf"),
                    ("ZCOUNT", z, "1", "10"),
                    ("ZCOUNT", z, "(1", "10"),
                    ("ZCOUNT", z, "1", "(10"),
                    ("ZCOUNT", z, "(1", "(10"),
                    ("ZCOUNT", z, "10", "1"),
                    ("ZCOUNT", z, "3", "3"),
                    ("ZCOUNT", z, "(3", "3"),
                    ("ZCOUNT", z, "bad", "1"),
                    ("ZCOUNT", z, "1", "bad"),
                    ("ZCOUNT", z, "((-inf", "1"),
                    ("ZCOUNT", z, "(bad", "1"),
                    ("ZCOUNT", z, "nan", "1"),
                    ("ZCOUNT", z, "-0", "+0"),
                    ("ZINCRBY", z, "1"), ("ZINCRBY", z, "1", "m", "x"),
                    ("ZRANK", z),
                    ("ZREVRANK", z),
                    ("ZREVRANGE", z, "0"), ("ZREVRANGE", z, "0", "-1", "WITHSCORES", "x"),
                    ("ZCOUNT", z, "0"), ("ZCOUNT", z, "0", "1", "2"),

                    # Keyspace: RENAME, RENAMENX, FLUSHDB, FLUSHALL
                    ("RENAME", miss, r2),
                    ("RENAME", miss, miss),
                    ("RENAMENX", miss, r2),
                    ("RENAMENX", miss, miss),
                    ("SET", r1, "v1", "EX", "300"),
                    ("RENAME", r1, r1),
                    ("GET", r1),
                    ("TTL", r1),
                    ("RENAMENX", r1, r1),
                    ("RENAME", r1, r2),
                    ("GET", r1),
                    ("GET", r2),
                    ("TTL", r2),
                    ("SET", r3, "existing"),
                    ("RENAMENX", r2, r3),
                    ("GET", r2),
                    ("GET", r3),
                    ("RENAME", r2, r3),
                    ("GET", r2),
                    ("GET", r3),
                    ("TTL", r3),
                    ("RENAME", h, tag + "h2"),
                    ("TYPE", h),
                    ("TYPE", tag + "h2"),
                    ("HGET", tag + "h2", "b"),
                    ("RENAME", "a"), ("RENAME", "a", "b", "c"),
                    ("RENAMENX", "a"), ("RENAMENX", "a", "b", "c"),
                    ("FLUSHDB", "BAD"),
                    ("FLUSHDB", "SYNC", "ASYNC"),
                    ("FLUSHALL", "BAD"),
                    ("FLUSHDB",),
                    ("DBSIZE",),
                    ("SET", r1, "again"),
                    ("FLUSHDB", "ASYNC"),
                    ("DBSIZE",),
                    ("SET", r1, "again2"),
                    ("FLUSHALL", "SYNC"),
                    ("DBSIZE",),
                    ("SET", r1, "again3"),
                    ("FLUSHALL",),
                    ("DBSIZE",),
                ]
                for cmd in cmds:
                    got = c.command(*cmd)
                    want = ref.command(*cmd)
                    self._assert_same(cmd, got, want, mode)

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_wrongtype_matrix(self):
        with redis(REDIS) as rp, server() as (port, _), RawClient(rp) as ref, RawClient(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                tag = f"wx{mode}:"
                ts, th, tl, tst, tz = tag + "s", tag + "h", tag + "l", tag + "st", tag + "z"
                miss = tag + "miss"
                for cmd in (
                    ("SET", ts, "hello"),
                    ("HSET", th, "f", "1"),
                    ("RPUSH", tl, "x"),
                    ("SADD", tst, "x"),
                    ("ZADD", tz, "1", "x"),
                ):
                    self._assert_same(cmd, c.command(*cmd), ref.command(*cmd), mode)

                ops_by_kind = {
                    th: [("HKEYS",), ("HVALS",), ("HSETNX", "f", "2"), ("HSTRLEN", "f")],
                    tl: [("LSET", "0", "y"), ("LSET", "abc", "y"), ("LTRIM", "0", "0"), ("LREM", "0", "x")],
                    tst: [("SMISMEMBER", "x", "y")],
                    tz: [("ZINCRBY", "1", "x"), ("ZRANK", "x"), ("ZREVRANK", "x"),
                         ("ZREVRANGE", "0", "-1"), ("ZCOUNT", "-inf", "+inf")],
                }
                all_keys = (ts, th, tl, tst, tz)
                for owner, ops in ops_by_kind.items():
                    for k in all_keys:
                        if k == owner:
                            continue
                        for op in ops:
                            cmd = (op[0], k, *op[1:])
                            self._assert_same(cmd, c.command(*cmd), ref.command(*cmd), mode)

                # Multi-key set ops must return WRONGTYPE even if an earlier key is missing.
                for op in ("SUNION", "SINTER", "SDIFF"):
                    for k in (ts, th, tl, tz):
                        for cmd in ((op, k), (op, miss, k), (op, tst, k)):
                            self._assert_same(cmd, c.command(*cmd), ref.command(*cmd), mode)

    def test_exact_i64_extremes_bounds_and_ttl_preservation(self):
        with server() as (port, _), Client(port) as c:
            # ZINCRBY / ZCOUNT exact i64 extremes
            self.assertEqual(c.command("ZINCRBY", "ze", "9223372036854775807", "hi"), b"9223372036854775807")
            self.assertEqual(c.command("ZINCRBY", "ze", "1", "hi"), Error(b"ERR increment or decrement would overflow"))
            self.assertEqual(c.command("ZINCRBY", "ze", "-9223372036854775808", "lo"), b"-9223372036854775808")
            self.assertEqual(c.command("ZINCRBY", "ze", "-1", "lo"), Error(b"ERR increment or decrement would overflow"))
            self.assertEqual(c.command("ZCOUNT", "ze", "-9223372036854775808", "9223372036854775807"), 2)
            self.assertEqual(c.command("ZCOUNT", "ze", "(-9223372036854775808", "(9223372036854775807"), 0)
            self.assertEqual(c.command("ZCOUNT", "ze", "(9223372036854775807", "+inf"), 0)
            self.assertEqual(c.command("ZCOUNT", "ze", "-inf", "(-9223372036854775808"), 0)
            self.assertEqual(c.command("ZCOUNT", "ze", "(", "1"), Error(b"ERR min or max is not a float"))
            self.assertEqual(c.command("ZINCRBY", "ze", "1.5", "m"), Error(b"ERR value is not a valid float"))
            self.assertEqual(c.command("ZINCRBY", "ze", "inf", "m"), Error(b"ERR value is not a valid float"))

            # HSETNX no-op preserves TTL; LSET/LTRIM/LREM/ZINCRBY preserve TTL
            self.assertEqual(c.command("HSETNX", "ht", "f", "1"), 1)
            self.assertEqual(c.command("EXPIRE", "ht", "60"), 1)
            self.assertEqual(c.command("HSETNX", "ht", "f", "2"), 0)
            self.assertGreater(c.command("TTL", "ht"), 0)
            self.assertEqual(c.command("HSETNX", "ht", "g", "3"), 1)
            self.assertGreater(c.command("TTL", "ht"), 0)

            self.assertEqual(c.command("RPUSH", "lt", "a", "b", "c"), 3)
            self.assertEqual(c.command("EXPIRE", "lt", "60"), 1)
            self.assertEqual(c.command("LSET", "lt", "1", "B"), b"OK")
            self.assertGreater(c.command("TTL", "lt"), 0)
            self.assertEqual(c.command("LTRIM", "lt", "0", "1"), b"OK")
            self.assertGreater(c.command("TTL", "lt"), 0)

            self.assertEqual(c.command("ZINCRBY", "zt", "1", "m"), b"1")
            self.assertEqual(c.command("EXPIRE", "zt", "60"), 1)
            self.assertEqual(c.command("ZINCRBY", "zt", "2", "m"), b"3")
            self.assertGreater(c.command("TTL", "zt"), 0)

            # RENAME preserves collection kind and TTL across all 4 collection types
            for setup, src, dst, kind in (
                (("HSET", "rh", "f", "1"), "rh", "rh2", b"hash"),
                (("RPUSH", "rl", "x"), "rl", "rl2", b"list"),
                (("SADD", "rs", "x"), "rs", "rs2", b"set"),
                (("ZADD", "rz", "1", "x"), "rz", "rz2", b"zset"),
            ):
                c.command(*setup)
                self.assertEqual(c.command("EXPIRE", src, "120"), 1)
                self.assertEqual(c.command("RENAME", src, dst), b"OK")
                self.assertEqual(c.command("TYPE", src), b"none")
                self.assertEqual(c.command("TYPE", dst), kind)
                self.assertGreater(c.command("TTL", dst), 0)

            # Size limits (> 4096 bytes)
            self.assertEqual(c.command("HSETNX", "bigh", "k", b"x" * 4097), Error(b"ERR item too large"))
            self.assertEqual(c.command("RPUSH", "bigl", "a"), 1)
            self.assertEqual(c.command("LSET", "bigl", "0", b"x" * 4097), Error(b"ERR item too large"))
            self.assertEqual(c.command("ZINCRBY", "bigz", "1", b"x" * 4095), Error(b"ERR item too large"))

            # ZRANK/ZREVRANK advertise exact arity 3 (WITHSCORE not implemented).
            self.assertEqual(c.command("ZRANK", "ze", "hi", "x"),
                             Error(b"ERR wrong number of arguments for 'zrank' command"))
            self.assertEqual(c.command("ZREVRANK", "ze", "hi", "x"),
                             Error(b"ERR wrong number of arguments for 'zrevrank' command"))

            # FLUSHDB clears everything
            self.assertGreater(c.command("DBSIZE"), 0)
            self.assertEqual(c.command("FLUSHDB"), b"OK")
            self.assertEqual(c.command("DBSIZE"), 0)

    def test_cluster_routing_crossslot_and_discovery(self):
        base = free_range(2)
        with server("--cluster", str(base), "2", port=base) as (p0, _), \
             server("--cluster", str(base), "2", port=base + 1) as (p1, _), \
             Client(p0) as c0, Client(p1) as c1:
            self.assertEqual(c0.command("COMMAND", "COUNT"), 92)
            all_new = EXT_COLL_CMDS + KEYSPACE_CMDS
            for start in range(0, len(all_new), 5):
                chunk = all_new[start:start + 5]
                infos = c0.command("COMMAND", "INFO", *chunk)
                self.assertEqual([row[0] for row in infos], [n.lower().encode() for n in chunk])

            # Pick guaranteed different halves
            k0a = next(f"{{u{i}}}a".encode() for i in range(1000) if slot(f"{{u{i}}}a".encode()) < 8192)
            k0b = k0a[:-1] + b"b"
            k1a = next(f"{{v{i}}}a".encode() for i in range(1000) if slot(f"{{v{i}}}a".encode()) >= 8192)
            k1b = k1a[:-1] + b"b"
            want_moved = Error(moved(slot(k1a), base + 1))

            for cmd in (
                ("HKEYS", k1a), ("HVALS", k1a), ("HSETNX", k1a, "f", "1"), ("HSTRLEN", k1a, "f"),
                ("LSET", k1a, "0", "x"), ("LTRIM", k1a, "0", "1"), ("LREM", k1a, "0", "x"),
                ("SMISMEMBER", k1a, "x"),
                ("SUNION", k1a, k1b), ("SINTER", k1a, k1b), ("SDIFF", k1a, k1b),
                ("ZINCRBY", k1a, "1", "m"), ("ZRANK", k1a, "m"), ("ZREVRANK", k1a, "m"),
                ("ZREVRANGE", k1a, "0", "-1"), ("ZCOUNT", k1a, "-inf", "+inf"),
                ("RENAME", k1a, k1b), ("RENAMENX", k1a, k1b),
            ):
                self.assertEqual(c0.command(*cmd), want_moved, cmd)

            for cmd in (
                ("SUNION", k0a, k1a), ("SINTER", k0a, k1a), ("SDIFF", k0a, k1a),
                ("RENAME", k0a, k1a), ("RENAMENX", k0a, k1a),
            ):
                self.assertEqual(c0.command(*cmd), CROSSSLOT, cmd)

            # Same-slot execution succeeds on owner
            self.assertEqual(c0.command("SADD", k0a, "1", "2"), 2)
            self.assertEqual(c0.command("SADD", k0b, "2", "3"), 2)
            self.assertEqual(sorted(c0.command("SUNION", k0a, k0b)), [b"1", b"2", b"3"])
            self.assertEqual(c0.command("SINTER", k0a, k0b), [b"2"])
            self.assertEqual(c0.command("SDIFF", k0a, k0b), [b"1"])
            self.assertEqual(c1.command("SET", k1a, "hello"), b"OK")
            self.assertEqual(c1.command("RENAMENX", k1a, k1b), 1)
            self.assertEqual(c1.command("GET", k1b), b"hello")

    def test_durable_and_quorum_explicitly_refuse(self):
        from votes import Voter, bootstrap
        with ExitStack() as stack:
            def tmp():
                return Path(stack.enter_context(tempfile.TemporaryDirectory()))

            with server("--dir", tmp(), "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "s", "v"), b"OK")
                for cmd in (
                    ("HKEYS", "h"), ("HVALS", "h"), ("HSETNX", "h", "f", "1"), ("HSTRLEN", "h", "f"),
                    ("LSET", "l", "0", "x"), ("LTRIM", "l", "0", "1"), ("LREM", "l", "0", "x"),
                    ("SMISMEMBER", "st", "x"), ("SUNION", "st"), ("SINTER", "st"), ("SDIFF", "st"),
                    ("ZINCRBY", "z", "1", "m"), ("ZRANK", "z", "m"), ("ZREVRANK", "z", "m"),
                    ("ZREVRANGE", "z", "0", "-1"), ("ZCOUNT", "z", "-inf", "+inf"),
                ):
                    self.assertEqual(c.command(*cmd), NOT_VOLATILE, cmd)
                for cmd in (
                    ("RENAME", "s", "s2"), ("RENAMENX", "s", "s2"),
                    ("FLUSHDB",), ("FLUSHALL",),
                ):
                    self.assertEqual(c.command(*cmd), KS_NOT_VOLATILE, cmd)
                self.assertEqual(c.command("GET", "s"), b"v")

            port = free_range(4)
            paths = [tmp() for _ in range(3)]
            group = bootstrap(paths)
            voters = [Voter(p, port + 1 + i, i, group=group) for i, p in enumerate(paths)]
            for v in voters:
                stack.enter_context(v.running())
            config = ["--quorum", str(group), *(v.address() for v in voters)]
            with server(*config, "--dir", tmp(), port=port) as (p, _), Client(p) as c:
                self.assertEqual(c.command("SET", "s", "q"), b"OK")
                self.assertEqual(c.command("HSETNX", "h", "f", "1"), NOT_VOLATILE)
                self.assertEqual(c.command("ZINCRBY", "z", "1", "m"), NOT_VOLATILE)
                self.assertEqual(c.command("RENAME", "s", "s2"), KS_NOT_VOLATILE)
                self.assertEqual(c.command("FLUSHDB"), KS_NOT_VOLATILE)
                self.assertEqual(c.command("GET", "s"), b"q")
