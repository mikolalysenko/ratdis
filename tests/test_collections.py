"""Verification tests for the pure Redis collection codec and engine (`src/collections.rt`)."""
import os
import shutil
import struct
import subprocess
import unittest

from wire import Client, Error, SERVER, redis

MAX_VALUE = 4096
HEADER_LEN = 4
TAG_HASH = 1
TAG_LIST = 2
TAG_SET = 3
TAG_ZSET = 4
VERSION = 1
SIGN_BIAS = 1 << 63
I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")


def _blob(data: bytes) -> bytes:
    return struct.pack("<H", len(data)) + data


def _read_blob(buf: bytes, pos: int) -> tuple[bytes, int]:
    if len(buf) - pos < 2:
        raise ValueError("malformed: truncated length")
    (n,) = struct.unpack_from("<H", buf, pos)
    pos += 2
    if len(buf) - pos < n:
        raise ValueError("malformed: truncated payload")
    return buf[pos:pos + n], pos + n


def _score_key(score: int) -> int:
    if not (I64_MIN <= score <= I64_MAX):
        raise ValueError("score out of i64 range")
    return SIGN_BIAS + score


def _score_from_key(key: int) -> int:
    return key - SIGN_BIAS


def ref_encode_hash(items: list[tuple[bytes, bytes]]) -> bytes:
    out = bytearray([TAG_HASH, VERSION]) + struct.pack("<H", len(items))
    prev = None
    for k, v in items:
        if prev is not None and not (prev < k):
            raise ValueError("malformed: hash keys unsorted or duplicate")
        prev = k
        out += _blob(k) + _blob(v)
    if len(out) > MAX_VALUE:
        raise OverflowError("too large")
    return bytes(out)


def ref_decode_hash(buf: bytes) -> list[tuple[bytes, bytes]]:
    if len(buf) > MAX_VALUE:
        raise OverflowError("too large")
    if len(buf) < HEADER_LEN or buf[0] not in (1, 2, 3, 4) or buf[1] != VERSION:
        raise ValueError("malformed header")
    if buf[0] != TAG_HASH:
        raise TypeError("WRONGTYPE")
    (count,) = struct.unpack_from("<H", buf, 2)
    pos = HEADER_LEN
    out = []
    prev = None
    for _ in range(count):
        k, pos = _read_blob(buf, pos)
        v, pos = _read_blob(buf, pos)
        if prev is not None and not (prev < k):
            raise ValueError("malformed: hash keys unsorted or duplicate")
        prev = k
        out.append((k, v))
    if pos != len(buf):
        raise ValueError("malformed: trailing bytes")
    return out


def ref_encode_list(items: list[bytes]) -> bytes:
    out = bytearray([TAG_LIST, VERSION]) + struct.pack("<H", len(items))
    for item in items:
        out += _blob(item)
    if len(out) > MAX_VALUE:
        raise OverflowError("too large")
    return bytes(out)


def ref_decode_list(buf: bytes) -> list[bytes]:
    if len(buf) > MAX_VALUE:
        raise OverflowError("too large")
    if len(buf) < HEADER_LEN or buf[0] not in (1, 2, 3, 4) or buf[1] != VERSION:
        raise ValueError("malformed header")
    if buf[0] != TAG_LIST:
        raise TypeError("WRONGTYPE")
    (count,) = struct.unpack_from("<H", buf, 2)
    pos = HEADER_LEN
    out = []
    for _ in range(count):
        item, pos = _read_blob(buf, pos)
        out.append(item)
    if pos != len(buf):
        raise ValueError("malformed: trailing bytes")
    return out


def ref_encode_set(members: list[bytes]) -> bytes:
    out = bytearray([TAG_SET, VERSION]) + struct.pack("<H", len(members))
    prev = None
    for m in members:
        if prev is not None and not (prev < m):
            raise ValueError("malformed: set members unsorted or duplicate")
        prev = m
        out += _blob(m)
    if len(out) > MAX_VALUE:
        raise OverflowError("too large")
    return bytes(out)


