"""Extended string and multi-key commands across RESP2/3, WAL, cluster and quorum."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from test_cache import colliders
from test_cluster import free_range, moved, slot
from wire import Client, Error, frame, redis, reply, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")
EXT_CMDS = ("SUBSTR", "GETEX", "SETRANGE", "TOUCH", "MGET", "MSET", "MSETNX")
MULTI_CMDS = ("DEL", "EXISTS", "UNLINK", "TOUCH", "MGET", "MSET", "MSETNX")


class StringsExtended(unittest.TestCase):
    def _assert_matches(self, cmd, got, want, mode):
        self.assertIs(type(got), type(want), (mode, cmd, got, want))
        op = cmd[0].upper() if isinstance(cmd[0], str) else cmd[0].decode().upper()
        if op in ("TTL", "EXPIRETIME") and isinstance(want, int) and want >= 0:
            self.assertGreaterEqual(got, 0, (mode, cmd, got, want))
            self.assertLessEqual(abs(got - want), 2, (mode, cmd, got, want))
        elif op in ("PTTL", "PEXPIRETIME") and isinstance(want, int) and want >= 0:
            self.assertGreaterEqual(got, 0, (mode, cmd, got, want))
            self.assertLessEqual(abs(got - want), 2000, (mode, cmd, got, want))
        else:
            self.assertEqual(got, want, (mode, cmd, got, want))

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_differential_set_exat_pxat(self):
        k = b"exat:\x00\xff"
        future_s = str(int(time.time()) + 600)
        future_ms = str(int(time.time() * 1000) + 600_000)
        with redis(REDIS) as rp, server() as (port, _), Client(rp) as ref, Client(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                cmds = [
                    # Invalid / non-positive / conflict / syntax errors
                    ("SET", k, "v", "EXAT"),
                    ("SET", k, "v", "PXAT"),
                    ("SET", k, "v", "EXAT", "0"),
                    ("SET", k, "v", "EXAT", "-1"),
                    ("SET", k, "v", "EXAT", "-9223372036854775808"),
                    ("SET", k, "v", "EXAT", "9223372036854776"),
                    ("SET", k, "v", "EXAT", "9223372036854775808"),
                    ("SET", k, "v", "EXAT", "01"),
                    ("SET", k, "v", "EXAT", "+1"),
                    ("SET", k, "v", "EXAT", "abc"),
                    ("SET", k, "v", "PXAT", "0"),
                    ("SET", k, "v", "PXAT", "-5"),
                    ("SET", k, "v", "PXAT", "9223372036854775808"),
                    ("SET", k, "v", "PXAT", "abc"),
                    ("SET", k, "v", "EX", "10", "EXAT", future_s),
                    ("SET", k, "v", "EXAT", future_s, "EX", "10"),
                    ("SET", k, "v", "PX", "10", "PXAT", future_ms),
                    ("SET", k, "v", "EXAT", future_s, "PXAT", future_ms),
                    ("SET", k, "v", "KEEPTTL", "EXAT", future_s),
                    ("SET", k, "v", "PXAT", future_ms, "KEEPTTL"),
                    # Future absolute timestamps + repeated option (last wins)
                    ("DEL", k),
                    ("SET", k, b"a", "EXAT", future_s),
                    ("GET", k),
                    ("TTL", k),
                    ("SET", k, b"b", "PXAT", future_ms),
                    ("PTTL", k),
                    ("SET", k, b"c", "EXAT", "1", "EXAT", future_s),
                    ("GET", k),
                    ("TTL", k),
                    # Past absolute timestamps across all flag combinations
                    ("DEL", k),
                    ("SET", k, b"x", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"x", "PXAT", "1"), ("GET", k),
                    ("SET", k, b"x", "XX", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"x", "GET", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"x", "NX", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"x", "NX", "GET", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"x", "XX", "GET", "EXAT", "1"), ("GET", k),
                    # Existing key with past EXAT/PXAT
                    ("SET", k, b"old1"), ("SET", k, b"new", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"old2"), ("SET", k, b"new", "PXAT", "1"), ("GET", k),
                    ("SET", k, b"old3"), ("SET", k, b"new", "GET", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"old4"), ("SET", k, b"new", "XX", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"old5"), ("SET", k, b"new", "XX", "GET", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"old6"), ("SET", k, b"new", "NX", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"old7"), ("SET", k, b"new", "NX", "GET", "EXAT", "1"), ("GET", k),
                    ("SET", k, b"old8"), ("SET", k, b"new", "EXAT", future_s, "GET"), ("GET", k),
                    ("SET", k, b"old9"), ("SET", k, b"new", "PXAT", "9223372036854775807"), ("GET", k),
                    ("SET", k, b"old10"), ("SET", k, b"new", "EXAT", "9223372036854775"), ("GET", k),
                ]
                want = ref.pipeline(cmds)
                got = c.pipeline(cmds)
                for cmd, w, g in zip(cmds, want, got, strict=True):
                    self._assert_matches(cmd, g, w, mode)

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_differential_substr_getex_setrange(self):
        k = b"s:\x00\xff"
        future_s = str(int(time.time()) + 500)
        future_ms = str(int(time.time() * 1000) + 500_000)
        with redis(REDIS) as rp, server() as (port, _), Client(rp) as ref, Client(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                cmds = [
                    # SUBSTR (exact alias of GETRANGE)
                    ("sUbStR",), ("SUBSTR", k, "0"), ("SUBSTR", k, "0", "1", "x"),
                    ("DEL", k),
                    ("SUBSTR", k, "0", "5"),
                    ("SUBSTR", k, "abc", "1"),
                    ("SET", k, b"hello\x00world"),
                    ("SUBSTR", k, "1", "4"),
                    ("SUBSTR", k, "-5", "-1"),
                    ("SUBSTR", k, "0", "-1"),
                    ("SUBSTR", k, "3", "1"),
                    ("SUBSTR", k, "100", "200"),
                    # GETEX
                    ("gEtEx",),
                    ("GETEX", k, "FOO"),
                    ("GETEX", k, "EX"),
                    ("GETEX", k, "PERSIST", "extra"),
                    ("GETEX", k, "EX", "10", "extra"),
                    ("DEL", k),
                    ("GETEX", k),
                    ("GETEX", k, "PERSIST"),
                    ("GETEX", k, "EX", "0"),
                    ("GETEX", k, "EX", "abc"),
                    ("GETEX", k, "EX", "9223372036854776"),
                    ("GETEX", k, "EXAT", "0"),
                    ("GETEX", k, "EXAT", "1"),
                    ("GETEX", k, "PXAT", "1"),
                    ("SET", k, b"val\x00", "EX", "400"),
                    ("GETEX", k), ("TTL", k),
                    ("GETEX", k, "EX", "0"),
                    ("GETEX", k, "EX", "-1"),
                    ("GETEX", k, "EX", "9223372036854776"),
                    ("GETEX", k, "EX", "9223372036854775"),
                    ("GETEX", k, "PX", "0"),
                    ("GETEX", k, "PX", "9223372036854775808"),
                    ("GETEX", k, "EXAT", "0"),
                    ("GETEX", k, "EXAT", "-1"),
                    ("GETEX", k, "EX", "abc"),
                    ("GETEX", k, "EX", "120"), ("TTL", k),
                    ("GETEX", k, "PX", "120000"), ("PTTL", k),
                    ("GETEX", k, "EXAT", future_s), ("TTL", k),
                    ("GETEX", k, "PXAT", future_ms), ("PTTL", k),
                    ("GETEX", k, "PERSIST"), ("TTL", k),
                    ("GETEX", k, "PERSIST"), ("TTL", k),
                    ("GETEX", k, "EXAT", "1"), ("GET", k),
                    ("SET", k, b"val2", "EX", "300"),
                    ("GETEX", k, "PXAT", "1"), ("GET", k),
                    # SETRANGE
                    ("sEtRaNgE",), ("SETRANGE", k, "0"), ("SETRANGE", k, "0", "a", "b"),
                    ("DEL", k),
                    ("SETRANGE", k, "0", b""), ("EXISTS", k),
                    ("SETRANGE", k, "5", b""), ("EXISTS", k),
                    ("SETRANGE", k, "5000", b""), ("EXISTS", k),
                    ("SETRANGE", k, "9223372036854775807", b""), ("EXISTS", k),
                    ("SETRANGE", k, "9223372036854775808", b""),
                    ("SETRANGE", k, "-1", b"a"),
                    ("SETRANGE", k, "-0", b""),
                    ("SETRANGE", k, "abc", b"a"),
                    ("SETRANGE", k, "01", b"a"),
                    ("SETRANGE", k, "536870912", b"a"),
                    ("SETRANGE", k, "5", b"ab"), ("GET", k),
                    ("SET", k, b"hello", "EX", "500"),
                    ("SETRANGE", k, "2", b""), ("GET", k), ("TTL", k),
                    ("SETRANGE", k, "10", b""), ("GET", k),
                    ("SETRANGE", k, "1", b"XY"), ("GET", k), ("TTL", k),
                    ("SETRANGE", k, "4", b"1234"), ("GET", k),
                    ("SETRANGE", k, "10", b"Z"), ("GET", k), ("TTL", k),
                ]
                want = ref.pipeline(cmds)
                got = c.pipeline(cmds)
                for cmd, w, g in zip(cmds, want, got, strict=True):
                    self._assert_matches(cmd, g, w, mode)

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_differential_multikey_and_touch(self):
        k1, k2, k3, k4, k5, k6 = (b"m1\x00", b"m2", b"m3\xff", b"m4", b"m5", b"m6")
        with redis(REDIS) as rp, server() as (port, _), Client(rp) as ref, Client(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                cmds = [
                    # Arity errors
                    ("DEL",), ("EXISTS",), ("UNLINK",), ("TOUCH",),
                    ("MGET",), ("MSET",), ("MSET", "a"), ("MSETNX",), ("MSETNX", "a"),
                    ("MSET", "a", "1", "b"), ("MSETNX", "a", "1", "b"),
                    # Clean slate
                    ("DEL", k1, k2, k3, k4, k5, k6),
                    ("EXISTS", k1, k2, k3, k4, k5, k6),
                    ("TOUCH", k1, k2, k3, k4, k5, k6),
                    ("MGET", k1, k2, k3, k4, k5, k6),
                    # Single & multi MSET (up to 3 pairs), duplicate last-wins
                    ("MSET", k1, b"v1\x00"),
                    ("MSET", k2, b"v2", k3, b"v3\xff"),
                    ("MSET", k4, b"a", k5, b"b", k6, b"c"),
                    ("MSET", k1, b"first", k1, b"second"),
                    ("MGET", k1, k2, k3, k4, k5, k6),
                    ("MGET", k1),
                    ("MGET", k1, b"missing", k3),
                    # EXISTS & TOUCH with duplicates & missing
                    ("EXISTS", k1), ("TOUCH", k1),
                    ("EXISTS", k1, k1, b"missing", k2, k3, k4),
                    ("TOUCH", k1, k1, b"missing", k2, k3, k4),
                    # MSETNX partial-exists is atomic no-op; fresh duplicate writes last & returns 1
                    ("MSETNX", b"nx1", b"a", k1, b"overwrite"),
                    ("GET", b"nx1"), ("GET", k1),
                    ("MSETNX", b"nx1", b"1", b"nx1", b"2"),
                    ("GET", b"nx1"),
                    ("MSETNX", b"nx2", b"x", b"nx3", b"y", b"nx4", b"z"),
                    ("MGET", b"nx2", b"nx3", b"nx4"),
                    # Multi DEL & UNLINK with duplicates
                    ("DEL", k1, k1, b"missing", k2),
                    ("UNLINK", k3, k3, b"missing", k4, k5, k6),
                    ("DEL", b"nx1", b"nx2", b"nx3", b"nx4"),
                    ("MGET", k1, k2, k3, k4, k5, k6),
                ]
                want = ref.pipeline(cmds)
                got = c.pipeline(cmds)
                for cmd, w, g in zip(cmds, want, got, strict=True):
                    self._assert_matches(cmd, g, w, mode)

    def test_bounds_and_bucket_full_atomicity(self):
        with server() as (port, _), Client(port) as c:
            # SETRANGE value length bounds (MAX_VALUE = 4096)
            self.assertEqual(c.command("SETRANGE", "sr", "4095", b"z"), 4096)
            self.assertEqual(c.command("STRLEN", "sr"), 4096)
            self.assertEqual(c.command("SETRANGE", "sr", "4096", b"z"), b"ERR item too large")
            self.assertEqual(c.command("SETRANGE", "sr", "0", b"z" * 4097), b"ERR item too large")
            self.assertEqual(c.command("SETRANGE", b"k" * 513, "0", b"a"), b"ERR item too large")
            self.assertEqual(c.command("GETEX", b"k" * 513), b"ERR item too large")
            self.assertEqual(c.command("SUBSTR", b"k" * 513, "0", "1"), b"ERR item too large")
            # Multi-key oversize key/value
            k513 = b"k" * 513
            v4097 = b"v" * 4097
            for op in ("DEL", "EXISTS", "UNLINK", "TOUCH", "MGET"):
                self.assertEqual(c.command(op, "a", k513), b"ERR item too large", op)
            for op in ("MSET", "MSETNX"):
                self.assertEqual(c.command(op, "a", "1", k513, "2"), b"ERR item too large", op)
                self.assertEqual(c.command(op, "a", "1", "b", v4097), b"ERR item too large", op)
            # Full bucket atomicity for MSET & MSETNX (durable mode uses deterministic FNV-1a).
            keys = colliders(18)
            with tempfile.TemporaryDirectory() as d, server("--dir", d, "--init") as (dport, _), Client(dport) as dc:
                self.assertEqual(dc.pipeline([("SET", k, "old") for k in keys[:15]]), [b"OK"] * 15)
                # 1 free slot left; MSET of 2 new keys must fail atomically!
                self.assertEqual(dc.command("MSET", keys[15], "bad1", keys[16], "bad2"), b"OOM bucket full")
                self.assertEqual(dc.command("MGET", keys[15], keys[16]), [None, None])
                # Updating an existing key + adding 1 new key fits!
                self.assertEqual(dc.command("MSET", keys[0], "upd", keys[15], "new"), b"OK")
                self.assertEqual(dc.command("MGET", keys[0], keys[15]), [b"upd", b"new"])
                # Now bucket is full; updating 2 existing keys still fits!
                self.assertEqual(dc.command("MSET", keys[0], "u1", keys[1], "u2"), b"OK")
                # Existing + new must fail atomically without updating keys[0]!
                self.assertEqual(dc.command("MSET", keys[0], "nope", keys[16], "nope"), b"OOM bucket full")
                self.assertEqual(dc.command("GET", keys[0]), b"u1")
                self.assertIsNone(dc.command("GET", keys[16]))
                # SETRANGE on full bucket
                self.assertEqual(dc.command("SETRANGE", keys[16], "0", "x"), b"OOM bucket full")
            # 8-element array exceeds ARGS=7 frame limit -> protocol error
            with Client(port) as peer:
                peer.sock.sendall(frame("MGET", "a", "b", "c", "d", "e", "f", "g"))
                self.assertIsInstance(reply(peer.file), Error)

    def test_durability_restart_and_pipeline_split(self):
        with tempfile.TemporaryDirectory() as d:
            wal = Path(d) / "ratdis.wal"
            future_s = str(int(time.time()) + 600)
            with server("--dir", d, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "exat", "v1", "EXAT", future_s), b"OK")
                d_exat = c.command("PEXPIRETIME", "exat")
                self.assertEqual(c.command("SET", "gone", "v2"), b"OK")
                self.assertEqual(c.command("SET", "gone", "v3", "EXAT", "1"), b"OK")
                self.assertEqual(c.command("SET", "gx", "gval", "EX", "600"), b"OK")
                self.assertEqual(c.command("GETEX", "gx", "EX", "400"), b"gval")
                d_gx = c.command("PEXPIRETIME", "gx")
                self.assertEqual(c.command("SET", "gxp", "pval", "EX", "600"), b"OK")
                self.assertEqual(c.command("GETEX", "gxp", "PERSIST"), b"pval")
                self.assertEqual(c.command("SET", "gxd", "dval"), b"OK")
                self.assertEqual(c.command("GETEX", "gxd", "PXAT", "1"), b"dval")
                self.assertEqual(c.command("SETRANGE", "sr", "3", "abc"), 6)
                self.assertEqual(c.command("SET", "sre", "hello", "EX", "600"), b"OK")
                d_sre = c.command("PEXPIRETIME", "sre")
                self.assertEqual(c.command("SETRANGE", "sre", "1", "XY"), 5)
                self.assertEqual(c.command("MSET", "mk1", "mv1", "mk2", "mv2", "mk3", "mv3"), b"OK")
                self.assertEqual(c.command("MSETNX", "nx1", "1", "nx2", "2"), 1)
                self.assertEqual(c.command("DEL", "mk2", "mk2", "missing"), 1)
                self.assertEqual(c.command("UNLINK", "mk3", "missing"), 1)
                # No-ops do not grow WAL
                before = wal.read_bytes()
                self.assertEqual(c.command("GETEX", "gxp", "PERSIST"), b"pval")
                self.assertEqual(c.command("SETRANGE", "sr", "0", ""), 6)
                self.assertEqual(c.command("SETRANGE", "sr_none", "5", ""), 0)
                self.assertEqual(c.command("EXISTS", "mk1", "mk2"), 1)
                self.assertEqual(c.command("TOUCH", "mk1", "mk2"), 1)
                self.assertEqual(c.command("MGET", "mk1", "mk2"), [b"mv1", None])
                self.assertEqual(c.command("MSETNX", "mk1", "no", "fresh", "no"), 0)
                self.assertEqual(wal.read_bytes(), before)
                # Expired observation in multi-key EXISTS writes only a 28-byte clock tick
                self.assertEqual(c.command("SET", "exp", "v", "PX", "10"), b"OK")
                size0 = wal.stat().st_size
                time.sleep(0.05)
                self.assertEqual(c.command("EXISTS", "exp", "mk1"), 1)
                self.assertEqual(wal.stat().st_size, size0 + 28)
                # Pipeline budget split with 3-pair MSETs exceeding 12072 bytes
                big = b"b" * 2000
                cmds = [("MSET", f"p{i}a", big, f"p{i}b", big, f"p{i}c", big) for i in range(10)] + [("PING",)]
                self.assertEqual(c.pipeline(cmds), [b"OK"] * 10 + [b"PONG"])
            with server("--dir", d) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "exat"), b"v1")
                self.assertEqual(c.command("PEXPIRETIME", "exat"), d_exat)
                self.assertIsNone(c.command("GET", "gone"))
                self.assertEqual(c.command("GET", "gx"), b"gval")
                self.assertEqual(c.command("PEXPIRETIME", "gx"), d_gx)
                self.assertEqual(c.command("GET", "gxp"), b"pval")
                self.assertEqual(c.command("PTTL", "gxp"), -1)
                self.assertIsNone(c.command("GET", "gxd"))
                self.assertEqual(c.command("GET", "sr"), b"\x00\x00\x00abc")
                self.assertEqual(c.command("GET", "sre"), b"hXYlo")
                self.assertEqual(c.command("PEXPIRETIME", "sre"), d_sre)
                self.assertEqual(c.command("MGET", "mk1", "mk2", "mk3", "nx1", "nx2"),
                                 [b"mv1", None, None, b"1", b"2"])
                self.assertIsNone(c.command("GET", "exp"))
                self.assertIsNone(c.command("GET", "sr_none"))
                self.assertEqual(c.command("STRLEN", "p9c"), 2000)

    def test_cluster_redirects_crossslot_and_discovery(self):
        base = free_range(3)
        with server("--cluster", str(base), "3", port=base), Client(base) as c:
            k1, k2 = b"{foo}1", b"{foo}2"
            other_slot = b"{bar}1"
            self.assertNotEqual(slot(k1), slot(other_slot))
            dest = base + slot(k1) * 3 // 16384
            self.assertNotEqual(base, dest)
            want = moved(slot(k1), dest)
            cross = b"CROSSSLOT Keys in request don't hash to the same slot"
            # Single-key redirects
            for cmd in (
                ("SUBSTR", k1, "0", "1"), ("GETEX", k1, "PERSIST"),
                ("SETRANGE", k1, "0", "a"), ("TOUCH", k1),
                ("MGET", k1), ("MSET", k1, "v"), ("MSETNX", k1, "v"),
            ):
                self.assertEqual(c.command(*cmd), want, cmd)
            # Same-slot multi-key redirects
            for cmd in (
                ("DEL", k1, k2), ("EXISTS", k1, k2), ("UNLINK", k1, k2),
                ("TOUCH", k1, k2), ("MGET", k1, k2),
                ("MSET", k1, "1", k2, "2"), ("MSETNX", k1, "1", k2, "2"),
            ):
                self.assertEqual(c.command(*cmd), want, cmd)
            # Cross-slot errors
            for cmd in (
                ("DEL", k1, other_slot), ("EXISTS", k1, other_slot), ("UNLINK", k1, other_slot),
                ("TOUCH", k1, other_slot), ("MGET", k1, other_slot),
                ("MSET", k1, "1", other_slot, "2"), ("MSETNX", k1, "1", other_slot, "2"),
            ):
                self.assertEqual(c.command(*cmd), cross, cmd)
            # Discovery
            self.assertEqual(c.command("COMMAND", "COUNT"), 92)
            infos = c.command("COMMAND", "INFO", *EXT_CMDS[:5])
            self.assertEqual(len(infos), 5)
            for name, info in zip(EXT_CMDS[:5], infos, strict=True):
                self.assertIsInstance(info, list, name)
                self.assertEqual(info[0], name.lower().encode())
            infos2 = c.command("COMMAND", "INFO", *EXT_CMDS[5:])
            self.assertEqual(len(infos2), 2)
            for name, info in zip(EXT_CMDS[5:], infos2, strict=True):
                self.assertIsInstance(info, list, name)
                self.assertEqual(info[0], name.lower().encode())
            self.assertEqual(len(c.command("COMMAND")), 92)

    def test_quorum_replication_and_failover(self):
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
            future_s = str(int(time.time()) + 600)
            with server(*config, "--dir", tmp(), port=port) as (p, _), Client(p) as c:
                self.assertEqual(c.command("SET", "exat", "hello", "EXAT", future_s), b"OK")
                d_exat = c.command("PEXPIRETIME", "exat")
                self.assertEqual(c.command("GETEX", "exat", "EX", "400"), b"hello")
                d_gx = c.command("PEXPIRETIME", "exat")
                self.assertEqual(c.command("SETRANGE", "sr", "2", "xy"), 4)
                self.assertEqual(c.command("MSET", "a", "1", "b", "2", "c", "3"), b"OK")
                self.assertEqual(c.command("MSETNX", "d", "4", "e", "5"), 1)
                self.assertEqual(c.command("DEL", "b", "b", "missing"), 1)
                self.assertEqual(c.command("UNLINK", "c"), 1)
                self.assertEqual(c.command("TOUCH", "a", "d", "missing"), 2)
                self.assertEqual(c.command("SUBSTR", "exat", "1", "3"), b"ell")
            with server(*config, "--dir", tmp(), "--standby", port=port) as (p, _), Client(p) as c:
                self.assertEqual(c.command("GET", "exat"), b"hello")
                self.assertEqual(c.command("PEXPIRETIME", "exat"), d_gx)
                self.assertNotEqual(d_exat, 0)
                self.assertEqual(c.command("GET", "sr"), b"\x00\x00xy")
                self.assertEqual(c.command("MGET", "a", "b", "c", "d", "e"),
                                 [b"1", None, None, b"4", b"5"])
