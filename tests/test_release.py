"""Lifecycle, bounded churn and failure at the file replacement boundary."""
from contextlib import ExitStack
import ctypes
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

from test_cache import colliders
from test_journal import fail_syscall
from wire import Client, SERVER, frame, port_number, reply, running, server


def cli(*args):
    return subprocess.run([SERVER, *args], capture_output=True, timeout=5)


def fail_rename():
    fail_syscall(b"renameat2", equals=[(4, 0)])  # Keep exclusive initialization enabled.


BLOCK = b"x" * (4096 - 28 - 1)


def churn(client, count):
    return client.pipeline([("SET", "k", BLOCK)] * count)


class Lifecycle(unittest.TestCase):
    def test_cli(self):
        version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
        self.assertEqual(cli("--version").stdout, f"ratdis {version}\n".encode())
        self.assertIn(b"--compact-at-mib", cli("--help").stdout)
        for flags in [("--version", "x"), ("--dir", "state", "--check", "--init"),
                      ("--idle-seconds", "-1"), ("--idle-seconds", "1", "--idle-seconds", "2"),
                      ("--check",), ("--init-only",), ("--compact-at-mib", "1024"),
                      ("--compact-at-mib", "1")]:
            with self.subTest(flags=flags):
                result = cli(*flags)
                self.assertGreater(result.returncode, 0, result)
                self.assertIn(b"usage:", result.stderr)

    def test_idle_reclaims_slots_while_active_peer_progresses(self):
        with server("--idle-seconds", "1") as (port, _), ExitStack() as stack:
            active = stack.enter_context(Client(port))
            self.assertEqual(active.command("PING"), b"PONG")
            quiet = []
            for _ in range(127):
                c = stack.enter_context(Client(port))
                self.assertEqual(c.command("PING"), b"PONG")
                c.sock.sendall(frame("SET", "x", "partial")[:-1])
                quiet.append(c)
            with Client(port) as overflow, self.assertRaises((OSError, EOFError)):
                overflow.command("PING")
            for _ in range(11):
                time.sleep(.2)
                self.assertEqual(active.command("PING"), b"PONG")
            for c in quiet:
                try:
                    self.assertEqual(c.sock.recv(1), b"")
                except ConnectionResetError:
                    pass
            with Client(port) as other:
                self.assertIsNone(other.command("GET", "x"))

    def test_more_ready_peers_than_one_group(self):
        # Simultaneous requests spill over the 64-event limit. Further
        # readiness probes can return the same peer with an unread suffix.
        with tempfile.TemporaryDirectory() as directory:
            keys = [f"peer:{i}" for i in range(96)]
            with server("--dir", directory, "--init") as (port, proc), ExitStack() as stack:
                clients = [stack.enter_context(Client(port)) for _ in keys]
                for c in clients:
                    self.assertEqual(c.command("PING"), b"PONG")
                proc.send_signal(signal.SIGSTOP)
                try:
                    for c, key in zip(clients, keys):
                        # Each pipeline crosses both the input and output limits.
                        value = key.encode().ljust(4096, b"!")
                        batch = (frame("SET", key, value) + frame("GET", key) * 18
                                 + frame("SET", key, value) + frame("DEL", key)
                                 + frame("DEL", key) + frame("SET", key, key))
                        c.sock.sendall(batch + frame("PING")[:-1])
                finally:
                    proc.send_signal(signal.SIGCONT)
                for c in clients:
                    c.sock.sendall(b"\n")
                for c, key in zip(clients, keys):
                    value = key.encode().ljust(4096, b"!")
                    self.assertEqual([reply(c.file) for _ in range(24)],
                                     [b"OK"] + [value] * 18 + [b"OK", 1, 0, b"OK", b"PONG"])
                    self.assertEqual(c.command("PING"), b"PONG")
            with server("--dir", directory) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", key) for key in keys]),
                                 [key.encode() for key in keys])

    def test_clean_exit_and_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            for sig in (signal.SIGINT, signal.SIGTERM):
                args = ["--dir", directory] + (["--init"] if sig == signal.SIGINT else [])
                with server(*args) as (port, proc), Client(port) as c:
                    self.assertEqual(c.command("SET", "k", sig.name), b"OK")
                    c.sock.sendall(frame("DEL", "k")[:-1])
                    proc.send_signal(sig)
                    self.assertEqual(proc.wait(timeout=3), 0)
                with server("--dir", directory) as (port, _), Client(port) as c:
                    self.assertEqual(c.command("GET", "k"), sig.name.encode())


