"""Startup rewrite boundaries for a standalone WAL already due to compact."""
import os
from pathlib import Path
import resource
import signal
import subprocess
import tempfile
import time
import unittest

from test_cache import colliders
from test_journal import FRONTIER, boundary, fail_syscall
from test_release import BLOCK, churn
from test_split import freeze, records
from wire import Client, SERVER, port_number, running, server


def small_stage():
    # The projected image fits easily. Even one 64 KiB page of the old
    # generation followed by one more byte cannot be written.
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (65536, 65536))


class Checkpoint(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "ratdis.wal"
        self.stage = directory / "ratdis.wal.next"
        self.args = ["--dir", directory, "--compact-at-mib"]
        self.port = port_number()
        self.argv = [SERVER, *self.args, "1", "--port", str(self.port)]

    def command(self, *args, inject=None):
        return subprocess.run([*self.argv, *args], preexec_fn=inject,
                              timeout=8, capture_output=True)

    def fill(self):
        with server(*self.args, "0", "--init") as (port, _), Client(port) as c:
            self.assertEqual(churn(c, 256), [b"OK"] * 256)
        self.assertEqual(self.path.stat().st_size, (1 << 20) + 16)

    def test_only_normal_startup_can_shorten_the_wal(self):
        self.fill()
        old = freeze(self.path)
        result = self.command("--check", inject=small_stage)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(freeze(self.path), old)
        self.assertFalse(self.stage.exists())
        result = self.command("--recover", inject=small_stage)
        self.assertGreater(result.returncode, 0, result)
        self.assertEqual(freeze(self.path), old)
        self.assertEqual(self.stage.read_bytes(), old[3][:65536])
        with running(self.argv, self.port, preexec_fn=small_stage), Client(self.port) as c:
            self.assertFalse(self.stage.exists())
            self.assertNotEqual(self.path.stat().st_ino, old[0])
            self.assertEqual(self.path.read_bytes(), old[3][:16 + 4096])
            self.assertEqual(os.getxattr(self.path, FRONTIER), boundary(16 + 4096))
            self.assertEqual(c.command("GET", "k"), BLOCK)
            self.assertEqual(c.command("SET", "k", b"after\0"), b"OK")
        with server(*self.args, "0") as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), b"after\0")

    def test_stage_errors_keep_last_generation_authoritative(self):
        self.fill()
        old = freeze(self.path)
        # The original 1 MiB body has only full 64 KiB read requests.
        # Only the compacted readback asks for 4096 bytes at offset 16.
        for op, filters, size in [(b"write", [(2, 4096)], 16),
                                  (b"fsetxattr", [], 4112),
                                  (b"pread64", [(2, 4096), (3, 16)], 4112),
                                  (b"fsync", [], 4112),
                                  (b"renameat2", [(4, 0)], 4112)]:
            with self.subTest(op=op):
                result = self.command(inject=lambda: fail_syscall(op, equals=filters))
                self.assertGreater(result.returncode, 0, result)
                self.assertEqual(freeze(self.path), old)
                self.assertEqual(self.stage.read_bytes(), old[3][:size])
                self.stage.unlink()  # Keep cleanup IO out of the next injection.
        with server(*self.args, "1") as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), BLOCK)
        self.assertEqual(self.path.read_bytes(), old[3][:4112])

    def test_tail_clock_and_exact_live_table(self):
        key = b"long\0" + bytes(range(256))
        with server(*self.args, "0", "--init") as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", b"", b""), ("SET", key, b"leased", "EX", 600),
                                         ("SET", b"expired", b"x", "PX", 10),
                                         ("SET", "deleted", "y"), ("DEL", "deleted")]),
                             [b"OK"] * 4 + [1])
            deadline = c.command("PEXPIRETIME", key)
            self.assertEqual(churn(c, 256), [b"OK"] * 256)
            self.assertEqual(c.command("DEL", "k"), 1)
        time.sleep(.025)
        with self.path.open("ab") as f:
            f.write(b"uncommitted tail")
        saved = freeze(self.path)
        self.assertGreater(self.command("--check").returncode, 0)
        self.assertEqual(freeze(self.path), saved)
        with running(self.argv, self.port, preexec_fn=small_stage), Client(self.port) as c:
            clock, *cells = records(self.path.read_bytes())
            self.assertEqual(clock[:3], (65536, b"", b""))
            self.assertGreater(clock[3], 0)
            self.assertLess(clock[3], deadline)
            self.assertCountEqual([r[1:] for r in cells],
                                  [(key, b"leased", deadline), (b"", b"", (1 << 64) - 1)])
            self.assertEqual(c.pipeline([("GET", k) for k in [key, b"", "deleted", "expired", "k"]]),
                             [b"leased", b"", None, None, None])
            self.assertEqual(c.command("PEXPIRETIME", key), deadline)
        self.assertEqual(self.command("--check").returncode, 0)

    def test_cross_page_dense_row_sparse_rows_and_tail(self):
        # One full 16-way row is larger than a page. The second request
        # begins at the first unconsumed record inside the previous range.
        keys = colliders(16) + [b"tz\0" + bytes([i]) * 28 for i in range(32)]
        values = [bytes([i]) * (4096 - i) for i in range(len(keys))]
        with server(*self.args, "0", "--init") as (port, _), Client(port) as c:
            self.assertEqual(churn(c, 256), [b"OK"] * 256)
            self.assertEqual(c.command("DEL", "k"), 1)
            self.assertEqual(c.pipeline([("SET", k, v, "EX", 1200) for k, v in zip(keys, values)]),
                             [b"OK"] * len(keys))
            deadlines = c.pipeline([("PEXPIRETIME", k) for k in keys])
        old = freeze(self.path)
        # Fail only the second page of the stage, not the initial scan.
        # The source starts with 4096-byte records. The stage starts with
        # a clock and 15 complete records in row zero.
        second = 16 + 28 + sum(28 + len(k) + len(v) for k, v in zip(keys[:15], values[:15]))
        result = self.command(inject=lambda: fail_syscall(b"pread64", equals=[(3, second)]))
        self.assertGreater(result.returncode, 0, result)
        self.assertIn(b"restart verification", result.stderr)
        self.assertEqual(freeze(self.path), old)
        self.assertTrue(self.stage.is_file())
        with server(*self.args, "1") as (port, _), Client(port) as c:
            self.assertFalse(self.stage.exists())
            entries = list(records(self.path.read_bytes()))
            self.assertEqual(entries[0][0], 65536)
            self.assertEqual([r[0] for r in entries[1:17]], list(range(16)))
            self.assertCountEqual([r[1:] for r in entries[1:]], list(zip(keys, values, deadlines)))
            self.assertEqual(c.pipeline([("GET", k) for k in keys]), values)
        self.assertEqual(self.command("--check").returncode, 0)
        with server(*self.args, "0") as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("PEXPIRETIME", k) for k in keys]), deadlines)

    def test_empty_and_clock_only_snapshots(self):
        for lease in (False, True):
            with self.subTest(lease=lease):
                with server(*self.args, "0", "--init") as (port, _), Client(port) as c:
                    self.assertEqual(churn(c, 256), [b"OK"] * 256)
                    if lease:
                        self.assertEqual(c.command("SET", "k", "expired", "PX", 10), b"OK")
                    else:
                        self.assertEqual(c.command("DEL", "k"), 1)
                if lease:
                    time.sleep(.025)
                with server(*self.args, "1") as (port, _), Client(port) as c:
                    self.assertIsNone(c.command("GET", "k"))
                    size = 44 if lease else 16
                    self.assertEqual(self.path.stat().st_size, size)
                    self.assertEqual(os.getxattr(self.path, FRONTIER), boundary(size))
                self.assertEqual(self.command("--check").returncode, 0)
                self.path.unlink()

    def test_damaged_superseded_record_refuses_publication(self):
        self.fill()
        with self.path.open("r+b") as f:
            f.seek(16 + 28 + 1)
            f.write(b"!")
        old = freeze(self.path)
        self.assertGreater(self.command().returncode, 0)
        self.assertEqual(freeze(self.path), old)
        self.assertFalse(self.stage.exists())
