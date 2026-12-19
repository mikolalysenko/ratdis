"""Crash, partition, catch-up and failover drills using real owner processes."""
from contextlib import ExitStack
from pathlib import Path
import os
import signal
import socket
import subprocess
import tempfile
import time
import unittest

from test_cluster import free_range
from test_release import BLOCK, churn, cli
from votes import GROUP, INSPECT, Voter
from wire import Client, SERVER, frame, server


class Group(unittest.TestCase):
    def directory(self):
        return Path(self.stack.enter_context(tempfile.TemporaryDirectory()))

    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.port = free_range(6)
        self.voters = [Voter(self.directory(), self.port+1+i, i) for i in range(3)]
        self.running = {}
        for i in range(3):
            self.start(i, "--init")
        self.owner = self.directory()
        self.config = ["--quorum", str(GROUP), *(v.address() for v in self.voters)]

    def start(self, i, *flags):
        self.running[i] = self.stack.enter_context(self.voters[i].running(*flags))

    def kill(self, i):
        p = self.running.pop(i)
        p.kill()
        p.wait(timeout=4)

    def leader(self, *flags, d=None):
        return server(*self.config, "--dir", d or self.owner, *flags, port=self.port)

    def position(self, i):
        return self.voters[i].ask(INSPECT)[2]

    def await_ready(self, port, proc, timeout=12):
        until = time.monotonic() + timeout
        while time.monotonic() < until and proc.poll() is None:
            try:
                with Client(port) as c:
                    if c.command("PING") == b"PONG":
                        return
            except (EOFError, OSError):
                time.sleep(.03)
        self.fail(f"standby failed to take over, status {proc.poll()}")

    def standby(self, port):
        output = self.stack.enter_context(tempfile.TemporaryFile())
        argv = [SERVER, "--port", str(port), *self.config, "--dir", self.directory(), "--standby"]
        proc = subprocess.Popen(argv, stdout=output, stderr=output)

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

        self.addCleanup(stop)
        return proc

    def test_single_voter_failure_recovery_and_new_majority(self):
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "", b"\0\xff"), b"OK")
            self.kill(0)
            self.assertEqual(c.pipeline([("SET", "x", "yes"), ("GET", "x"), ("DEL", "")]),
                             [b"OK", b"yes", 1])
            # Return the old, shorter voter while the other two keep serving.
            self.start(0)
            until = time.monotonic() + 8
            while self.position(0) != self.position(1):
                self.assertLess(time.monotonic(), until)
                self.assertEqual(c.command("GET", "x"), b"yes")
                time.sleep(.05)
            self.kill(1)
            self.assertEqual(c.command("SET", "y", "second"), b"OK")
        self.kill(0)
        self.start(0)
        self.start(1)
        self.kill(2)
        # New quorum has just one member with y. No owner cache survives.
        with self.leader(d=self.directory()) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", ""), ("GET", "x"), ("GET", "y")]),
                             [None, b"yes", b"second"])
            self.assertEqual(self.position(0), self.position(1))
            self.assertEqual(self.position(1)[0], 2)

    def test_no_majority_no_mutation_or_read_reply(self):
        with self.leader() as (port, p), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "good"), b"OK")
            self.kill(1)
            self.kill(2)
            try:
                c.sock.sendall(frame("GET", "k") + frame("SET", "k", "uncertain"))
                self.assertEqual(c.file.read(1), b"")
            except (ConnectionResetError, BrokenPipeError):
                pass
            self.assertGreater(p.wait(timeout=5), 0)
        result = cli(*self.config, "--dir", self.directory(), "--port", str(self.port))
        self.assertGreater(result.returncode, 0)
        self.assertIn(b"majority", result.stderr)
        self.kill(0)
        self.start(1)
        self.start(2)
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), b"good")

    def test_paused_owner_cannot_publish_after_takeover(self):
        with self.leader() as (port, p), Client(port) as old:
            self.assertEqual(old.command("SET", "k", "old"), b"OK")
            backup_port = self.port+4
            backup = self.standby(backup_port)
            time.sleep(.2)
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", backup_port), timeout=.1).close()
            p.send_signal(signal.SIGSTOP)
            _, status = os.waitpid(p.pid, os.WUNTRACED)
            self.assertTrue(os.WIFSTOPPED(status))
            self.await_ready(backup_port, backup)
            with Client(backup_port) as new:
                self.assertEqual(new.command("GET", "k"), b"old")
                self.assertEqual(new.command("SET", "k", "new"), b"OK")
                old.sock.sendall(frame("GET", "k") + frame("SET", "k", "stale"))
                p.send_signal(signal.SIGCONT)
                try:
                    self.assertEqual(old.file.read(1), b"")
                except ConnectionResetError:
                    pass
                self.assertGreater(p.wait(timeout=5), 0)
                self.assertEqual(new.command("GET", "k"), b"new")

    def test_same_port_standby_takes_over_after_process_death(self):
        with self.leader() as (port, p), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "value"), b"OK")
            standby = self.standby(port)
            time.sleep(.25)
            self.assertIsNone(standby.poll())
            p.kill()
            p.wait(timeout=4)
            self.await_ready(port, standby)
            with Client(port) as new:
                self.assertEqual(new.command("GET", "k"), b"value")
                self.assertEqual(new.command("DEL", "k"), 1)

    def test_higher_generation_beats_longer_stale_log(self):
        with self.leader("--compact-at-mib", "1") as (port, _), Client(port) as c:
            self.assertEqual(churn(c, 200), [b"OK"] * 200)
            self.kill(0)
            self.assertEqual(churn(c, 56), [b"OK"] * 56)
            self.assertEqual(c.command("SET", "other", "recent"), b"OK")
            term, gen, length = self.position(1)
            self.assertEqual((term, gen), (1, 1))
            self.assertLess(length, 8192)
        self.kill(1)
        self.kill(2)
        self.start(0)
        self.start(1)
        self.assertGreater(self.position(0)[2], self.position(1)[2])
        with self.leader(d=self.directory()) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", "k"), ("GET", "other")]), [BLOCK, b"recent"])
            self.assertEqual(self.position(1)[0], 2)

    def test_election_refuses_wrong_or_repeated_identities(self):
        a, b, c = [v.address() for v in self.voters]
        for flags in (["--quorum", str(GROUP), a, a, c],
                      ["--quorum", str(GROUP), b, a, c],
                      ["--quorum", str(GROUP+1), a, b, c],
                      ["--quorum", str(GROUP), a, b, c, "--init"],
                      ["--standby"]):
            result = cli(*flags, "--dir", self.owner, "--port", str(self.port))
            self.assertGreater(result.returncode, 0, result)
        self.assertFalse((self.owner / "ratdis.mirror").exists())

    def test_resets_do_not_promote_owner_mirror(self):
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "value"), b"OK")
        mirror = self.owner / "ratdis.mirror"
        with mirror.open("r+b") as file:
            file.truncate(16)
        self.assertGreater(cli("--dir", self.owner, "--init-only").returncode, 0)
        for i in range(3):
            self.kill(i)
            self.start(i)
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), b"value")
