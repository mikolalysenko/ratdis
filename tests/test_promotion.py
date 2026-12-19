"""A FETCH offer applies only to the next command on the source stream."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes
import errno
import os
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Event
import time
import unittest

from test_cluster import free_range
from test_journal import FRONTIER, boundary, crc32c, fail_syscall
from test_recovery import encode, watermark
from test_release import BLOCK
from votes import APPEND, FETCH, HEAD, INSPECT, INSTALL, OK, PREPARE, REFUSED, Voter, bootstrap, read_exact, wal
from wire import Client, SERVER, server

SNAPSHOT, PROMOTE = 9, 10
ORIGINAL = wal() + encode(16, 0, b"k", b"before")
PARENT = (1, 0, len(ORIGINAL))
TARGET = (2, 0, len(ORIGINAL))


def offer_packet(voter, parent=PARENT, capability=PROMOTE):
    fields = list(HEAD.unpack(voter.packet(OK, 2, parent)))
    fields[10] = capability
    fields[-1] = crc32c(HEAD.pack(*fields)[:-4])
    return HEAD.pack(*fields)


class Promotion(unittest.TestCase):
    def setUp(self):
        self.paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(4)]
        self.group = bootstrap(self.paths[:3])
        self.port = free_range(4)
        self.members = [Voter(path, self.port + 1 + i, i, group=self.group)
                        for i, path in enumerate(self.paths[:3])]
        self.v = self.members[0]
        self.active = self.v.path / "ratdis.replica"

    def seed(self):
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 1)[0], OK)
            self.assertEqual(self.v.ask(INSTALL, 1, PARENT, ORIGINAL)[:3], (OK, 1, PARENT))

    def fetch(self):
        sock = self.enterContext(socket.create_connection(("127.0.0.1", self.v.port), timeout=4))
        sock.sendall(self.v.packet(FETCH, 2, PARENT))
        self.assertEqual(read_exact(sock, HEAD.size), offer_packet(self.v))
        self.assertEqual(read_exact(sock, len(ORIGINAL)), ORIGINAL)
        return sock

    def test_same_stream_rewrites_header_and_only_then_acknowledges(self):
        self.seed()
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 2)[:3], (OK, 2, PARENT))
            before = self.active.stat().st_ino
            peer = self.fetch()
            self.assertEqual(self.v.ask(PROMOTE, 2, PARENT)[:3], (REFUSED, 2, PARENT))
            peer.sendall(self.v.packet(PROMOTE, 2, PARENT))
            self.assertEqual(read_exact(peer, HEAD.size), self.v.packet(OK, 2, TARGET))
            self.assertNotEqual(self.active.stat().st_ino, before)
            self.assertEqual(self.active.read_bytes()[HEAD.size:], ORIGINAL)
            self.assertEqual(os.getxattr(self.active, FRONTIER), boundary(len(ORIGINAL)))
            peer.sendall(self.v.packet(PROMOTE, 2, PARENT))
            self.assertEqual(read_exact(peer, HEAD.size), self.v.packet(REFUSED, 2, TARGET))
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 2, TARGET)[-1], ORIGINAL)
            self.assertEqual(self.v.ask(APPEND, 1, PARENT)[0], REFUSED)
            self.assertEqual(self.v.ask(APPEND, 2, TARGET)[0], OK)

    def test_intervening_command_changed_parent_or_wrong_request_refuses(self):
        self.seed()
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 2)[0], OK)
            for promise, parent in [(1, PARENT), (2, (1, 1, PARENT[-1])), (2, (1, 0, PARENT[-1] + 1))]:
                peer = self.fetch()
                peer.sendall(self.v.packet(PROMOTE, promise, parent))
                self.assertEqual(read_exact(peer, HEAD.size), self.v.packet(REFUSED, 2, PARENT))
            peer = self.fetch()
            peer.sendall(self.v.packet(INSPECT))
            self.assertEqual(HEAD.unpack(read_exact(peer, HEAD.size))[5], OK)
            peer.sendall(self.v.packet(PROMOTE, 2, PARENT))
            self.assertEqual(read_exact(peer, HEAD.size), self.v.packet(REFUSED, 2, PARENT))
            stale = self.fetch()
            legacy = self.fetch()
            changed = wal() + encode(16, 0, b"k", b"change")
            self.assertEqual(len(changed), len(ORIGINAL))
            legacy.sendall(self.v.packet(INSTALL, 2, TARGET, changed))
            self.assertEqual(read_exact(legacy, HEAD.size), self.v.packet(OK, 2, TARGET))
            stale.sendall(self.v.packet(PROMOTE, 2, PARENT))
            self.assertEqual(read_exact(stale, HEAD.size), self.v.packet(REFUSED, 2, TARGET))
            self.assertEqual(self.v.ask(FETCH, 2, TARGET)[-1], changed)

    def test_high_shard_and_member_are_bound_to_the_published_snapshot(self):
        count, owner = 16384, 16383
        paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(3)]
        group = bootstrap(paths, owner, count)
        voter = Voter(paths[2], self.port, 2, owner, count, group)
        data = wal(count, owner) + watermark(16, 10)
        parent, goal = (1, 0, len(data)), (2, 0, len(data))
        with voter.running():
            self.assertEqual(voter.ask(PREPARE, 1)[0], OK)
            self.assertEqual(voter.ask(INSTALL, 1, parent, data)[0], OK)
        with voter.running(), socket.create_connection(("127.0.0.1", voter.port), timeout=4) as sock:
            self.assertEqual(voter.ask(PREPARE, 2)[0], OK)
            sock.sendall(voter.packet(FETCH, 2, parent))
            self.assertEqual(read_exact(sock, HEAD.size), offer_packet(voter, parent))
            self.assertEqual(read_exact(sock, len(data)), data)
            sock.sendall(voter.packet(PROMOTE, 2, parent))
            self.assertEqual(read_exact(sock, HEAD.size), voter.packet(OK, 2, goal))
        self.assertEqual((paths[2] / "ratdis.replica").read_bytes(), voter.packet(SNAPSHOT, 2, goal) + data)
        with voter.running():
            self.assertEqual(voter.ask(FETCH, 2, goal)[-1], data)

    def test_lost_reply_survives_restart_with_last_partial_page_and_clock(self):
        data = wal()
        for _ in range(16):
            data += encode(len(data), 0, b"k", BLOCK)
        data += watermark(len(data), 123)
        parent = (1, 7, len(data))
        goal = (2, 0, len(data))
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 1)[0], OK)
            self.assertEqual(self.v.ask(INSTALL, 1, parent, data)[0], OK)
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 2)[0], OK)
            with socket.create_connection(("127.0.0.1", self.v.port), timeout=4) as sock:
                sock.sendall(self.v.packet(FETCH, 2, parent))
                self.assertEqual(read_exact(sock, HEAD.size), offer_packet(self.v, parent))
                self.assertEqual(read_exact(sock, len(data)), data)
                sock.sendall(self.v.packet(PROMOTE, 2, parent))
                sock.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 4
            while self.v.ask(INSPECT)[2] != goal:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            self.assertEqual(self.v.ask(APPEND, 2, goal, watermark(len(data), 122))[0], REFUSED)
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 2, goal)[-1], data)
            self.assertEqual(self.v.ask(APPEND, 2, goal, watermark(len(data), 124))[0], OK)

    def source_fd(self, proc):
        directory = Path(f"/proc/{proc.pid}/fd")
        targets = [int(fd.name) for fd in directory.iterdir() if fd.resolve() == self.active.resolve()]
        self.assertEqual(len(targets), 1)
        return targets[0]

    def fail_copy(self, inject, *, readback=False):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        self.seed()
        if readback:
            # FETCH now also uses positional reads at the same offset.
            # Exempt the accepted file and fail the staging readback only.
            with self.v.running() as proc:
                source = self.source_fd(proc)
            def inject():
                fail_syscall(b"pread64", equals=[(2, len(ORIGINAL)), (3, HEAD.size)],
                             not_equals=[(0, source)])

        with self.v.running(preexec_fn=inject) as proc:
            if readback:
                self.assertEqual(self.source_fd(proc), source)
            self.assertEqual(self.v.ask(PREPARE, 2)[0], OK)
            peer = self.fetch()
            peer.sendall(self.v.packet(PROMOTE, 2, PARENT))
            self.assertEqual(peer.recv(1), b"")
            self.assertGreater(proc.wait(timeout=4), 0)
        self.assertEqual(self.active.read_bytes()[HEAD.size:], ORIGINAL)
        self.assertTrue(self.active.with_name("ratdis.failed").is_file())
        check = subprocess.run([*self.v.args(), "--check"], capture_output=True, timeout=4)
        self.assertGreater(check.returncode, 0, check)
        recovered = subprocess.run([*self.v.args(), "--recover"], capture_output=True, timeout=4)
        self.assertEqual(recovered.returncode, 0, recovered)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 2, PARENT))
            self.assertEqual(self.v.ask(FETCH, 2, PARENT)[-1], ORIGINAL)

    def test_comparison_failure_keeps_original_and_withholds_reply(self):
        self.fail_copy(None, readback=True)

    def test_no_space_withholds_reply_and_discards_staging_file_on_restart(self):
        self.fail_copy(lambda: fail_syscall(b"write", equals=[(2, len(ORIGINAL))],
                                           error_code=errno.ENOSPC))
        self.assertFalse(self.active.with_name("ratdis.replica.next").exists())

    def source(self, listener, capability, closing, answer):
        with listener.accept()[0] as sock, sock.makefile("rb") as stream:
            sock.settimeout(8)
            self.assertEqual(stream.read(HEAD.size), self.v.packet(INSPECT))
            sock.sendall(self.v.packet(OK, 1, PARENT))
            self.assertEqual(stream.read(HEAD.size), self.v.packet(PREPARE, 2))
            sock.sendall(self.v.packet(OK, 2, PARENT))
            self.assertEqual(stream.read(HEAD.size), self.v.packet(FETCH, 2, PARENT))
            header = offer_packet(self.v, capability=capability)
            sock.sendall(header + ORIGINAL)
            if capability == PROMOTE:
                self.assertEqual(stream.read(HEAD.size), self.v.packet(PROMOTE, 2, PARENT))
            else:
                self.assertEqual(stream.read(HEAD.size), self.v.packet(INSTALL, 2, TARGET))
                self.assertEqual(stream.read(len(ORIGINAL)), ORIGINAL)
            sock.sendall(self.v.packet(OK, 2, answer))
            if answer != TARGET:
                try:
                    self.assertEqual(stream.read(1), b"")
                except ConnectionResetError:
                    pass
                return
            try:
                while header := stream.read(HEAD.size):
                    self.assertEqual(header, self.v.packet(APPEND, 2, TARGET))
                    sock.sendall(self.v.packet(OK, 2, TARGET))
            except (ConnectionResetError, BrokenPipeError):
                # The server context kills the owner after GET returns.
                if not closing.is_set():
                    raise

    def check_owner(self, capability, answer=TARGET):
        with ExitStack() as stack:
            stack.enter_context(self.members[1].running())
            listener = stack.enter_context(socket.socket())
            listener.settimeout(8)
            listener.bind(("127.0.0.1", self.v.port))
            listener.listen()
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            closing = Event()
            task = pool.submit(self.source, listener, capability, closing, answer)
            args = ["--quorum", str(self.group), *(v.address() for v in self.members),
                    "--dir", self.paths[3]]
            if answer != TARGET:
                result = subprocess.run([SERVER, "--port", str(self.port), *args],
                                        capture_output=True, timeout=8)
                self.assertGreater(result.returncode, 0, result)
                self.assertEqual(self.members[1].ask(FETCH, 2, TARGET)[-1], ORIGINAL)
            else:
                with server(*args, port=self.port), Client(self.port) as client:
                    self.assertEqual(client.command("GET", "k"), b"before")
                    closing.set()
            task.result(timeout=8)

    def test_owner_promotes_only_advertising_source(self):
        self.check_owner(PROMOTE)

    def test_stale_promotion_receipt_cannot_supply_the_second_vote(self):
        # A valid CRC, the right promise and a stale position must still
        # fail the election when the only real voter installs successfully.
        self.check_owner(PROMOTE, PARENT)

    def test_owner_installs_on_legacy_source(self):
        self.check_owner(0)

    def test_owner_installs_on_unknown_capability(self):
        self.check_owner(PROMOTE + 1)
