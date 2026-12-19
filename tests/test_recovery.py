"""Regression tests for the recovered bucket preconditions."""
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest

from test_cache import bucket, colliders
from test_journal import FRONTIER, boundary, crc32c
from test_release import cli
from wire import Client, server


def encode(at, i, key, value, deadline=2**64 - 1):
    body = key + value
    head = struct.pack("<IIQHHI", at, bucket(key) * 16 + i, deadline, len(key),
                       len(value), crc32c(body))
    return head + struct.pack("<I", crc32c(head)) + body


def watermark(at, ms):
    head = struct.pack("<IIQHHI", at, 65536, ms, 0, 0, 0)
    return head + struct.pack("<I", crc32c(head))


class RecoveredMap(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = ["--dir", self.path]
        self.log = self.path / "ratdis.wal"
        self.assertEqual(cli(*self.args, "--init-only").returncode, 0)

    def test_two_live_cells_for_same_key_refused_before_tail_repair(self):
        # Two valid CRCs, ordered offsets and positions in the right bucket.
        # Reading only the first would let a DEL uncover the second.
        tag = self.log.read_bytes()
        key = b"duplicate"
        first = encode(len(tag), 0, key, b"before")
        second = encode(len(tag + first), 1, key, b"after")
        for suffix in (b"", b"cut"):
            data = tag + first + second + suffix
            self.log.write_bytes(data)
            os.setxattr(self.log, FRONTIER, boundary(len(tag + first + second)))
            for extra in (["--check"], []):
                result = cli(*self.args, *extra)
                self.assertGreater(result.returncode, 0)
                self.assertIn(b"duplicate live", result.stderr)
                self.assertEqual(self.log.read_bytes(), data)

    def test_checksummed_cell_in_neighboring_bucket_is_never_repaired(self):
        tag = self.log.read_bytes()
        key = b"other"
        record = bytearray(encode(len(tag), 0, key, b"payload"))
        struct.pack_into("<I", record, 4, (bucket(key) ^ 1) * 16)
        struct.pack_into("<I", record, 24, crc32c(record[:24]))
        data = tag + record
        self.log.write_bytes(data)
        os.setxattr(self.log, FRONTIER, boundary(len(data)))
        for mode in (["--check"], ["--recover"], []):
            with self.subTest(mode=mode):
                self.assertGreater(cli(*self.args, *mode).returncode, 0)
                self.assertEqual(self.log.read_bytes(), data)

    def test_restart_at_maximum_floor_rejects_new_leases(self):
        # Simulate a machine whose wall clock has fallen behind a log
        # that reached the maximum representable millisecond.
        limit = 2**63 - 1
        data = self.log.read_bytes()
        data += encode(len(data), 0, b"old", b"gone", limit)
        data += watermark(len(data), limit)
        self.log.write_bytes(data)
        os.setxattr(self.log, FRONTIER, boundary(len(data)))
        for _ in range(2):
            with server(*self.args) as (port, _), Client(port) as c:
                self.assertIsNone(c.command("GET", "old"))
                self.assertIn(b"invalid expire time", c.command("SET", "old", "later", "PX", 1))
                self.assertEqual(c.command("SET", "new", "permanent"), b"OK")
                self.assertEqual(c.pipeline([("PTTL", "new"), ("GET", "old")]), [-1, None])

    def test_pre_clock_writer_reused_an_expired_lease(self):
        # Bytes produced by 4f6441a. Write first with PX 10, wait for
        # expiry and set the colliding second key in the same position.
        # This writer predates the clock record. Its marker is unchanged.
        first, second = b"\x8e\x05\0\0", b"\xe1\x0b\0\0"
        data = bytes.fromhex(
            "52415444495330310100100c780f4645"
            "100000000000000052ac128fa2010000040003009bfb80b7c5aa16b18e0500006f6c64"
            "3300000000000000ffffffffffffffff0400040015dc4ed72bd697e7e10b00006e657874")
        mark = bytes.fromhex("5244454e4430303157000000e687dbb6")
        self.log.write_bytes(data)
        os.setxattr(self.log, FRONTIER, mark)
        self.assertEqual(cli(*self.args, "--check").returncode, 0)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", first), ("GET", second)]), [None, b"next"])
            self.assertEqual(self.log.read_bytes(), data)
            self.assertEqual(os.getxattr(self.log, FRONTIER), mark)
            self.assertEqual(c.command("SET", second, "updated", "XX", "PX", 600000), b"OK")
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", first), ("GET", second)]), [None, b"updated"])

    def test_reuse_requires_expiry_at_the_recorded_floor(self):
        first, second = colliders(2)
        header = self.log.read_bytes()
        for deadline, floor in [(2**64 - 1, 0), (2**64 - 1, 1000), (1001, 1000),
                                (1000, 1000), (999, 1000)]:
            with self.subTest(deadline=deadline, floor=floor):
                data = header + encode(len(header), 0, first, b"value", deadline)
                if floor:
                    data += watermark(len(data), floor)
                data += encode(len(data), 0, second, b"replacement")
                mark = boundary(len(data))
                self.log.write_bytes(data)
                os.setxattr(self.log, FRONTIER, mark)
                if deadline <= floor:
                    self.assertEqual(cli(*self.args, "--check").returncode, 0)
                    with server(*self.args) as (port, _), Client(port) as c:
                        self.assertEqual(c.pipeline([("GET", first), ("GET", second)]), [None, b"replacement"])
                else:
                    for mode in (["--check"], ["--recover"], []):
                        self.assertGreater(cli(*self.args, *mode).returncode, 0)
                self.assertEqual(self.log.read_bytes(), data)
                self.assertEqual(os.getxattr(self.log, FRONTIER), mark)

    def test_even_expired_duplicate_refused_independent_of_clock(self):
        tag = self.log.read_bytes()
        key = b"old"
        old = encode(len(tag), 0, key, b"obsolete", 1)
        self.log.write_bytes(tag + old + encode(len(tag + old), 1, key, b"current"))
        os.setxattr(self.log, FRONTIER, boundary(self.log.stat().st_size))
        self.assertGreater(cli(*self.args, "--check").returncode, 0)
        self.assertGreater(cli(*self.args).returncode, 0)

    def test_restart_behind_last_observed_expiry(self):
        # Synthetic committed prefix from a node 5 minutes ahead.
        floor = int(time.time() * 1000) + 300_000
        data = self.log.read_bytes()
        data += watermark(len(data), floor-5000)
        data += encode(len(data), 0, b"key", b"gone", floor-1)
        data += watermark(len(data), floor)
        self.log.write_bytes(data)
        os.setxattr(self.log, FRONTIER, boundary(len(data)))
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", "key"))
            self.assertEqual(c.command("SET", "key", "new", "PX", 30), b"OK")
            self.assertEqual(c.command("GET", "key"), b"new")
            time.sleep(.06)
            self.assertIsNone(c.command("GET", "key"))
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", "key"))

    def test_nonmonotone_observation_refused(self):
        data = self.log.read_bytes() + watermark(16, 3000)
        for bad in (0, 42, 3000, 2**63, 2**64-1):
            forged = data + watermark(len(data), bad)
            self.log.write_bytes(forged)
            os.setxattr(self.log, FRONTIER, boundary(len(forged)))
            self.assertGreater(cli(*self.args, "--check").returncode, 0)

    def test_overwrite_reuses_expired_identity_despite_later_vacancy(self):
        key, other = colliders(2)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", key, "old"), ("SET", other, "other"),
                                         ("DEL", other), ("SET", key, "short", "PX", 20)]),
                             [b"OK", b"OK", 1, b"OK"])
            time.sleep(.04)
            at = self.log.stat().st_size
            self.assertEqual(c.command("SET", key, "current"), b"OK")
        # Even if a future boot saw an earlier time, the old copy has been
        # overwritten in its original cell. There is no later copy to expose.
        data = self.log.read_bytes()
        floor = struct.unpack_from("<Q", data, at+8)[0]
        self.assertEqual(data[at:], watermark(at, floor) + encode(at+28, 0, key, b"current"))
        self.assertEqual(os.getxattr(self.log, FRONTIER), boundary(len(data)))
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", key), ("DEL", key), ("GET", key)]),
                             [b"current", 1, None])
