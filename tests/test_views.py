"""One-key read and read/delete semantics across RESP modes, WAL and MOVED."""
import ctypes
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from test_cluster import free_range, moved, slot
from test_journal import FRONTIER, boundary, fail_sync
from test_recovery import encode, watermark
from test_release import cli
from wire import Client, Error, SERVER, frame, port_number, redis, running, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")
TIMES = ("tTl", "ptTl", "eXpireTime", "peXpireTime")
READS = ("eXists", "sTrlen", "TyPe", *TIMES)
COMMANDS = (*READS, "gEtDel", "unLink")


class Views(unittest.TestCase):
    def test_pipelines_and_binary_replies(self):
        with server() as (port, _), Client(port) as c:
            for mode in (2, 3):
                c.command("HELLO", mode)
                for k, v in [(b"", b""), (b"$\r\n\x00", b"\x00\xff\r\n"),
                             (bytes(range(256)) * 2, bytes(range(256)) * 16)]:
                    reads = [(name, k) for name in READS]
                    missing = [0, 0, b"none", -2, -2, -2, -2]
                    present = [1, len(v), b"string", -1, -1, -1, -1]
                    take = [("gEtDel", k), ("getdel", k)]
                    cmds = [*reads, ("SET", k, v), *reads, *take, *reads, ("SET", k, v),
                            ("Unlink", k), ("Unlink", k), ("GET", k)]
                    self.assertEqual(c.pipeline(cmds), [*missing, b"OK", *present, v, None,
                                                        *missing, b"OK", 1, 0, None])
                c.sock.sendall(frame("GETDEL", "missing") + frame("TYPE", "missing"))
                self.assertEqual(c.file.readline(), b"_\r\n" if mode == 3 else b"$-1\r\n")
                self.assertEqual(c.file.readline(), b"+none\r\n")

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_differential(self):
        k = b"\xff\x00binary\r\n"
        with redis(REDIS) as reference, server() as (port, _), Client(reference) as r, Client(port) as c:
            for mode in (2, 3):
                r.command("HELLO", mode)
                c.command("HELLO", mode)
                reads = [(name, k) for name in READS]
                cmds = [(name,) for name in COMMANDS]
                for v in (b"", b"123", bytes(range(256)) * 16):
                    for deletion in ("GeTdeL", "UNLINK"):
                        cmds += [*reads, ("sEt", k, v), *reads, (deletion, k), (deletion, k)]
                actual = c.pipeline(cmds)
                expected = r.pipeline(cmds)
                self.assertEqual(actual, expected)
                self.assertEqual(list(map(type, actual)), list(map(type, expected)))

    def test_limits_and_routing(self):
        base = free_range(3)
        with server("--cluster", str(base), "3", port=base), Client(base) as c:
            k = b"{foo}key"
            destination = base + slot(k) * 3 // 16384
            self.assertNotEqual(base, destination)
            for name in COMMANDS:
                bad = () if name.lower() in ("exists", "unlink") else (k, k)
                for args, message in [
                        ((k,), moved(slot(k), destination)),
                        ((b"k" * 513,), b"ERR item too large"),
                        (bad, b"ERR wrong number of arguments for '%s' command" % name.lower().encode())]:
                    answer = c.command(name, *args)
                    self.assertIsInstance(answer, Error)
                    self.assertEqual(answer, message)
            self.assertEqual(c.command("PING"), b"PONG")

    def test_ttl_rounding_and_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            args = ["--dir", d]
            self.assertEqual(cli(*args, "--init-only").returncode, 0)
            path = Path(d) / "ratdis.wal"
            # Construct exact tie cases without relying on wall time or sleeps.
            floor = 10_000_000_000_000
            data = path.read_bytes()
            data += watermark(len(data), floor)
            deadlines = [floor + 60499, floor + 60500, 2**63 - 1]
            for i, deadline in enumerate(deadlines):
                data += encode(len(data), 0, bytes([i]), b"v", deadline)
            path.write_bytes(data)
            os.setxattr(path, FRONTIER, boundary(len(data)))
            for _ in range(2):
                with server(*args) as (port, _), Client(port) as c:
                    for i, deadline in enumerate(deadlines):
                        k = bytes([i])
                        sec, ms, end, exact = c.pipeline([(cmd, k) for cmd in TIMES])
                        self.assertEqual(exact, deadline)
                        self.assertEqual(end, (deadline + 500) // 1000)
                        self.assertGreater(ms, 0)
                        self.assertLessEqual(ms, deadline - floor)
                        # A stream can split into two service turns.
                        self.assertGreaterEqual(sec, (ms + 500) // 1000)
                        self.assertLessEqual(sec, (deadline - floor + 500) // 1000)
                self.assertEqual(path.read_bytes(), data)
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("getdel", b"\0"), ("unlink", b"\1"),
                                             ("SET", b"\2", b"new")]), [b"v", 1, b"OK"])
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("exists", b"\0"), ("type", b"\1"), ("ttl", b"\2"),
                                             ("get", b"\2")]), [0, b"none", -1, b"new"])

    def test_ttl_observation_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ratdis.wal"
            with server("--dir", d, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "k", "v", "PX", 5), b"OK")
                before = path.stat().st_size
                time.sleep(.025)
                self.assertEqual(c.pipeline([(cmd, "k") for cmd in COMMANDS]),
                                 [0, 0, b"none", -2, -2, -2, -2, None, 0])
                self.assertEqual(path.stat().st_size, before + 28)
                self.assertEqual(os.getxattr(path, FRONTIER), boundary(before + 28))
            with server("--dir", d) as (port, _), Client(port) as c:
                self.assertEqual(c.command("PTTL", "k"), -2)
                self.assertIsNone(c.command("GETDEL", "k"))

    def test_getdel_withheld_on_sync_failure(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        with tempfile.TemporaryDirectory() as d:
            args = ["--dir", d]
            with server(*args, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "k", "before"), b"OK")
            path = Path(d) / "ratdis.wal"
            old = path.read_bytes()
            port = port_number()
            with running([SERVER, "--port", str(port), *args], port, preexec_fn=fail_sync) as proc, \
                    Client(port) as c:
                c.sock.sendall(frame("GETDEL", "k") + frame("EXISTS", "k"))
                self.assertEqual(c.file.read(1), b"")
                self.assertGreater(proc.wait(timeout=4), 0)
            self.assertEqual(os.getxattr(path, FRONTIER), boundary(len(old)))
            self.assertEqual(cli(*args, "--recover").returncode, 0)
            self.assertEqual(path.read_bytes(), old)
            with server(*args) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GETDEL", "k"), b"before")
                self.assertIsNone(c.command("GET", "k"))