def ref_decode_set(buf: bytes) -> list[bytes]:
    if len(buf) > MAX_VALUE:
        raise OverflowError("too large")
    if len(buf) < HEADER_LEN or buf[0] not in (1, 2, 3, 4) or buf[1] != VERSION:
        raise ValueError("malformed header")
    if buf[0] != TAG_SET:
        raise TypeError("WRONGTYPE")
    (count,) = struct.unpack_from("<H", buf, 2)
    pos = HEADER_LEN
    out = []
    prev = None
    for _ in range(count):
        m, pos = _read_blob(buf, pos)
        if prev is not None and not (prev < m):
            raise ValueError("malformed: set members unsorted or duplicate")
        prev = m
        out.append(m)
    if pos != len(buf):
        raise ValueError("malformed: trailing bytes")
    return out


def ref_encode_zset(entries: list[tuple[int, bytes]]) -> bytes:
    out = bytearray([TAG_ZSET, VERSION]) + struct.pack("<H", len(entries))
    prev = None
    seen = set()
    for score, member in entries:
        key = (_score_key(score), member)
        if prev is not None and not (prev < key):
            raise ValueError("malformed: zset unsorted")
        if member in seen:
            raise ValueError("malformed: duplicate zset member")
        prev = key
        seen.add(member)
        out += struct.pack("<Q", key[0]) + _blob(member)
    if len(out) > MAX_VALUE:
        raise OverflowError("too large")
    return bytes(out)


def ref_decode_zset(buf: bytes) -> list[tuple[int, bytes]]:
    if len(buf) > MAX_VALUE:
        raise OverflowError("too large")
    if len(buf) < HEADER_LEN or buf[0] not in (1, 2, 3, 4) or buf[1] != VERSION:
        raise ValueError("malformed header")
    if buf[0] != TAG_ZSET:
        raise TypeError("WRONGTYPE")
    (count,) = struct.unpack_from("<H", buf, 2)
    pos = HEADER_LEN
    out = []
    prev = None
    seen = set()
    for _ in range(count):
        if len(buf) - pos < 8:
            raise ValueError("malformed: truncated score")
        (skey,) = struct.unpack_from("<Q", buf, pos)
        pos += 8
        m, pos = _read_blob(buf, pos)
        pair = (skey, m)
        if prev is not None and not (prev < pair):
            raise ValueError("malformed: zset unsorted")
        if m in seen:
            raise ValueError("malformed: duplicate zset member")
        prev = pair
        seen.add(m)
        out.append((_score_from_key(skey), m))
    if pos != len(buf):
        raise ValueError("malformed: trailing bytes")
    return out


def ref_range_bounds(length: int, start: int, stop: int) -> tuple[int, int]:
    """Exact Redis 8.12.2 LRANGE / ZRANGE index clamping."""
    if length == 0 or stop < -length or start >= length:
        return (0, 0)
    lo = max(0, length + start) if start < 0 else start
    hi_incl = length + stop if stop < 0 else min(length - 1, stop)
    if hi_incl < lo:
        return (0, 0)
    return (lo, hi_incl + 1)