class Storage(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = ["--dir", self.directory]
        self.fast = [*self.args, "--compact-at-mib", "1"]
        self.log = self.directory / "ratdis.wal"
        self.stage = self.directory / "ratdis.wal.next"

    def test_check_offline_never_repairs(self):
        self.assertEqual(cli(*self.args, "--init-only").returncode, 0)
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        self.assertGreater(cli(*self.args, "--init-only").returncode, 0)
        self.assertEqual(cli(*self.args, "--check").returncode, 0)
        initial = self.log.read_bytes()
        self.log.write_bytes(initial + b"a")
        self.assertGreater(cli(*self.args, "--check").returncode, 0)
        self.assertEqual(self.log.read_bytes(), initial + b"a")
        with server(*self.args):
            self.assertGreater(cli(*self.args, "--check").returncode, 0)
            self.assertEqual(self.log.read_bytes(), initial)
        self.assertEqual(cli(*self.args, "--check").returncode, 0)

    def test_private_directory_inode_and_file_lock(self):
        self.directory.chmod(0o755)
        self.assertGreater(cli(*self.args, "--init-only").returncode, 0)
        self.assertFalse(self.log.exists())
        self.directory.chmod(0o700)
        descriptor = os.open(self.directory, os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            self.assertGreater(cli(*self.args, "--init-only").returncode, 0)
        finally:
            os.close(descriptor)
        self.assertEqual(cli(*self.args, "--init-only").returncode, 0)
        self.log.chmod(0o640)
        self.assertGreater(cli(*self.args, "--check").returncode, 0)
        self.log.chmod(0o600)
        link = self.directory / "alias"
        os.link(self.log, link)
        self.assertGreater(cli(*self.args, "--check").returncode, 0)
        link.unlink()
        with self.log.open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertGreater(cli(*self.args, "--check").returncode, 0)

    def test_snapshot_preserves_live_entries_and_physical_reuse(self):
        keys = colliders(16)
        with server(*self.fast, "--init") as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", key, key) for key in keys]), [b"OK"] * 16)
            self.assertEqual(c.pipeline([("DEL", keys[1]), ("SET", keys[0], "expire", "PX", 20),
                                         ("SET", "", b"\0\r\n"), ("SET", "empty", b""),
                                         ("SET", "ttl", "alive", "EX", 3600)]),
                             [1, b"OK", b"OK", b"OK", b"OK"])
            time.sleep(.04)
            for _ in range(3):
                old = self.log.stat().st_ino
                deadline = self.log.read_bytes().split(b"ttlalive")[0][-20:-12]
                self.assertEqual(churn(c, 256), [b"OK"] * 256)
                self.assertEqual(c.command("PING"), b"PONG")
                self.assertNotEqual(old, self.log.stat().st_ino)
                self.assertLess(self.log.stat().st_size, 16384)
                self.assertEqual(self.log.read_bytes().split(b"ttlalive")[0][-20:-12], deadline)
                self.assertFalse(self.stage.exists())
                self.assertGreater(cli(*self.args, "--check").returncode, 0)
            self.assertEqual(c.pipeline([("SET", keys[15], "changed"), ("DEL", keys[3]),
                                         ("SET", keys[1], "back")]), [b"OK", 1, b"OK"])
        expected = [None, b"back", keys[2], None, *keys[4:15], b"changed"]
        for _ in range(2):
            with server(*self.args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", k) for k in keys]), expected)
                self.assertEqual(c.pipeline([("GET", k) for k in ["", "empty", "ttl", "k"]]),
                                 [b"\0\r\n", b"", b"alive", BLOCK])

    def test_stale_stage_cannot_replace_a_log(self):
        with server(*self.args, "--init") as (port, _), Client(port) as c:
            before = self.log.read_bytes()
            self.assertEqual(c.command("SET", "k", "ok"), b"OK")
        for prefix in (b"", before[:5], before, self.log.read_bytes()):
            self.stage.write_bytes(prefix)
            self.stage.chmod(0o600)
            with server(*self.args) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "k"), b"ok")
                self.assertFalse(self.stage.exists())
        self.stage.write_bytes(b"unrelated file")
        self.stage.chmod(0o600)
        result = cli(*self.args)
        self.assertGreater(result.returncode, 0)
        self.assertEqual(self.stage.read_bytes(), b"unrelated file")

    def test_replacement_failure_replays_old_generation(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        port = port_number()
        args = [SERVER, "--port", str(port), *self.fast, "--init"]
        with running(args, port, preexec_fn=fail_rename) as proc, Client(port) as c:
            self.assertEqual(churn(c, 256), [b"OK"] * 256)
            self.assertGreater(proc.wait(timeout=4), 0)
        self.assertEqual(self.log.stat().st_size, (1 << 20) + 16)
        self.assertEqual(self.stage.stat().st_size, 4096 + 16)
        with server(*self.fast) as (port, _), Client(port) as c:
            self.assertFalse(self.stage.exists())
            self.assertEqual(self.log.stat().st_size, 4096 + 16)
            self.assertEqual(c.command("GET", "k"), BLOCK)
            self.assertEqual(c.command("SET", "k", "resumed"), b"OK")
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), b"resumed")
