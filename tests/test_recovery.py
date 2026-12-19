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

    def test_old_dead_duplicate_remains_compatible(self):
        tag = self.log.read_bytes()
        key = b"old"
        old = encode(len(tag), 0, key, b"obsolete", 1)
        self.log.write_bytes(tag + old + encode(len(tag + old), 1, key, b"current"))
        os.setxattr(self.log, FRONTIER, boundary(self.log.stat().st_size))
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", key), ("DEL", key), ("GET", key)]),
                             [b"current", 1, None])
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", key))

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
        self.assertEqual(self.log.read_bytes()[at:], encode(at, 0, key, b"current"))
        os.setxattr(self.log, FRONTIER, boundary(self.log.stat().st_size))
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", key), ("DEL", key), ("GET", key)]),
                             [b"current", 1, None])
