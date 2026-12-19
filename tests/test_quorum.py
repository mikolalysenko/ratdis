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
from test_journal import FRONTIER, boundary
from test_release import BLOCK, churn, cli
from votes import FETCH, HEAD, INSPECT, OK, PREPARE, REFUSED, Voter, bootstrap
from wire import Client, SERVER, frame, server


class Group(unittest.TestCase):
    def directory(self):
        return Path(self.stack.enter_context(tempfile.TemporaryDirectory()))

    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.port = free_range(6)
        paths = [self.directory() for _ in range(3)]
        self.group = bootstrap(paths)
        self.voters = [Voter(path, self.port+1+i, i, group=self.group) for i, path in enumerate(paths)]
        self.running = {}
        for i in range(3):
            self.start(i)
        self.owner = self.directory()
        self.config = ["--quorum", str(self.group), *(v.address() for v in self.voters)]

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

    def standby(self, port, config=None):
        output = self.stack.enter_context(tempfile.TemporaryFile())
        argv = [SERVER, "--port", str(port), *(config or self.config), "--dir", self.directory(), "--standby"]
        proc = subprocess.Popen(argv, stdout=output, stderr=output)

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

        self.addCleanup(stop)
        return proc

    def test_failure_marker_blocks_campaign_before_any_promise(self):
        marker = self.owner / "ratdis.failed"
        marker.touch(mode=0o600)
        for standby in ([], ["--standby"]):
            attempt = cli(*self.config, "--dir", self.owner, "--port", str(self.port), *standby)
            self.assertGreater(attempt.returncode, 0, attempt)
            self.assertEqual(list(self.owner.iterdir()), [marker])
            for voter in self.voters:
                self.assertEqual(voter.ask(INSPECT)[:3], (OK, 0, (0, 0, 16)))
        # A healthy, separate working directory is still eligible immediately.
        with self.leader(d=self.directory()) as (port, _), Client(port) as client:
            self.assertEqual(client.command("PING"), b"PONG")
            self.assertEqual(self.position(0), (1, 0, 16))

    def test_boundary_jump_cannot_strand_an_eligible_majority(self):
        # One legitimate maximum jump must never cause a proposer to keep
        # advancing that voter alone, out of reach of both other voters.
        jump = 1 << 20
        self.assertEqual(self.voters[0].ask(PREPARE, jump)[:2], (OK, jump))
        self.kill(0)
        self.start(0)
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "retained"), b"OK")
            self.assertEqual(self.position(1), self.position(2))
            self.assertEqual(self.position(2)[0], 1)
            self.assertEqual(self.voters[0].ask(INSPECT)[1], jump)
        self.kill(2)
        self.kill(1)
        self.start(1)
        # The upper and lower positions now admit one common next term.
        with self.leader(d=self.directory()) as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), b"retained")
            self.assertEqual(self.position(1)[0], jump + 1)

    def test_disjoint_intervals_need_a_fresh_ballot_after_catchup(self):
        jump = 1 << 20
        self.kill(2)
        for promise in (jump, jump * 2):
            self.assertEqual(self.voters[1].ask(PREPARE, promise)[:2], (OK, promise))
            self.kill(1)
            self.start(1)
        # The first two rounds may advance the lagging voter but cannot
        # install a snapshot, even when the promises come to agree.
        for promise in (jump, jump * 2):
            failed = cli(*self.config, "--dir", self.owner, "--port", str(self.port))
            self.assertGreater(failed.returncode, 0)
            self.assertIn(b"majority", failed.stderr)
            self.assertEqual(self.voters[0].ask(INSPECT)[1:3], (promise, (0, 0, 16)))
            self.assertEqual(self.voters[1].ask(INSPECT)[1:3], (jump * 2, (0, 0, 16)))
            self.kill(0)
            self.start(0)
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(self.position(0), (jump * 2 + 1, 0, 16))
            self.assertEqual(c.command("SET", "k", "v"), b"OK")

    def check_repair(self, client, target, base, probe=("PING",), expected=b"PONG"):
        # The on-disk header names the last installed snapshot. APPEND
        # extends only the separately committed end. The two cases are
        # distinguishable even when restart renewed the inode first.
        deadline = time.monotonic() + 8
        while self.position(0) != target:
            self.assertLess(time.monotonic(), deadline)
            self.assertEqual(client.command(*probe), expected)
            time.sleep(.03)
        replica = self.voters[0].path / "ratdis.replica"
        data = replica.read_bytes()
        self.assertEqual(HEAD.unpack_from(data)[7:10], base)
        self.assertEqual(os.getxattr(replica, FRONTIER), boundary(target[2]))
        self.assertEqual(data[HEAD.size:], (self.owner / "ratdis.mirror").read_bytes())

    def test_reconnect_one_batch_boundary_and_full_install(self):
        # Each SET adds exactly 4096 WAL bytes. Include both the last valid
        # suffix and an otherwise identical gap one byte over the RPC cap.
        with self.leader() as (port, _), Client(port) as c:
            base = self.position(0)
            for extra in (b"", b"x"):
                before = self.position(0)
                self.kill(0)
                batch = [("SET", "k", BLOCK)] * 255 + [("SET", "k", BLOCK + extra)]
                self.assertEqual(c.pipeline(batch), [b"OK"] * 256)
                target = self.position(1)
                self.assertEqual(target[2] - before[2], (1 << 20) + len(extra))
                self.start(0)
                self.check_repair(c, target, target if extra else base)
                self.assertEqual(c.command("GET", "k"), BLOCK + extra)

    def test_reconnect_after_unconfirmed_write_installs(self):
        from faults import Bridge
        bridge = Bridge(self.port + 4, self.voters[0].port)
        self.addCleanup(bridge.close)
        self.config[2] = f"127.0.0.1:{bridge.port}"
        with self.leader() as (port, _), Client(port) as c:
            # Force a durable write on voter zero but hide its response.
            bridge.fault = "lose_first_write_ack"
            self.assertEqual(c.command("SET", "lost", "ack"), b"OK")
            self.assertTrue(bridge.fired.wait(2))
            self.assertEqual(self.position(0), self.position(1))
            self.assertEqual(c.command("SET", "later", "mutation"), b"OK")
            self.assertLess(self.position(0)[2], self.position(1)[2])
            bridge.fault = ""
            bridge.fired.clear()
            target = self.position(1)
            self.check_repair(c, target, target)
            self.assertEqual(c.command("GET", "lost"), b"ack")

    def test_reconnect_across_snapshot_cannot_append(self):
        with self.leader("--compact-at-mib", "1") as (port, _), Client(port) as c:
            self.kill(0)
            self.assertEqual(churn(c, 256), [b"OK"] * 256)
            self.assertEqual(c.command("SET", "k", "last"), b"OK")
            target = self.position(1)
            self.assertEqual(target[1], 1)
            self.assertLess(target[2], 1 << 20)
            self.start(0)
            self.check_repair(c, target, target)
            self.assertEqual(c.command("GET", "k"), b"last")

    def test_single_voter_failure_recovery_and_new_majority(self):
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "", b"\0\xff"), b"OK")
            self.kill(0)
            self.assertEqual(c.pipeline([("SET", "x", "yes"), ("GET", "x"), ("DEL", "")]),
                             [b"OK", b"yes", 1])
            # Return the old, shorter voter while the other two keep serving.
            self.start(0)
            self.check_repair(c, self.position(1), (1, 0, 16), ("GET", "x"), b"yes")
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

    def test_expired_miss_advances_quorum_and_is_not_repeated(self):
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "short", "PX", 30), b"OK")
            before = self.position(0)[2]
            self.kill(1)
            time.sleep(.05)
            self.assertIsNone(c.command("GET", "k"))
            self.assertEqual(self.position(0)[2], before + 28)
            self.assertEqual(c.command("DEL", "k"), 0)
            self.assertEqual(self.position(2)[2], before + 28)
        self.kill(0)
        self.kill(2)
        self.start(1)
        self.start(2)
        with self.leader() as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", "k"))
            self.assertEqual(self.position(1)[2], before + 28)

    def test_conditional_set_reuses_deadline_on_new_majority(self):
        with self.leader() as (port, p), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "first", "PX", 600000, "NX"), b"OK")
            deadline = c.command("PEXPIRETIME", "k")
            self.assertEqual(c.pipeline([("SET", "k", "no", "NX", "GET"),
                                         ("SET", "k", "kept", "GET", "XX", "KEEPTTL"),
                                         ("PEXPIRETIME", "k")]), [b"first", b"first", deadline])
            self.kill(1)
            self.kill(2)
            try:
                c.sock.sendall(frame("SET", "k", "no", "NX", "GET") + frame("GET", "k"))
                self.assertEqual(c.file.read(1), b"")
            except (ConnectionResetError, BrokenPipeError):
                pass
            self.assertGreater(p.wait(timeout=5), 0)
        self.kill(0)
        self.start(1)
        self.start(2)
        with self.leader(d=self.directory()) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", "k"), ("PEXPIRETIME", "k")]), [b"kept", deadline])

    def test_getdel_needs_a_majority_and_survives_handoff(self):
        with self.leader() as (port, p), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", "k", "value"), ("SET", "remove", "other", "EX", 600),
                                         ("GETDEL", "remove")]), [b"OK", b"OK", b"other"])
            self.kill(1)
            self.kill(2)
            try:
                c.sock.sendall(frame("GETDEL", "k") + frame("TYPE", "k"))
                self.assertEqual(c.file.read(1), b"")
            except (ConnectionResetError, BrokenPipeError):
                pass
            self.assertGreater(p.wait(timeout=5), 0)
        self.kill(0)
        self.start(1)
        self.start(2)
        with self.leader(d=self.directory()) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("exists", "remove"), ("type", "k"), ("getdel", "k"),
                                         ("exists", "k")]), [0, b"string", b"value", 0])

    def test_read_only_groups_require_fresh_confirmations(self):
        # Cross the 64-event cap, with both a hit and a miss on every socket.
        with self.leader() as (port, owner), ExitStack() as stack:
            peers = [stack.enter_context(Client(port)) for _ in range(65)]
            self.assertEqual(peers[0].command("SET", "k", "old"), b"OK")
            burst = frame("GET", "k") + frame("GET", "unknown")
            expected = b"$3\r\nold\r\n$-1\r\n"
            for peer in peers:
                peer.sock.sendall(burst)
            for peer in peers:
                self.assertEqual(peer.file.read(len(expected)), expected)

            # Queue the next read-only groups after loss of the majority,
            # before the old owner can attempt another heartbeat.
            owner.send_signal(signal.SIGSTOP)
            try:
                _, status = os.waitpid(owner.pid, os.WUNTRACED)
                self.assertTrue(os.WIFSTOPPED(status))
                self.kill(1)
                self.kill(2)
                for peer in peers:
                    peer.sock.sendall(burst)
            finally:
                owner.send_signal(signal.SIGCONT)
            self.assertGreater(owner.wait(timeout=5), 0)
            for peer in peers:
                try:
                    self.assertEqual(peer.file.read(1), b"")
                except ConnectionResetError:
                    pass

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

    def test_stalled_majority_releases_no_reply(self):
        # Two voters take the bytes into their socket buffers and never
        # answer. A vote is a confirmation read back, never a completed send.
        with self.leader() as (port, p), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "good"), b"OK")
            stalled = [self.running[i] for i in (1, 2)]
            try:
                for voter in stalled:
                    voter.send_signal(signal.SIGSTOP)
                    _, status = os.waitpid(voter.pid, os.WUNTRACED)
                    self.assertTrue(os.WIFSTOPPED(status))
                try:
                    c.sock.sendall(frame("GET", "k") + frame("SET", "k", "uncertain"))
                    self.assertEqual(c.file.read(1), b"")
                except (ConnectionResetError, BrokenPipeError):
                    pass
                self.assertGreater(p.wait(timeout=5), 0)
            finally:
                for voter in stalled:
                    voter.send_signal(signal.SIGCONT)

    def test_delayed_fetch_cannot_install_after_standby_takes_over(self):
        with self.leader() as (port, _), Client(port) as client:
            self.assertEqual(client.command("SET", "k", "old"), b"OK")
        for i in range(3):
            self.kill(i)
            self.start(i)
        # Relay just the first candidate's connection to the chosen source.
        # Hold the last FETCH bytes past the normal election suppression.
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", self.port + 4))
        listener.listen()
        listener.settimeout(5)
        config = self.config.copy()
        config[2] = f"127.0.0.1:{self.port + 4}"
        first = self.standby(self.port, config)
        sender = self.enterContext(listener.accept()[0])
        sender.settimeout(5)
        donor = self.enterContext(socket.create_connection(("127.0.0.1", self.voters[0].port), timeout=5))
        commands = self.enterContext(sender.makefile("rb"))
        replies = self.enterContext(donor.makefile("rb"))
        for op in (INSPECT, PREPARE, FETCH):
            request = commands.read(HEAD.size)
            self.assertEqual(HEAD.unpack(request)[5], op)
            donor.sendall(request)
            response = replies.read(HEAD.size)
            self.assertEqual(HEAD.unpack(response)[5], OK)
            sender.sendall(response)
        size, offer = HEAD.unpack(response)[9:11]
        self.assertEqual(offer, 10)  # PROMOTE
        body = replies.read(size)
        self.assertEqual(len(body), size)

        backup_port = self.port + 5
        backup = self.standby(backup_port)
        self.await_ready(backup_port, backup)
        with Client(backup_port) as current:
            self.assertEqual(current.command("GET", "k"), b"old")
            self.assertEqual(current.command("SET", "k", "new"), b"OK")
            # The other two voters could have elected the backup first.
            deadline = time.monotonic() + 6
            while self.position(0)[0] != 3:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.03)
            self.assertIsNone(first.poll())
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", self.port), timeout=.1).close()

            sender.sendall(body)
            stale = commands.read(HEAD.size)
            self.assertEqual(HEAD.unpack(stale)[5:7], (10, 2))
            donor.sendall(stale)
            refusal = replies.read(HEAD.size)
            self.assertEqual(HEAD.unpack(refusal)[5:7], (REFUSED, 3))
            sender.sendall(refusal)
            self.assertGreater(first.wait(timeout=5), 0)
            self.assertEqual(current.command("GET", "k"), b"new")
        backup.kill()
        backup.wait(timeout=4)
        for i in range(3):
            self.kill(i)
            self.start(i)
        with self.leader() as (port, _), Client(port) as client:
            self.assertEqual(client.command("GET", "k"), b"new")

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
        for flags in (["--quorum", str(self.group), a, a, c],
                      ["--quorum", str(self.group), b, a, c],
                      ["--quorum", str(self.group+1), a, b, c],
                      ["--quorum", str(self.group), a, b, c, "--init"],
                      ["--standby"]):
            result = cli(*flags, "--dir", self.owner, "--port", str(self.port))
            self.assertGreater(result.returncode, 0, result)
        self.assertFalse((self.owner / "ratdis.mirror").exists())

    def test_erased_voter_cannot_vote_and_rebuild_fences_old_majority(self):
        self.kill(2)
        with self.leader() as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "key", "must survive"), b"OK")
        self.kill(0)
        self.kill(1)
        self.start(2)
        # Reuse B's address and member number with a freshly created disk.
        fresh = [self.directory() for _ in range(3)]
        new = bootstrap(fresh)
        self.assertNotEqual(new, self.group)
        impostor = Voter(fresh[1], self.voters[1].port, 1, group=self.group)
        for flag in ("--init", "--init-only", "--check"):
            self.assertGreater(cli(*impostor.args()[1:], flag).returncode, 0)
        with Voter(fresh[1], self.voters[1].port, 1, group=new).running():
            failed = cli(*self.config, "--dir", self.owner, "--port", str(self.port))
            self.assertGreater(failed.returncode, 0)
            self.assertIn(b"majority", failed.stderr)
        self.kill(2)
        # Recover from A and C. A is the only survivor with this write.
        dest = [self.directory() for _ in range(3)]
        rebuild = ["--rebuild-group", str(self.group), "0", "1"]
        one, two = self.voters[0].path, self.voters[2].path
        for invalid in (["0", one, "0", one], ["0", one, "1", two], ["0", one, "2", fresh[2]]):
            self.assertGreater(cli(*rebuild, *invalid, *dest).returncode, 0)
            self.assertFalse((one / "ratdis.retired").exists())
        ok = cli(*rebuild, "2", two, "0", one, *dest)
        self.assertEqual(ok.returncode, 0, ok)
        restored = int(ok.stdout)
        self.assertNotIn(restored, (self.group, new))
        for i in (0, 2):
            self.assertGreater(cli(*self.voters[i].args()[1:], "--check").returncode, 0)
            self.assertTrue((self.voters[i].path / "ratdis.retired").exists())
        voters = [Voter(d, self.port+1+i, i, group=restored) for i, d in enumerate(dest)]
        for a, b in ((1, 2), (0, 1), (0, 2)):
            with voters[a].running(), voters[b].running():
                config = ["--quorum", str(restored), *(v.address() for v in voters)]
                with server(*config, "--dir", self.directory(), port=self.port) as (port, _), Client(port) as c:
                    self.assertEqual(c.command("GET", "key"), b"must survive")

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
