"""Verification tests for the pure SipHash-2-4 module (`src/siphash.rt`)."""
import random
import struct
import subprocess
import unittest

from wire import SERVER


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
        # Note: live volatile-mode Cache/Store.antt wiring is intentionally deferred
        # until seed is threaded through the Store/Filter/Bridge spec chain.
        keys = fnv_colliders(17)
        self.assertTrue(all(fnv_bucket(k) == 0 for k in keys))
        rng = random.Random(1337)
        for trial in range(100):
            seed = rng.randbytes(16)
            buckets = [sip_bucket(seed, k) for k in keys]
            self.assertLess(max(buckets.count(b) for b in set(buckets)), 16, trial)
