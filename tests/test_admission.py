"""Connection limits, packed epoll tokens and recovery from descriptor pressure."""
from contextlib import ExitStack
import resource
import select
import socket
import subprocess
import tempfile
import time
import unittest

from wire import Client, SERVER, frame, port_number, reply, running, server


def low_fds():
    resource.setrlimit(resource.RLIMIT_NOFILE, (48, 48))


def connect(port):
    # A FIN and the next accept can be ready in either order.
    deadline = time.monotonic() + 4
    while True:
        client = Client(port)
        try:
            if client.command("PING") != b"PONG":
                raise AssertionError("unexpected ping reply")
            return client
        except (OSError, EOFError):
            client.__exit__(None, None, None)
            if time.monotonic() >= deadline:
                raise
            time.sleep(.01)


class Admission(unittest.TestCase):
    def test_strict_cli(self):
        for rest in [[], ["0"], ["16385"], ["+1"], ["-1"], ["2", "--max-clients", "2"]]:
            with self.subTest(rest=rest):
                p = subprocess.run([SERVER, "--max-clients", *rest], capture_output=True, timeout=4)
                self.assertGreater(p.returncode, 0)
                self.assertIn(b"usage:", p.stderr)

    def test_reuse_after_overflow_discards_input_and_session(self):
        with server("--max-clients", "2") as (port, proc), connect(port) as keeper:
            for i in range(8):
                with connect(port) as c:
                    self.assertIsNone(c.command("CLIENT", "GETNAME"))
                    self.assertEqual(c.command("CLIENT", "SETNAME", f"old{i}"), b"OK")
                    c.sock.sendall(frame("SET", "incomplete", "old")[:-1])
                    with Client(port) as extra, self.assertRaises((EOFError, OSError)):
                        extra.command("PING")
                self.assertIsNone(keeper.command("GET", "incomplete"))
            self.assertIsNone(proc.poll())

    def test_incomplete_bytes_do_not_renew_an_idle_slot(self):
        # Keep one connection active. Trickle a valid but incomplete SET on
        # the other and require the next tenant to see a fresh session.
        with server("--max-clients", "2", "--idle-seconds", "1") as (port, proc), \
                connect(port) as active, connect(port) as slow:
            request = frame("SET", "unfinished", b"x" * 512)
            slow.sock.sendall(request[:40])
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                self.assertEqual(active.command("PING"), b"PONG")
                try:
                    if select.select([slow.sock], [], [], .08)[0]:
                        self.assertEqual(slow.sock.recv(1), b"")
                        break
                    slow.sock.sendall(b"x")
                except (BrokenPipeError, ConnectionResetError):
                    break
            else:
                self.fail("incomplete SET retained its slot past the idle sweeps")
            with connect(port) as fresh:
                self.assertIsNone(fresh.command("GET", "unfinished"))
            self.assertIsNone(proc.poll())

    def test_fragmented_frame_without_idle_limit(self):
        with server("--idle-seconds", "0") as (port, _), connect(port) as c:
            request = frame("SET", "fragment", b"before\x00after")
            c.sock.sendall(request[:-1])
            time.sleep(1.15)
            c.sock.sendall(request[-1:])
            self.assertEqual(reply(c.file), b"OK")
            self.assertEqual(c.command("GET", "fragment"), b"before\x00after")

    def test_token_high_byte_survives_flush_and_reuse(self):
        # Slots 0, 256 and 512 have identical low bytes. Read out of order.
        with tempfile.TemporaryDirectory() as d, server(
                "--dir", d, "--init", "--max-clients", "520",
                "--idle-seconds", "0") as (port, proc), ExitStack() as stack:
            clients = [stack.enter_context(connect(port)) for _ in range(520)]
            ids = [c.command("CLIENT", "ID") for c in clients]
            self.assertEqual(len(set(ids)), len(ids))
            for i, c in enumerate(clients):
                c.sock.sendall(frame("SET", f"fd:{i}", i) + frame("GET", f"fd:{i}"))
            for i in reversed(range(len(clients))):
                self.assertEqual(reply(clients[i].file), b"OK")
                self.assertEqual(reply(clients[i].file), str(i).encode())
            for i in range(0, len(clients), 7):
                clients[i].__exit__(None, None, None)
            for i in range(0, len(clients), 7):
                c = stack.enter_context(connect(port))
                self.assertGreater(c.command("CLIENT", "ID"), max(ids))
                self.assertEqual(c.command("GET", f"fd:{i}"), str(i).encode())
            self.assertIsNone(proc.poll())

    def test_low_soft_limit_reserves_storage_descriptors(self):
        port = port_number()
        with tempfile.TemporaryDirectory() as d, running(
                [SERVER, "--dir", d, "--init", "--max-clients", "512", "--port", str(port)],
                port, preexec_fn=low_fds) as proc, ExitStack() as stack:
            clients = [stack.enter_context(connect(port)) for _ in range(32)]
            with Client(port) as extra, self.assertRaises((EOFError, OSError)):
                extra.command("PING")
            self.assertEqual(clients[-1].command("SET", "retained", "yes"), b"OK")
            self.assertEqual(clients[0].command("GET", "retained"), b"yes")
            self.assertIsNone(proc.poll())

    def test_runtime_descriptor_exhaustion(self):
        with server("--idle-seconds", "0") as (port, proc), connect(port) as keeper:
            limit = resource.RLIMIT_NOFILE
            old = resource.prlimit(proc.pid, limit)
            try:
                resource.prlimit(proc.pid, limit, (3, old[1]))
                with socket.create_connection(("127.0.0.1", port), timeout=5) as waiting:
                    waiting.sendall(frame("PING"))
                    # The listen queue may be full, established clients must progress.
                    for _ in range(4):
                        time.sleep(.06)
                        self.assertEqual(keeper.command("PING"), b"PONG")
                    self.assertIsNone(proc.poll())
                    resource.prlimit(proc.pid, limit, old)
                    with waiting.makefile("rb") as f:
                        self.assertEqual(reply(f), b"PONG")
            finally:
                if proc.poll() is None:
                    resource.prlimit(proc.pid, limit, old)
            with connect(port) as fresh:
                self.assertEqual(fresh.command("PING"), b"PONG")
