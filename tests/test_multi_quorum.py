"""Compose independent replica groups, storage failures and partial availability."""
from contextlib import ExitStack
import ctypes
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_cluster import free_range, moved, slot
from test_journal import FRONTIER, boundary, fail_sync
from votes import INSPECT, Voter, bootstrap
from wire import Client, frame, server


class IndependentShards(unittest.TestCase):
    def setUp(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        self.stack = self.enterContext(ExitStack())
        self.port = free_range(8)
        self.members = {}
        self.processes = {}
        self.groups = {}
        for owner in (0, 1):
            paths = [self.directory() for _ in range(3)]
            group = self.groups[owner] = bootstrap(paths, owner, 2)
            for i, path in enumerate(paths):
                self.members[owner, i] = Voter(path, self.port + 2 + 3 * owner + i,
                                               i, owner, 2, group)

    def directory(self):
        return Path(self.stack.enter_context(tempfile.TemporaryDirectory()))

    def start(self, owner, member, *, fault=None):
        voter = self.members[owner, member]
        p = self.stack.enter_context(voter.running(preexec_fn=fault))
        self.processes[owner, member] = p
        return p

    def stop(self, owner, member):
        p = self.processes.pop((owner, member))
        p.kill()
        p.wait(timeout=4)

    def elect(self, owner):
        addresses = [self.members[owner, i].address() for i in range(3)]
        port = self.port + owner
        _, process = self.stack.enter_context(server(
            "--cluster", str(self.port), "2", "--dir", self.directory(),
            "--quorum", str(self.groups[owner]), *addresses, port=port))
        return self.stack.enter_context(Client(port)), process

    def test_a_voter_io_failure_and_partition_only_fence_the_affected_shard(self):
        left_key, right_key = b"{b}:left", b"{a}:right"
        self.assertLess(slot(left_key), 8192)
        self.assertGreaterEqual(slot(right_key), 8192)
        for owner in (0, 1):
            for i in range(3):
                self.start(owner, i, fault=fail_sync if (owner, i) == (0, 1) else None)
        left, owner0 = self.elect(0)
        right, owner1 = self.elect(1)
        self.assertEqual(left.command("SET", left_key, "committed"), b"OK")
        self.assertGreater(self.processes[0, 1].wait(timeout=5), 0)
        damaged = self.members[0, 1]
        self.assertTrue((damaged.path / "ratdis.failed").exists())
        self.assertEqual(os.getxattr(damaged.path / "ratdis.replica", FRONTIER), boundary(16))
        self.assertEqual(left.command("GET", left_key), b"committed")
        self.assertEqual(right.command("SET", right_key, "alive"), b"OK")

        # The left owner loses a second voter. Even a GET must fail closed.
        self.stop(0, 2)
        try:
            left.sock.sendall(frame("GET", left_key))
            self.assertEqual(left.file.read(1), b"")
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.assertGreater(owner0.wait(timeout=5), 0)
        # An independent minority loss is tolerable on the other shard.
        self.stop(1, 0)
        redirect = moved(slot(left_key), self.port)
        self.assertEqual(right.pipeline([("GET", right_key), ("GET", left_key),
                                         ("SET", left_key, "wrong"), ("SET", right_key, "new")]),
                         [b"alive", redirect, redirect, b"OK"])

        # Destroy neither authority nor identity. The simulated disk fault
        # is gone. Elect using the recovered stale voter and exactly one
        # survivor that actually accepted the original value.
        self.stop(0, 0)
        subprocess.run([*damaged.args(), "--recover"], capture_output=True, check=True, timeout=5)
        self.start(0, 1)
        self.start(0, 2)
        stale = damaged.ask(INSPECT)[2]
        current = self.members[0, 2].ask(INSPECT)[2]
        self.assertEqual(stale[2], 16)
        self.assertGreater(current[2], stale[2])
        restored, _ = self.elect(0)
        self.assertEqual(restored.pipeline([("GET", left_key), ("GET", right_key)]),
                         [b"committed", moved(slot(right_key), self.port + 1)])
        self.assertEqual(damaged.ask(INSPECT)[2], self.members[0, 2].ask(INSPECT)[2])
        self.assertEqual(right.command("GET", right_key), b"new")
        self.assertIsNone(owner1.poll())
