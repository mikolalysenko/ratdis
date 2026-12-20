"""Verification tests for the pure SipHash-2-4 module (`src/siphash.rt`)."""
import random
import struct
import subprocess
import tempfile
import unittest

from wire import Client, Error, SERVER, server


def _rotl64(x, n):
    return ((x << n) | (x >> (64 - n))) & 0xFFFFFFFFFFFFFFFF


def siphash24_ref(key: bytes, msg: bytes) -> int:
    """Independent reference implementation of SipHash-2-4 (Aumasson & Bernstein)."""
    assert len(key) == 16
    k0, k1 = struct.unpack("<QQ", key)
    v0 = k0 ^ 0x736F6D6570736575
    v1 = k1 ^ 0x646F72616E646F6D
    v2 = k0 ^ 0x6C7967656E657261
    v3 = k1 ^ 0x7465646279746573
    mask = 0xFFFFFFFFFFFFFFFF

    def sipround():
        nonlocal v0, v1, v2, v3
        v0 = (v0 + v1) & mask
        v1 = _rotl64(v1, 13) ^ v0
        v0 = _rotl64(v0, 32)
        v2 = (v2 + v3) & mask
        v3 = _rotl64(v3, 16) ^ v2
        v0 = (v0 + v3) & mask
        v3 = _rotl64(v3, 21) ^ v0
        v2 = (v2 + v1) & mask
        v1 = _rotl64(v1, 17) ^ v2
        v2 = _rotl64(v2, 32)

    n = len(msg)
    full = n - (n % 8)
    for offset in range(0, full, 8):
        (m,) = struct.unpack("<Q", msg[offset:offset + 8])
        v3 ^= m
        sipround()
        sipround()
        v0 ^= m

    tail = msg[full:].ljust(7, b"\x00") + bytes([n & 0xFF])
    (b,) = struct.unpack("<Q", tail)
    v3 ^= b
    sipround()
    sipround()
    v0 ^= b

    v2 ^= 0xFF
    for _ in range(4):
        sipround()
    return v0 ^ v1 ^ v2 ^ v3


