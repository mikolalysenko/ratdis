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

    def test_wall_clock_regression_different_cell_reuse_and_uniqueness(self):
        k1, k2, k3, k4 = colliders(4)
        header = self.log.read_bytes()
        # Simulate a node whose wall clock rolled back 10 minutes behind the committed floor.
        future = int(time.time() * 1000) + 600_000
        expired_deadline = future - 1000

        def info_floor(client):
            text = client.command("INFO", "PERSISTENCE")
            for line in text.split(b"\r\n"):
                if line.startswith(b"ratdis_clock_floor_ms:"):
                    return int(line.split(b":", 1)[1])
            self.fail(f"missing ratdis_clock_floor_ms in {text!r}")

        # 1. Expired k1 at cell 0, watermark BEFORE its expiry -> replacing cell 0 with k3 MUST fail.
        pre = header + encode(len(header), 0, k1, b"old", expired_deadline)
        pre += watermark(len(pre), expired_deadline - 500)
        pre += encode(len(pre), 0, k3, b"too-early")
        self.log.write_bytes(pre)
        os.setxattr(self.log, FRONTIER, boundary(len(pre)))
        for mode in (["--check"], ["--recover"], []):
            self.assertGreater(cli(*self.args, *mode).returncode, 0, mode)

        # 2. Expired k1 at cell 0 observed by watermark `future`, k2 live at cell 1,
        #    then k1 written at a DIFFERENT cell (cell 2) without clearing cell 0 ->
        #    Unique must reject it regardless of wall-clock rollback!
        dup = header + encode(len(header), 0, k1, b"expired", expired_deadline)
        dup += encode(len(dup), 1, k2, b"live")
        dup += watermark(len(dup), future)
        dup += encode(len(dup), 2, k1, b"duplicate-elsewhere")
        self.log.write_bytes(dup)
        os.setxattr(self.log, FRONTIER, boundary(len(dup)))
        for mode in (["--check"], ["--recover"], []):
            result = cli(*self.args, *mode)
            self.assertGreater(result.returncode, 0, mode)
            self.assertIn(b"duplicate live", result.stderr)

        # 3. Expired k1 at cell 0 observed by watermark `future`, k2 live at cell 1,
        #    k3 replaces expired k1 at cell 0, and k1 is re-inserted at DIFFERENT cell 2.
        #    Check Unique, replay validity, and clock-floor enforcement across restarts.
        valid = header + encode(len(header), 0, k1, b"expired", expired_deadline)
        valid += encode(len(valid), 1, k2, b"live")
        valid += watermark(len(valid), future)
        valid += encode(len(valid), 0, k3, b"reused-cell-0")
        valid += encode(len(valid), 2, k1, b"reborn-cell-2")
        self.log.write_bytes(valid)
        os.setxattr(self.log, FRONTIER, boundary(len(valid)))
        self.assertEqual(cli(*self.args, "--check").returncode, 0)

        with server(*self.args) as (port, _), Client(port) as c:
            self.assertGreaterEqual(info_floor(c), future)
            self.assertEqual(c.pipeline([("GET", k1), ("GET", k2), ("GET", k3)]),
                             [b"reborn-cell-2", b"live", b"reused-cell-0"])
            # New lease must be anchored to the recovered clock floor (>= future), not rolled-back wall clock.
            self.assertEqual(c.command("SET", k1, b"leased", "PX", 5000), b"OK")
            pexp = c.command("PEXPIRETIME", k1)
            self.assertGreaterEqual(pexp, future + 5000)
            self.assertGreaterEqual(info_floor(c), future)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertGreaterEqual(info_floor(c), future)
            self.assertEqual(c.pipeline([("GET", k1), ("GET", k2), ("GET", k3), ("PEXPIRETIME", k1)]),
                             [b"leased", b"live", b"reused-cell-0", pexp])
            self.assertEqual(c.pipeline([("DEL", k1), ("GET", k1)]), [1, None])

        # 4. Live execution after wall-clock rollback: start from expired k1 at cell 0 + k2 at cell 1
        #    + watermark `future`; observe k1 expired, insert k3 (reuses cell 0), then insert k1 (lands
        #    in different cell 2), delete k2, insert k4, and verify cell placement + uniqueness across restarts.
        base_log = header + encode(len(header), 0, k1, b"stale", expired_deadline)
        base_log += encode(len(base_log), 1, k2, b"stay")
        base_log += watermark(len(base_log), future)
        self.log.write_bytes(base_log)
        os.setxattr(self.log, FRONTIER, boundary(len(base_log)))
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertGreaterEqual(info_floor(c), future)
            self.assertIsNone(c.command("GET", k1))
            at_writes = self.log.stat().st_size
            self.assertEqual(c.pipeline([("SET", k3, b"in-0"), ("SET", k1, b"in-2"),
                                         ("DEL", k2), ("SET", k4, b"in-1")]),
                             [b"OK", b"OK", 1, b"OK"])
            wal_after = self.log.read_bytes()
        # Parse appended records to confirm k3 reused cell 0, k1 moved to cell 2, k4 reused cell 1.
        pos = at_writes
        observed_cells = []
        while pos < len(wal_after):
            off, cell, dl, kl, vl, _bcrc, _hcrc = struct.unpack_from("<IIQHHII", wal_after, pos)
            self.assertEqual(off, pos)
            key_bytes = wal_after[pos + 28:pos + 28 + kl]
            if cell != 65536:
                observed_cells.append((cell % 16, key_bytes, dl))
            pos += 28 + kl + vl
        self.assertEqual(pos, len(wal_after))
        self.assertEqual(
            [(c_idx, kb) for c_idx, kb, _ in observed_cells],
            [(0, k3), (2, k1), (1, k2), (1, k4)],
        )
        self.assertEqual(cli(*self.args, "--check").returncode, 0)
        for _ in range(2):
            with server(*self.args) as (port, _), Client(port) as c:
                self.assertGreaterEqual(info_floor(c), future)
                self.assertEqual(c.pipeline([("GET", k1), ("GET", k2), ("GET", k3), ("GET", k4)]),
                                 [b"in-2", None, b"in-0", b"in-1"])
                self.assertEqual(c.pipeline([("DEL", k1), ("GET", k1)]), [1, None])
                # Restore k1 so second restart also verifies uniqueness of k1 at a fresh cell.
                self.assertEqual(c.command("SET", k1, b"in-2"), b"OK")
