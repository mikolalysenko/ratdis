"""Independent polynomial checks for every short tail and SIMD boundary."""
import binascii
import os
from pathlib import Path
import random
import struct
import tempfile
import unittest

from test_cluster import free_range
from test_journal import FRONTIER, boundary, crc32c
from wire import Client, server


class Checksums(unittest.TestCase):
    def test_first_nonempty_tag_rule_at_vector_edges(self):
        # The FIRST opening brace decides. If its pair is empty, the entire
        # key is hashed even if a later pair is nonempty.
        cases = []
        rng = random.Random(0x1021)
        for n in range(513):
            raw = rng.randbytes(n).replace(b"{", b"\0")
            cases.extend([(raw, raw), (raw + b"{", raw + b"{")])
            cases.append((raw + b"{}{later}", raw + b"{}{later}"))
            cases.append((raw + b"{\x00\xff}{later}", b"\x00\xff"))
            if n:
                tag = raw.replace(b"}", b"{")
                cases.append((b"\xff{" + tag + b"}ignored", tag))
        cases.extend((bytes([i]), bytes([i])) for i in range(256))
        for n in (7, 8, 15, 16, 31, 32, 33, 63, 64, 65, 4095, 4096, 8100):
            tag = b"{" * n
            cases.append((b"}{" + tag + b"}{}", tag))
        base = free_range(2)
        with server("--cluster", str(base), "2", port=base), Client(base) as c:
            for i in range(0, len(cases), 64):
                batch = cases[i:i + 64]
                expected = [binascii.crc_hqx(tag, 0) % 16384 for _, tag in batch]
                self.assertEqual(c.pipeline([("CLUSTER", "KEYSLOT", k) for k, _ in batch]), expected)

    def test_exact_crc32c_on_disk_and_after_restart(self):
        rng = random.Random(0x82F63B78)
        full = rng.randbytes(512)
        records = [(b"", rng.randbytes(n)) for n in range(257)]
        records += [(b"", bytes([i]) * 8) for i in range(256)]
        records += [(full, rng.randbytes(n)) for n in range(4063, 4097)]
        with tempfile.TemporaryDirectory() as directory:
            args = ("--dir", directory)
            path = Path(directory) / "ratdis.wal"
            with server(*args, "--init") as (port, _), Client(port) as c:
                for i in range(0, len(records), 32):
                    batch = records[i:i + 32]
                    self.assertEqual(c.pipeline([("SET", k, v) for k, v in batch]), [b"OK"] * len(batch))
            log = path.read_bytes()
            self.assertEqual(os.getxattr(path, FRONTIER), boundary(len(log)))
            pos = 16
            for key, value in records:
                offset, _, expiry, k, v, body_crc, header_crc = struct.unpack_from("<IIQHHII", log, pos)
                self.assertEqual((offset, expiry, k, v), (pos, 2**64 - 1, len(key), len(value)))
                self.assertEqual(header_crc, crc32c(log[pos:pos + 24]))
                self.assertEqual(body_crc, crc32c(key + value))
                pos += 28 + k + v
            self.assertEqual(pos, len(log))
            final = dict(records)
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", key) for key in final]), list(final.values()))