class CollectionsTest(unittest.TestCase):
    def test_builtin_self_check(self):
        proc = subprocess.run(
            [SERVER, "--collections-check"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "ratdis: collections OK")

    def test_invalid_collections_check_args(self):
        for args in (["--collections-check", "extra"], ["--collections-check", "a", "b"]):
            with self.subTest(args=args):
                proc = subprocess.run(
                    [SERVER, *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertNotEqual(proc.returncode, 0)

    def test_reference_codec_roundtrip_and_rejections(self):
        h = ref_encode_hash([(b"", b""), (b"a", b"2"), (b"b", b"3")])
        self.assertEqual(ref_decode_hash(h), [(b"", b""), (b"a", b"2"), (b"b", b"3")])
        self.assertEqual(h[:2], bytes([TAG_HASH, VERSION]))
        with self.assertRaises(TypeError):
            ref_decode_list(h)
        with self.assertRaises(ValueError):
            ref_decode_hash(h + b"\x00")
        with self.assertRaises(ValueError):
            ref_decode_hash(bytes([TAG_HASH, 2, 0, 0]))
        with self.assertRaises(ValueError):
            ref_decode_hash(bytes([9, VERSION, 0, 0]))
        with self.assertRaises(ValueError):
            ref_decode_hash(bytes([1, 1, 2, 0, 1, 0, ord("a"), 0, 0, 1, 0, ord("a"), 0, 0]))
        with self.assertRaises(OverflowError):
            ref_decode_hash(b"\x01\x01\x00\x00" + b"\x00" * 4093)

        lst = ref_encode_list([b"c", b"b", b"a", b"c"])
        self.assertEqual(ref_decode_list(lst), [b"c", b"b", b"a", b"c"])
        with self.assertRaises(TypeError):
            ref_decode_set(lst)
        with self.assertRaises(ValueError):
            ref_decode_list(lst[:-1])

        st = ref_encode_set([b"a", b"m", b"z"])
        self.assertEqual(ref_decode_set(st), [b"a", b"m", b"z"])
        with self.assertRaises(ValueError):
            ref_decode_set(bytes([3, 1, 2, 0, 1, 0, ord("b"), 1, 0, ord("a")]))
        with self.assertRaises(ValueError):
            ref_decode_set(bytes([3, 1, 2, 0, 1, 0, ord("a"), 1, 0, ord("a")]))

        zs = ref_encode_zset([(I64_MIN, b"lo"), (0, b"mid"), (1, b"a"), (1, b"b"), (I64_MAX, b"hi")])
        self.assertEqual(
            ref_decode_zset(zs),
            [(I64_MIN, b"lo"), (0, b"mid"), (1, b"a"), (1, b"b"), (I64_MAX, b"hi")],
        )
        with self.assertRaises(TypeError):
            ref_decode_hash(zs)
        dup_member = bytearray([TAG_ZSET, VERSION, 2, 0])
        dup_member += struct.pack("<Q", _score_key(1)) + _blob(b"x")
        dup_member += struct.pack("<Q", _score_key(2)) + _blob(b"x")
        with self.assertRaises(ValueError):
            ref_decode_zset(bytes(dup_member))
        unsorted_z = bytearray([TAG_ZSET, VERSION, 2, 0])
        unsorted_z += struct.pack("<Q", _score_key(2)) + _blob(b"a")
        unsorted_z += struct.pack("<Q", _score_key(1)) + _blob(b"b")
        with self.assertRaises(ValueError):
            ref_decode_zset(bytes(unsorted_z))

    def test_range_bounds_edges(self):
        cases = [
            (3, 0, -1, (0, 3)),
            (3, 0, -10, (0, 0)),
            (3, -100, -50, (0, 0)),
            (3, -100, -3, (0, 1)),
            (3, -100, 0, (0, 1)),
            (3, 1, -10, (0, 0)),
            (3, 2, 1, (0, 0)),
            (3, 3, 5, (0, 0)),
            (0, 0, -1, (0, 0)),
            (3, -2, -1, (1, 3)),
        ]
        for length, start, stop, expected in cases:
            with self.subTest(length=length, start=start, stop=stop):
                self.assertEqual(ref_range_bounds(length, start, stop), expected)

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_range_and_mutation_semantics_match_redis(self):
        with redis(REDIS) as rp, Client(rp) as ref:
            self.assertEqual(ref.command("LPUSH", "l", "a", "b", "c"), 3)
            items = [b"c", b"b", b"a"]
            for start, stop in [(0, -1), (0, -10), (-100, -50), (-100, -3), (-100, 0), (1, -10), (2, 1), (-2, -1)]:
                lo, hi = ref_range_bounds(len(items), start, stop)
                self.assertEqual(ref.command("LRANGE", "l", start, stop), items[lo:hi])
            self.assertEqual(ref.command("HSET", "h", "f", "1", "f", "2"), 1)
            self.assertEqual(ref.command("HGET", "h", "f"), b"2")
            self.assertIsInstance(ref.command("HINCRBY", "h", "f", "+1"), Error)
            self.assertIsInstance(ref.command("HINCRBY", "h", "f", "01"), Error)
            self.assertIsInstance(ref.command("HINCRBY", "h", "f", "-0"), Error)
            self.assertEqual(ref.command("ZADD", "z", "2", "a", "1", "a", "1", "b"), 2)
            self.assertEqual(ref.command("ZADD", "z", "5", "a"), 0)
            self.assertEqual(ref.command("ZRANGE", "z", 0, -10), [])
            self.assertEqual(ref.command("ZRANGE", "z", -100, -2), [b"b"])
            self.assertEqual(ref.command("ZRANGE", "z", 0, -1, "WITHSCORES"), [b"b", b"1", b"a", b"5"])
            self.assertEqual(ref.command("ZREM", "z", "a", "b"), 2)
            self.assertEqual(ref.command("EXISTS", "z"), 0)
            self.assertIsInstance(ref.command("HGET", "l", "f"), Error)
