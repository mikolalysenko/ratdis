"""First publication, stale stages and ENOSPC on a private journal."""
import ctypes
import errno
import fcntl
import os
from pathlib import Path
import resource
import signal
import subprocess
import tempfile
import unittest

from test_journal import FRONTIER, boundary, fail_syscall
from votes import wal
from wire import Client, SERVER, frame, port_number, running, server


def no_space(name, *checks):
    return lambda: fail_syscall(name, equals=checks, error_code=errno.ENOSPC)


def short_signature():
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (5, 5))


class Initialization(unittest.TestCase):
    def fresh(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = ["--dir", root]
        self.stage = root / "ratdis.wal.init"
        self.active = root / "ratdis.wal"
        self.failed = root / "ratdis.failed"

    def call(self, mode, expect, inject=None):
        result = subprocess.run([SERVER, *self.args, mode], preexec_fn=inject,
                                capture_output=True, timeout=5)
        self.assertGreaterEqual(result.returncode, 0, result)
        self.assertEqual(result.returncode == 0, expect, result)

    def require_filter(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")

    def retry(self, prefix):
        self.assertFalse(self.active.exists())
        self.call("--check", False)
        self.call("--recover", False)
        self.assertEqual(self.stage.read_bytes(), prefix)
        self.call("--init-only", True)
        self.assertFalse(self.stage.exists())
        self.assertEqual(self.active.read_bytes(), wal())
        self.assertEqual(os.getxattr(self.active, FRONTIER), boundary(16))
        self.call("--check", True)

    def test_short_signature_is_retryable_only_by_explicit_creation(self):
        self.fresh()
        self.call("--init-only", False, short_signature)
        self.retry(wal()[:5])

    def test_full_disk_during_creation_does_not_publish(self):
        self.require_filter()
        for name, checks in [(b"write", [(2, 16)]), (b"fsetxattr", []),
                             (b"renameat2", [(4, 1)])]:
            with self.subTest(failed=name):
                self.fresh()
                self.call("--init-only", False, no_space(name, *checks))
                self.retry(b"" if name == b"write" else wal())

    def test_full_disk_at_file_and_directory_sync(self):
        self.require_filter()
        # The child inherits only stdin, stdout and stderr. Probe fresh
        # directories until we hit each barrier, independent of which
        # low-numbered descriptor the runtime used for each open.
        observed = set()
        for fd in range(3, 32):
            self.fresh()
            result = subprocess.run([SERVER, *self.args, "--init-only"],
                                    preexec_fn=no_space(b"fsync", (0, fd)),
                                    capture_output=True, timeout=5)
            self.assertGreaterEqual(result.returncode, 0, result)
            if result.returncode == 0:
                continue
            self.assertFalse(self.failed.exists())
            if self.active.exists():
                # The file is complete and visible after rename, even
                # though the failed directory barrier prevented success.
                observed.add("directory")
                self.assertFalse(self.stage.exists())
                self.assertEqual(self.active.read_bytes(), wal())
                self.assertEqual(os.getxattr(self.active, FRONTIER), boundary(16))
                ino = self.active.stat().st_ino
                self.call("--init-only", False)
                self.call("--check", True)
                self.assertEqual(self.active.stat().st_ino, ino)
                self.call("--recover", True)
                self.assertNotEqual(self.active.stat().st_ino, ino)
                self.call("--check", True)
            else:
                observed.add("file")
                self.retry(wal())
            if len(observed) == 2:
                break
        self.assertEqual(observed, {"file", "directory"})

    def test_retains_foreign_stages_and_never_reinitializes_an_active_log(self):
        self.fresh()
        for payload in (b"other", wal(count=2), wal() + b"longer"):
            self.stage.write_bytes(payload)
            self.stage.chmod(0o600)
            self.call("--init-only", False)
            self.assertEqual(self.stage.read_bytes(), payload)
            self.assertFalse(self.active.exists())
        self.stage.write_bytes(wal())
        with self.stage.open("rb") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX)
            self.call("--init-only", False)
            self.assertEqual(self.stage.stat().st_ino, os.fstat(locked.fileno()).st_ino)
        self.retry(wal())
        self.stage.write_bytes(wal()[:5])
        self.stage.chmod(0o600)
        old = self.active.stat().st_ino
        self.call("--init-only", False)
        self.assertEqual(self.active.stat().st_ino, old)
        self.assertEqual(self.stage.read_bytes(), wal()[:5])

    def test_preserves_old_generation_stage_and_linked_files(self):
        self.fresh()
        other = self.stage.with_name("ratdis.wal.next")
        other.write_bytes(wal())
        other.chmod(0o600)
        self.stage.write_bytes(wal()[:3])
        self.stage.chmod(0o600)
        self.call("--init-only", False)
        self.assertFalse(self.active.exists())
        self.assertEqual(self.stage.read_bytes(), wal()[:3])
        self.assertEqual(other.read_bytes(), wal())
        other.unlink()
        saved = self.stage.with_name("untouched")
        os.link(self.stage, saved)
        self.call("--init-only", False)
        self.assertTrue(self.stage.samefile(saved))
        self.stage.unlink()
        self.stage.symlink_to(saved)
        self.call("--init-only", False)
        self.assertTrue(self.stage.is_symlink())
        self.assertEqual(saved.read_bytes(), wal()[:3])
        self.assertFalse(self.active.exists())

    def test_other_roles_cannot_claim_an_interrupted_directory(self):
        self.fresh()
        for name in ("ratdis.replica.next", "ratdis.promise.next", "ratdis.retired",
                     "ratdis.retired.next", "ratdis.seed", "ratdis.mirror.next"):
            with self.subTest(name=name):
                stale = self.active.with_name(name)
                stale.touch(mode=0o600)
                self.call("--init-only", False)
                self.assertFalse(self.active.exists())
                stale.unlink()
        peers = [self.enterContext(tempfile.TemporaryDirectory()) for _ in range(2)]
        for name in ("ratdis.wal.init", "ratdis.wal.next", "ratdis.mirror.next"):
            with self.subTest(name=name):
                stale = self.active.with_name(name)
                stale.touch(mode=0o600)
                proc = subprocess.run([SERVER, "--new-group", "0", "1", self.active.parent, *peers],
                                      capture_output=True, timeout=5)
                self.assertGreater(proc.returncode, 0, proc)
                self.assertEqual(list(self.active.parent.iterdir()), [stale])
                self.assertTrue(all(not os.listdir(path) for path in peers))
                stale.unlink()

    def test_concurrent_initialization_has_one_winner(self):
        self.fresh()
        args = [SERVER, *self.args, "--init-only"]
        contenders = [subprocess.Popen(args, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
                      for _ in range(6)]
        statuses = [proc.wait(timeout=5) for proc in contenders]
        self.assertEqual(statuses.count(0), 1, statuses)
        self.assertTrue(all(status >= 0 for status in statuses), statuses)
        self.assertFalse(self.stage.exists())
        with server(*self.args) as (port, _), Client(port) as client:
            self.call("--init-only", False)
            self.call("--recover", False)
            self.assertEqual(client.command("SET", "key", "survives"), b"OK")
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.command("GET", "key"), b"survives")

    def test_full_disk_during_recovery_keeps_marker_and_committed_prefix(self):
        self.require_filter()
        self.fresh()
        with server(*self.args, "--init") as (port, _), Client(port) as client:
            self.assertEqual(client.command("SET", "key", "stable"), b"OK")
        before = self.active.read_bytes()
        port = port_number()
        args = [SERVER, "--port", str(port), *self.args]
        with running(args, port, preexec_fn=no_space(b"fdatasync")) as proc, Client(port) as client:
            client.sock.sendall(frame("SET", "key", "pending") + frame("GET", "key"))
            self.assertEqual(client.file.read(1), b"")
            self.assertGreater(proc.wait(timeout=4), 0)
        uncertain = self.active.read_bytes()
        self.assertTrue(uncertain.startswith(before))
        self.assertGreater(len(uncertain), len(before))
        for stop in [no_space(b"write", (2, len(before))), no_space(b"renameat2", (4, 0))]:
            self.call("--recover", False, stop)
            self.assertTrue(self.failed.exists())
            self.assertEqual(self.active.read_bytes(), uncertain)
            self.assertEqual(os.getxattr(self.active, FRONTIER), boundary(len(before)))
            self.call("--check", False)
        self.call("--recover", True)
        self.assertFalse(self.failed.exists())
        self.assertEqual(self.active.read_bytes(), before)
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.command("GET", "key"), b"stable")
