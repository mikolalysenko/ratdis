"""Snapshot payloads include the WAL signature and exclude the voter header."""
import ctypes
from pathlib import Path
import socket
import tempfile
import unittest

from test_journal import fail_syscall
from test_recovery import encode
from votes import FETCH, HEAD, INSPECT, INSTALL, OK, PREPARE, REFUSED, Voter, bootstrap, read_exact, wal
from wire import port_number


PAGE = 65536


def image(n):
    data = bytearray(wal())
    # Use full 4096-byte records except at the end. Reserve enough room
    # for a legal final record even if n ends on an awkward boundary.
    while len(data) < n:
        remaining = n - len(data)
        size = min(4096, remaining)
        if 0 < remaining - size < 30:
            size -= 30
        value = (len(data).to_bytes(4, "little") * 1024)[:size - 29]
        data.extend(encode(len(data), 0, b"k", value))
    return bytes(data)


class Transfer(unittest.TestCase):
    def setUp(self):
        paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(3)]
        self.v = Voter(paths[0], port_number(), group=bootstrap(paths))
        self.active = paths[0] / "ratdis.replica"
        self.stage = paths[0] / "ratdis.replica.next"
        self.base = (1, 0, 16)
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 1)[0], OK)
            self.assertEqual(self.v.ask(INSTALL, 1, self.base, wal())[:3], (OK, 1, self.base))
        self.original = self.active.read_bytes()

    def test_exact_and_partial_pages(self):
        for generation, n in enumerate((PAGE - 1, PAGE, PAGE + 1, 2 * PAGE, 16 * PAGE + 7), 1):
            with self.subTest(n=n), self.v.running():
                data = image(n)
                point = (1, generation, n)
                self.assertEqual(self.v.ask(INSTALL, 1, point, data)[:3], (OK, 1, point))
                self.assertEqual(self.v.ask(FETCH, 1, point)[-1], data)
                self.assertEqual(self.active.read_bytes()[HEAD.size:], data)
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 1, point)[-1], data)

    def test_short_body_retains_old_vote_and_removes_stage(self):
        data = image(2 * PAGE + 31)
        point = (1, 1, len(data))
        with self.v.running():
            for cut in (0, PAGE - 1, PAGE, PAGE + 1, len(data) - 1):
                with self.subTest(cut=cut), socket.create_connection(("127.0.0.1", self.v.port), 4) as s:
                    s.sendall(self.v.packet(INSTALL, 1, point, data[:cut]))
                    s.shutdown(socket.SHUT_WR)
                    self.assertEqual(read_exact(s, HEAD.size),
                                     self.v.packet(REFUSED, 1, self.base))
                    self.assertEqual(s.recv(1), b"")
                self.assertFalse(self.stage.exists())
                self.assertEqual(self.active.read_bytes(), self.original)
                self.assertEqual(self.v.ask(FETCH, 1, self.base)[-1], wal())
            self.assertEqual(self.v.ask(INSTALL, 1, point, data)[:3], (OK, 1, point))
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 1, point)[-1], data)

    def require_injection(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")

    def test_second_write_failure_never_publishes_prefix(self):
        self.require_injection()
        data = image(PAGE + 97)
        target = (1, 1, len(data))
        with self.v.running(preexec_fn=lambda: fail_syscall(b"write", equals=[(2, 97)])) as proc:
            with self.assertRaises((EOFError, ConnectionError)):
                self.v.ask(INSTALL, 1, target, data)
            self.assertGreater(proc.wait(timeout=4), 0)
        self.assertEqual(self.stage.read_bytes()[HEAD.size:], data[:PAGE])
        self.assertEqual(self.active.read_bytes(), self.original)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 1, self.base))
            self.assertFalse(self.stage.exists())
            self.assertEqual(self.v.ask(FETCH, 1, self.base)[-1], wal())

    def test_second_read_failure_cannot_send_stale_page(self):
        self.require_injection()
        data = image(2 * PAGE + 73)
        target = (1, 1, len(data))
        with self.v.running():
            self.assertEqual(self.v.ask(INSTALL, 1, target, data)[0], OK)

        def fail_second():
            fail_syscall(b"pread64", equals=[(2, PAGE), (3, HEAD.size + PAGE)])

        with self.v.running(preexec_fn=fail_second) as proc:
            answer = self.v.ask(FETCH, 1, target)
            self.assertEqual(answer[:3], (OK, 1, target))
            self.assertEqual(answer[-1], data[:PAGE])
            self.assertGreater(proc.wait(timeout=4), 0)
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 1, target)[-1], data)
