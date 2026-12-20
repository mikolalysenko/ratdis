"""Live differential tests for the 25 wired Redis collection commands."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import socket
import tempfile
import time
import unittest

from test_cluster import free_range, moved, slot
from wire import Client, Error, frame, redis, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")

COLL_CMDS = (
    "HSET", "HGET", "HDEL", "HEXISTS", "HLEN", "HGETALL", "HMGET", "HINCRBY",
    "LPUSH", "RPUSH", "LPOP", "RPOP", "LLEN", "LRANGE", "LINDEX",
    "SADD", "SREM", "SISMEMBER", "SMEMBERS", "SCARD",
    "ZADD", "ZREM", "ZSCORE", "ZRANGE", "ZCARD",
)
WRONGTYPE = Error(b"WRONGTYPE Operation against a key holding the wrong kind of value")
NOT_VOLATILE = Error(b"ERR collections require volatile mode")


class Double(bytes):
    pass


def read_resp(f):
    line = f.readline()
    if not line.endswith(b"\r\n"):
        raise EOFError(line)
    tag, data = line[:1], line[1:-2]
    if tag == b"+":
        return data
    if tag == b"-":
        return Error(data)
    if tag == b":":
        return int(data)
    if tag == b",":
        return Double(data)
    if tag == b"_" and not data:
        return None
    if tag == b"%":
        return {read_resp(f): read_resp(f) for _ in range(int(data))}
    if tag == b"~":
        return [read_resp(f) for _ in range(int(data))]
    if tag == b"*":
        return [read_resp(f) for _ in range(int(data))]
    if tag == b"$":
        n = int(data)
        if n == -1:
            return None
        body = f.read(n)
        if len(body) == n and f.read(2) == b"\r\n":
            return body
    raise AssertionError(f"bad response {line!r}")


class RawClient:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.file = self.sock.makefile("rb")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.file.close()
        self.sock.close()

    def command(self, *args):
        self.sock.sendall(frame(*args))
        return read_resp(self.file)


class CollectionsLiveTest(unittest.TestCase):
    def _assert_same(self, cmd, got, want, mode):
        op = cmd[0].upper() if isinstance(cmd[0], str) else cmd[0].decode().upper()
        if op == "SMEMBERS" and isinstance(want, list):
            self.assertIs(type(got), type(want), (mode, cmd, got, want))
            self.assertEqual(sorted(got), sorted(want), (mode, cmd, got, want))
        elif op == "HGETALL" and mode == 2 and isinstance(want, list):
            self.assertIs(type(got), list, (mode, cmd, got, want))
            self.assertIs(type(want), list, (mode, cmd, got, want))
            self.assertEqual(len(got) % 2, 0, (mode, cmd, got))
            gd = dict(zip(got[0::2], got[1::2], strict=True))
            wd = dict(zip(want[0::2], want[1::2], strict=True))
            self.assertEqual(len(gd) * 2, len(got), (mode, cmd, got))
            self.assertEqual(gd, wd, (mode, cmd, got, want))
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
    def test_differential_all_25_commands_resp2_and_resp3(self):
        with redis(REDIS) as rp, server() as (port, _), RawClient(rp) as ref, RawClient(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                tag = f"m{mode}:"
                h, l, st, z, s = tag + "h", tag + "l", tag + "st", tag + "z", tag + "s"
                miss = tag + "missing"
                cmds = [
                    # Hash
                    ("HLEN", miss),
                    ("HGET", miss, "f"),
                    ("HEXISTS", miss, "f"),
                    ("HGETALL", miss),
                    ("HMGET", miss, "a", "b"),
                    ("HDEL", miss, "a"),
                    ("HSET", h, "b", "1", "a", "2"),
                    ("HSET", h, "b", "3", "c", b"\x00\xff"),
                    ("TYPE", h),
                    ("HLEN", h),
                    ("HGET", h, "b"),
                    ("HGET", h, "c"),
                    ("HGET", h, "nope"),
                    ("HEXISTS", h, "a"),
                    ("HEXISTS", h, "nope"),
                    ("HGETALL", h),
                    ("HMGET", h, "c", "nope", "a", "b", "missing"),
                    ("HINCRBY", h, "cnt", "10"),
                    ("HINCRBY", h, "cnt", "-15"),
                    ("HINCRBY", h, "b", "1"),
                    ("HINCRBY", h, "a", "abc"),
                    ("HSET", h, "bad", "notint"),
                    ("HINCRBY", h, "bad", "1"),
                    ("HINCRBY", h, "bad", "abc"),
                    ("HSET", h, "max", "9223372036854775807"),
                    ("HINCRBY", h, "max", "1"),
                    ("HSET", h, "min", "-9223372036854775808"),
                    ("HINCRBY", h, "min", "-1"),
                    ("HDEL", h, "nope"),
                    ("HDEL", h, "a", "b", "c", "cnt", "bad"),
                    ("HDEL", h, "max", "min"),
                    ("TYPE", h),
                    ("EXISTS", h),

                    # List
                    ("LLEN", miss),
                    ("LPOP", miss),
                    ("RPOP", miss),
                    ("LINDEX", miss, "0"),
                    ("LINDEX", miss, "abc"),
                    ("LRANGE", miss, "0", "-1"),
                    ("LRANGE", miss, "0", "abc"),
                    ("LPUSH", l, "a", "b", "c", "d", "e"),
                    ("TYPE", l),
                    ("LLEN", l),
                    ("RPUSH", l, "x", "y", "a"),
                    ("LRANGE", l, "0", "-1"),
                    ("LRANGE", l, "0", "-10"),
                    ("LRANGE", l, "-100", "-50"),
                    ("LRANGE", l, "-100", "-8"),
                    ("LRANGE", l, "-100", "0"),
                    ("LRANGE", l, "2", "1"),
                    ("LRANGE", l, "-3", "-1"),
                    ("LRANGE", l, "0", "abc"),
                    ("LRANGE", l, "abc", "1"),
                    ("LINDEX", l, "0"),
                    ("LINDEX", l, "-1"),
                    ("LINDEX", l, "-8"),
                    ("LINDEX", l, "-9"),
                    ("LINDEX", l, "8"),
                    ("LINDEX", l, "abc"),
                    ("LPOP", l),
                    ("RPOP", l),
                    ("LLEN", l),
                    ("DEL", l),
                    ("LPUSH", l, "only"),
                    ("LPOP", l),
                    ("TYPE", l),
                    ("RPUSH", l, "only2"),
                    ("RPOP", l),
                    ("TYPE", l),

                    # Set
                    ("SCARD", miss),
                    ("SISMEMBER", miss, "a"),
                    ("SMEMBERS", miss),
                    ("SREM", miss, "a"),
                    ("SADD", st, "z", "a", "m", "a", b"\x00\x01"),
                    ("TYPE", st),
                    ("SCARD", st),
                    ("SISMEMBER", st, "m"),
                    ("SISMEMBER", st, "nope"),
                    ("SMEMBERS", st),
                    ("SREM", st, "nope"),
                    ("SREM", st, "a", "m", "z", "nope"),
                    ("SCARD", st),
                    ("SREM", st, b"\x00\x01"),
                    ("TYPE", st),

                    # Sorted Set
                    ("ZCARD", miss),
                    ("ZSCORE", miss, "a"),
                    ("ZRANGE", miss, "0", "-1"),
                    ("ZRANGE", miss, "0", "abc"),
                    ("ZRANGE", miss, "0", "-1", "BAD"),
                    ("ZREM", miss, "a"),
                    ("ZADD", z, "2", "a", "1", "a"),
                    ("ZADD", z, "1", "b", "-5", "neg"),
                    ("ZADD", z, "-9007199254740992", "lo", "9007199254740992", "hi"),
                    ("ZADD", z, "5", "a"),
                    ("TYPE", z),
                    ("ZCARD", z),
                    ("ZSCORE", z, "a"),
                    ("ZSCORE", z, "lo"),
                    ("ZSCORE", z, "hi"),
                    ("ZSCORE", z, "nope"),
                    ("ZRANGE", z, "0", "-1"),
                    ("ZRANGE", z, "0", "-1", "WITHSCORES"),
                    ("ZRANGE", z, "0", "-10"),
                    ("ZRANGE", z, "-100", "-4"),
                    ("ZRANGE", z, "2", "1"),
                    ("ZRANGE", z, "0", "-1", "BAD"),
                    ("ZRANGE", z, "0", "abc"),
                    ("ZADD", z, "1", "m", "2"),
                    ("ZADD", z, "abc", "m"),
                    ("ZREM", z, "nope"),
                    ("ZREM", z, "lo", "hi", "neg", "b", "a"),
                    ("TYPE", z),

                    # Wrong arity checks for all 25 commands
                    ("HSET", h), ("HSET", h, "f"), ("HSET", h, "f", "1", "g"),
                    ("HGET", h), ("HGET", h, "f", "extra"),
                    ("HDEL", h),
                    ("HEXISTS", h), ("HEXISTS", h, "f", "extra"),
                    ("HLEN",), ("HLEN", h, "extra"),
                    ("HGETALL",), ("HGETALL", h, "extra"),
                    ("HMGET", h),
                    ("HINCRBY", h, "f"), ("HINCRBY", h, "f", "1", "extra"),
                    ("LPUSH", l), ("RPUSH", l),
                    ("LPOP",), ("LPOP", l, "1", "2"),
                    ("RPOP",), ("RPOP", l, "1", "2"),
                    ("LLEN",), ("LLEN", l, "extra"),
                    ("LRANGE", l, "0"), ("LRANGE", l, "0", "1", "extra"),
                    ("LINDEX", l), ("LINDEX", l, "0", "extra"),
                    ("SADD", st), ("SREM", st),
                    ("SISMEMBER", st), ("SISMEMBER", st, "a", "extra"),
                    ("SMEMBERS",), ("SMEMBERS", st, "extra"),
                    ("SCARD",), ("SCARD", st, "extra"),
                    ("ZADD", z), ("ZADD", z, "1"),
                    ("ZREM", z),
                    ("ZSCORE", z), ("ZSCORE", z, "a", "extra"),
                    ("ZRANGE", z, "0"), ("ZRANGE", z, "0", "-1", "WITHSCORES", "EXTRA"),
                    ("ZCARD",), ("ZCARD", z, "extra"),

                    # MGET returns null for non-string keys in live Redis 8.12.2
                    ("SET", s, "val"),
                    ("HSET", h, "f", "1"),
                    ("MGET", s, h, miss),
                ]
                for cmd in cmds:
                    got = c.command(*cmd)
                    want = ref.command(*cmd)
                    self._assert_same(cmd, got, want, mode)

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_wrongtype_matrix_and_binary_string_isolation(self):
        with redis(REDIS) as rp, server() as (port, _), RawClient(rp) as ref, RawClient(port) as c:
            for mode in (2, 3):
                ref.command("HELLO", mode)
                c.command("HELLO", mode)
                tag = f"w{mode}:"
                ts, th, tl, tst, tz = tag + "ts", tag + "th", tag + "tl", tag + "tst", tag + "tz"
                ov = tag + "ov"
                setup = [
                    ("SET", ts, "hello"),
                    ("HSET", th, "f", "1"),
                    ("RPUSH", tl, "x"),
                    ("SADD", tst, "x"),
                    ("ZADD", tz, "1", "x"),
                ]
                for cmd in setup:
                    self._assert_same(cmd, c.command(*cmd), ref.command(*cmd), mode)

                str_ops = [
                    ("GET",), ("GETDEL",), ("GETSET", "v"), ("GETEX",),
                    ("GETEX", "PERSIST"), ("GETEX", "EX", "10"),
                    ("GETRANGE", "0", "1"), ("SUBSTR", "0", "1"),
                    ("SETRANGE", "0", "x"), ("SETRANGE", "0", ""),
                    ("APPEND", "x"), ("STRLEN",),
                    ("INCR",), ("DECR",), ("INCRBY", "1"), ("DECRBY", "1"),
                ]
                for k in (th, tl, tst, tz):
                    for op in str_ops:
                        cmd = (op[0], k, *op[1:])
                        got, want = c.command(*cmd), ref.command(*cmd)
                        self._assert_same(cmd, got, want, mode)
                    # SET k v GET returns WRONGTYPE without overwriting
                    cmd = ("SET", k, "v", "GET")
                    self._assert_same(cmd, c.command(*cmd), ref.command(*cmd), mode)
                    self.assertNotEqual(c.command("TYPE", k), b"string")

                ops_by_kind = {
                    th: [("HSET", "f", "1"), ("HGET", "f"), ("HDEL", "f"), ("HEXISTS", "f"),
                         ("HLEN",), ("HGETALL",), ("HMGET", "f"), ("HINCRBY", "f", "1")],
                    tl: [("LPUSH", "x"), ("RPUSH", "x"), ("LPOP",), ("RPOP",),
                         ("LLEN",), ("LRANGE", "0", "-1"), ("LINDEX", "0")],
                    tst: [("SADD", "x"), ("SREM", "x"), ("SISMEMBER", "x"),
                          ("SMEMBERS",), ("SCARD",)],
                    tz: [("ZADD", "1", "x"), ("ZREM", "x"), ("ZSCORE", "x"),
                         ("ZRANGE", "0", "-1"), ("ZCARD",)],
                }
                all_keys = (ts, th, tl, tst, tz)
                for owner, ops in ops_by_kind.items():
                    for k in all_keys:
                        if k == owner:
                            continue
                        for op in ops:
                            cmd = (op[0], k, *op[1:])
                            self._assert_same(cmd, c.command(*cmd), ref.command(*cmd), mode)

                # Binary strings starting with collection header tags stay plain strings!
                for tag_byte in (1, 2, 3, 4):
                    payload = bytes([tag_byte, 1, 0, 0])
                    bk = f"{tag}bin{tag_byte}"
                    self.assertEqual(c.command("SET", bk, payload), b"OK")
                    self.assertEqual(c.command("TYPE", bk), b"string")
                    self.assertEqual(c.command("GET", bk), payload)
                    self.assertEqual(c.command("HGET", bk, "f"), WRONGTYPE)
                    self.assertEqual(c.command("LRANGE", bk, "0", "-1"), WRONGTYPE)
                    self.assertEqual(c.command("SMEMBERS", bk), WRONGTYPE)
                    self.assertEqual(c.command("ZRANGE", bk, "0", "-1"), WRONGTYPE)

                # SET / SETEX / PSETEX / MSET overwrite collections back to string
                self.assertEqual(c.command("SET", th, "now_str"), b"OK")
                self.assertEqual(c.command("TYPE", th), b"string")
                self.assertEqual(c.command("GET", th), b"now_str")
                self.assertEqual(c.command("SETEX", tl, "60", "s2"), b"OK")
                self.assertEqual(c.command("TYPE", tl), b"string")
                self.assertEqual(c.command("PSETEX", tst, "60000", "s3"), b"OK")
                self.assertEqual(c.command("TYPE", tst), b"string")
                self.assertEqual(c.command("MSET", tz, "s4"), b"OK")
                self.assertEqual(c.command("TYPE", tz), b"string")
                self.assertEqual(c.command("HSET", ov, "f", "1"), 1)
                self.assertEqual(c.command("SET", ov, "x", "NX"), None)
                self.assertEqual(c.command("SETNX", ov, "x"), 0)
                self.assertEqual(c.command("MSETNX", ov, "x", ov + "2", "y"), 0)
                self.assertEqual(c.command("TYPE", ov), b"hash")
                self.assertEqual(c.command("SET", ov, "x", "PXAT", "1"), b"OK")
                self.assertEqual(c.command("TYPE", ov), b"none")

    def test_key_lifecycle_ttl_evict_and_size_limit(self):
        with server() as (port, _), Client(port) as c:
            self.assertEqual(c.command("HSET", "h", "f", "1"), 1)
            self.assertEqual(c.command("RPUSH", "l", "a"), 1)
            self.assertEqual(c.command("SADD", "st", "m"), 1)
            self.assertEqual(c.command("ZADD", "z", "1", "m"), 1)
            self.assertEqual(c.command("DBSIZE"), 4)
            self.assertEqual(c.command("EXISTS", "h", "l", "st", "z"), 4)
            self.assertEqual(c.command("TOUCH", "h", "l", "st", "z"), 4)
            self.assertEqual(c.command("EXPIRE", "h", "60"), 1)
            self.assertGreater(c.command("TTL", "h"), 0)
            self.assertGreater(c.command("PTTL", "h"), 0)
            self.assertGreater(c.command("EXPIRETIME", "h"), 0)
            self.assertGreater(c.command("PEXPIRETIME", "h"), 0)
            # Mutations preserve deadline
            self.assertEqual(c.command("HSET", "h", "f2", "2"), 1)
            self.assertGreater(c.command("TTL", "h"), 0)
            self.assertEqual(c.command("HINCRBY", "h", "f", "1"), 2)
            self.assertGreater(c.command("TTL", "h"), 0)
            self.assertEqual(c.command("HDEL", "h", "f2"), 1)
            self.assertGreater(c.command("TTL", "h"), 0)
            self.assertEqual(c.command("PERSIST", "h"), 1)
            self.assertEqual(c.command("TTL", "h"), -1)
            self.assertEqual(c.command("UNLINK", "l", "st"), 2)
            self.assertEqual(c.command("DEL", "h", "z"), 2)
            self.assertEqual(c.command("DBSIZE"), 0)

            # Expiry removes collection
            self.assertEqual(c.command("SADD", "tmp", "a"), 1)
            self.assertEqual(c.command("PEXPIRE", "tmp", "150"), 1)
            time.sleep(0.25)
            self.assertEqual(c.command("TYPE", "tmp"), b"none")
            self.assertEqual(c.command("SCARD", "tmp"), 0)

            # Exact i64 extremes in collections.rt (Redis formats f64 via ld2string).
            self.assertEqual(c.command("ZADD", "zext", "-9223372036854775808", "lo", "9223372036854775807", "hi"), 2)
            self.assertEqual(c.command("ZSCORE", "zext", "lo"), b"-9223372036854775808")
            self.assertEqual(c.command("ZSCORE", "zext", "hi"), b"9223372036854775807")

            # Non-integer float scores rejected
            for bad in ("1.5", "nan", "inf", "-inf", "01", "9223372036854775808", "-9223372036854775809"):
                self.assertEqual(c.command("ZADD", "zf", bad, "m"), Error(b"ERR value is not a valid float"))

            # Encoded size > 4096 bytes rejected cleanly
            self.assertEqual(c.command("HSET", "big", "k", b"x" * 4090), Error(b"ERR item too large"))
            self.assertEqual(c.command("RPUSH", "bigl", b"x" * 4095), Error(b"ERR item too large"))
            self.assertEqual(c.command("SADD", "bigs", b"x" * 4095), Error(b"ERR item too large"))
            self.assertEqual(c.command("ZADD", "bigz", "1", b"x" * 4095), Error(b"ERR item too large"))
            self.assertEqual(c.command("TYPE", "big"), b"none")

        # SipHash-2-4 + --evict: fill server beyond 65,536 slots impossible fast,
        # so exercise mixed string + collection writes with --evict enabled.
        with server("--evict") as (port, _), Client(port) as c:
            self.assertEqual(c.command("COMMAND", "COUNT"), 72)
            for i in range(64):
                k = f"ev:{i}"
                self.assertEqual(c.command("HSET", k, "f", str(i)), 1)
                self.assertEqual(c.command("HGET", k, "f"), str(i).encode())
                self.assertEqual(c.command("TYPE", k), b"hash")
            self.assertEqual(c.command("SET", "ev:0", "str"), b"OK")
            self.assertEqual(c.command("TYPE", "ev:0"), b"string")
            self.assertEqual(c.command("GET", "ev:0"), b"str")

    def test_cluster_routing_and_discovery(self):
        base = free_range(2)
        with server("--cluster", str(base), "2", port=base) as (p0, _), \
             server("--cluster", str(base), "2", port=base + 1) as (p1, _), \
             Client(p0) as c0, Client(p1) as c1:
            self.assertEqual(c0.command("COMMAND", "COUNT"), 72)
            infos = c0.command("COMMAND", "INFO", *COLL_CMDS[:5])
            self.assertEqual(len(infos), 5)
            for name, info in zip(COLL_CMDS[:5], infos, strict=True):
                self.assertEqual(info[0], name.lower().encode())
                self.assertEqual(info[3:6], [1, 1, 1])

            k0 = next(f"c{i}" for i in range(1000) if slot(f"c{i}".encode()) < 8192)
            k1 = next(f"c{i}" for i in range(1000) if slot(f"c{i}".encode()) >= 8192)
            want_moved = Error(moved(slot(k1.encode()), base + 1))
            for args in (
                ("HSET", k1, "f", "1"), ("HGET", k1, "f"), ("HDEL", k1, "f"),
                ("HEXISTS", k1, "f"), ("HLEN", k1), ("HGETALL", k1),
                ("HMGET", k1, "f"), ("HINCRBY", k1, "f", "1"),
                ("LPUSH", k1, "a"), ("RPUSH", k1, "a"), ("LPOP", k1), ("RPOP", k1),
                ("LLEN", k1), ("LRANGE", k1, "0", "-1"), ("LINDEX", k1, "0"),
                ("SADD", k1, "a"), ("SREM", k1, "a"), ("SISMEMBER", k1, "a"),
                ("SMEMBERS", k1), ("SCARD", k1),
                ("ZADD", k1, "1", "a"), ("ZREM", k1, "a"), ("ZSCORE", k1, "a"),
                ("ZRANGE", k1, "0", "-1"), ("ZCARD", k1),
            ):
                self.assertEqual(c0.command(*args), want_moved, args)
            self.assertEqual(c0.command("HSET", k0, "f", "ok"), 1)
            self.assertEqual(c0.command("HGET", k0, "f"), b"ok")
            self.assertEqual(c1.command("SADD", k1, "ok"), 1)
            self.assertEqual(c1.command("SCARD", k1), 1)

    def test_durable_and_quorum_explicitly_reject_collections(self):
        from votes import Voter, bootstrap
        with ExitStack() as stack:
            def tmp():
                return Path(stack.enter_context(tempfile.TemporaryDirectory()))

            # Durable standalone WAL mode
            with server("--dir", tmp(), "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "s", "v"), b"OK")
                for cmd in (
                    ("HSET", "h", "f", "1"), ("HGET", "h", "f"), ("HDEL", "h", "f"),
                    ("HEXISTS", "h", "f"), ("HLEN", "h"), ("HGETALL", "h"),
                    ("HMGET", "h", "f"), ("HINCRBY", "h", "f", "1"),
                    ("LPUSH", "l", "a"), ("RPUSH", "l", "a"), ("LPOP", "l"), ("RPOP", "l"),
                    ("LLEN", "l"), ("LRANGE", "l", "0", "-1"), ("LINDEX", "l", "0"),
                    ("SADD", "st", "a"), ("SREM", "st", "a"), ("SISMEMBER", "st", "a"),
                    ("SMEMBERS", "st"), ("SCARD", "st"),
                    ("ZADD", "z", "1", "a"), ("ZREM", "z", "a"), ("ZSCORE", "z", "a"),
                    ("ZRANGE", "z", "0", "-1"), ("ZCARD", "z"),
                ):
                    self.assertEqual(c.command(*cmd), NOT_VOLATILE, cmd)
                self.assertEqual(c.command("GET", "s"), b"v")

            # 3-voter quorum mode
            port = free_range(4)
            paths = [tmp() for _ in range(3)]
            group = bootstrap(paths)
            voters = [Voter(p, port + 1 + i, i, group=group) for i, p in enumerate(paths)]
            for v in voters:
                stack.enter_context(v.running())
            config = ["--quorum", str(group), *(v.address() for v in voters)]
            with server(*config, "--dir", tmp(), port=port) as (p, _), Client(p) as c:
                self.assertEqual(c.command("SET", "s", "q"), b"OK")
                self.assertEqual(c.command("HSET", "h", "f", "1"), NOT_VOLATILE)
                self.assertEqual(c.command("ZADD", "z", "1", "m"), NOT_VOLATILE)
                self.assertEqual(c.command("GET", "s"), b"q")