def fnv_bucket(key: bytes) -> int:
    h = 14695981039346656037
    for c in key:
        h = ((h ^ c) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return (h ^ (h >> 32)) & 4095


def sip_bucket(key: bytes, msg: bytes) -> int:
    h = siphash24_ref(key, msg)
    return (h ^ (h >> 32)) & 4095


def fnv_colliders(n: int):
    keys = []
    i = 0
    while len(keys) < n:
        candidate = i.to_bytes(4, "little")
        if fnv_bucket(candidate) == 0:
            keys.append(candidate)
        i += 1
    return keys


class SipHashTest(unittest.TestCase):
    def _eval(self, key: bytes, msg: bytes) -> int:
        k0, k1 = struct.unpack("<QQ", key)
        proc = subprocess.run(
            [SERVER, "--hash-check", f"{k0:016x}", f"{k1:016x}", msg.hex()],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return int(proc.stdout.strip(), 10)

    def test_builtin_self_check(self):
        proc = subprocess.run(
            [SERVER, "--hash-check"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(proc.stdout.strip(), "ratdis: siphash OK (64 vectors)")

    def test_official_reference_vectors_all_lengths(self):
        key = bytes(range(16))
        # Spot-check Appendix A anchors explicitly first.
        self.assertEqual(siphash24_ref(key, b""), 0x726FDB47DD0E0E31)
        self.assertEqual(siphash24_ref(key, b"\x00"), 0x74F839C593DC67FD)
        self.assertEqual(siphash24_ref(key, bytes(range(15))), 0xA129CA6149BE45E5)
        self.assertEqual(siphash24_ref(key, bytes(range(63))), 0x958A324CEB064572)

        for length in range(64):
            msg = bytes(range(length))
            with self.subTest(length=length):
                self.assertEqual(self._eval(key, msg), siphash24_ref(key, msg))

    def test_boundary_lengths_and_keys(self):
        rng = random.Random(20261219)
        keys = [
            bytes(range(16)),
            b"\x00" * 16,
            b"\xff" * 16,
            bytes(reversed(range(16))),
            rng.randbytes(16),
        ]
        lengths = [0, 1, 7, 8, 15, 16, 31, 32, 63, 64, 512]
        for key in keys:
            for length in lengths:
                msg = bytes(i & 0xFF for i in range(length))
                with self.subTest(key=key.hex(), length=length):
                    self.assertEqual(self._eval(key, msg), siphash24_ref(key, msg))
                if length:
                    rand_msg = rng.randbytes(length)
                    with self.subTest(key=key.hex(), length=length, random=True):
                        self.assertEqual(self._eval(key, rand_msg), siphash24_ref(key, rand_msg))

    def test_invalid_hash_check_args(self):
        bad_invocations = [
            ["--hash-check", "00"],
            ["--hash-check", "0" * 16, "0" * 16],
            ["--hash-check", "0" * 15, "0" * 16, ""],
            ["--hash-check", "0" * 16, "g" * 16, ""],
            ["--hash-check", "0" * 16, "0" * 16, "abc"],
            ["--hash-check", "0" * 16, "0" * 16, "zz"],
            ["--hash-check", "0" * 16, "0" * 16, "00" * 1025],
            ["--hash-check", "0" * 16, "0" * 16, "", "extra"],
        ]
        for args in bad_invocations:
            with self.subTest(args=args[:3]):
                proc = subprocess.run(
                    [SERVER, *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertNotEqual(proc.returncode, 0)

    def test_fnv_colliders_spread_under_keyed_siphash(self):
        # All 17 keys land in FNV-1a bucket 0; under random SipHash-2-4 seeds
        # they disperse across the 4096 buckets without filling a 16-way bucket.
        keys = fnv_colliders(17)
        self.assertTrue(all(fnv_bucket(k) == 0 for k in keys))
        rng = random.Random(1337)
        for trial in range(100):
            seed = rng.randbytes(16)
            buckets = [sip_bucket(seed, k) for k in keys]
            self.assertLess(max(buckets.count(b) for b in set(buckets)), 16, trial)

    def test_volatile_hash_flood_defended_across_restarts(self):
        keys = fnv_colliders(17)
        # Durable mode preserves exact FNV-1a v1 layout, so key 17 hits bucket full.
        with tempfile.TemporaryDirectory() as d, server("--dir", d, "--init") as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", k, k) for k in keys[:16]]), [b"OK"] * 16)
            self.assertEqual(c.command("SET", keys[16], keys[16]), Error(b"OOM bucket full"))
        # Volatile mode seeds SipHash-2-4 from getrandom on every start.
        for restart in range(3):
            with self.subTest(restart=restart), server() as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("SET", k, k) for k in keys]), [b"OK"] * len(keys))
                self.assertEqual(c.pipeline([("GET", k) for k in keys]), keys)

    def test_volatile_evict_opt_in_and_cli_gates(self):
        bad_flags = [
            ["--evict", "--evict"],
            ["--evict", "--dir", "/tmp/ratdis-unused"],
            ["--evict", "--dir", "/tmp/ratdis-unused", "--init"],
            ["--evict", "--dir", "/tmp/ratdis-unused", "--check"],
            ["--evict", "--dir", "/tmp/ratdis-unused", "--recover"],
            ["--evict", "--dir", "/tmp/ratdis-unused", "--quorum", "1", "127.0.0.1:1", "127.0.0.1:2", "127.0.0.1:3"],
            ["--evict", "--voter", "1", "0", "0", "1", "--dir", "/tmp/ratdis-unused", "--port", "6380"],
        ]
        for args in bad_flags:
            with self.subTest(args=args):
                proc = subprocess.run([SERVER, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertNotEqual(proc.returncode, 0)

        # By the pigeonhole principle, 65537 distinct keys must overflow at least
        # one of the 4096 16-way buckets regardless of the random SipHash seed.
        total = 4096 * 16 + 1
        batch = 512

        def fill(c):
            oom = 0
            for start in range(0, total, batch):
                end = min(total, start + batch)
                cmds = [("SET", f"k{i}".encode(), b"v") for i in range(start, end)]
                for rep in c.pipeline(cmds):
                    if isinstance(rep, Error):
                        self.assertEqual(rep, Error(b"OOM bucket full"))
                        oom += 1
                    else:
                        self.assertEqual(rep, b"OK")
            return oom

        with server() as (port, _), Client(port) as c:
            oom = fill(c)
            self.assertGreater(oom, 0)
            self.assertEqual(c.command("DBSIZE"), total - oom)
            stats = c.command("INFO", "STATS")
            self.assertIn(f"rejected_writes:{oom}".encode(), stats)

        with server("--evict") as (port, _), Client(port) as c:
            oom = fill(c)
            self.assertEqual(oom, 0)
            live = c.command("DBSIZE")
            self.assertLessEqual(live, 4096 * 16)
            self.assertGreater(live, 0)
            self.assertIn(b"rejected_writes:0", c.command("INFO", "STATS"))
            # Exercise other write commands on an already-saturated cache.
            self.assertEqual(c.command("SET", b"extra-nx", b"x", "NX"), b"OK")
            self.assertIsNone(c.command("SET", b"extra-xx-miss", b"x", "XX"))
            self.assertEqual(c.command("INCR", b"extra-incr"), 1)
            self.assertEqual(c.command("APPEND", b"extra-app", b"hi"), 2)
            self.assertEqual(c.command("SETRANGE", b"extra-sr", "2", b"z"), 3)
            self.assertEqual(c.command("MSET", b"m1", b"a", b"m2", b"b", b"m3", b"c"), b"OK")
            self.assertEqual(c.command("MGET", b"m1", b"m2", b"m3"), [b"a", b"b", b"c"])
