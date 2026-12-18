from contextlib import ExitStack
import os
from pathlib import Path
import resource
import signal
import struct
import subprocess
import tempfile
import time
import unittest

from wire import Client, SERVER, frame, port_number, reply, running, server


def crc32c(data):
    state = 0xffffffff
    for byte in data:
        state ^= byte
        for _ in range(8):
            state = (state >> 1) ^ (0x82f63b78 if state & 1 else 0)
    return state ^ 0xffffffff


def cap_file_size():
    # A short write followed by EFBIG, without needing an actual full disk.
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (32, 32))


class Journal(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.args = ["--dir", self.directory]
        self.create = [*self.args, "--init"]
        self.path = Path(self.directory) / "ratdis.wal"

    def refuse(self, *extra):
        result = subprocess.run([SERVER, "--port", str(port_number()), *self.args, *extra],
                                capture_output=True, timeout=3)
        # Refusing a corrupt journal should exit cleanly, not die by signal.
        self.assertGreater(result.returncode, 0, result)
        self.assertTrue(result.stderr)

    def test_exact_record_format(self):
        self.assertEqual(crc32c(b"123456789"), 0xe3069283)
        key = b"k\0\r\n"
        values = [b"before", bytes(range(256)) * 16, b""]
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("set", key, values[0]), ("set", key, values[1]),
                                         ("del", key)]), [b"OK", b"OK", 1])
        tag = b"RATDIS01" + bytes([1, 0, 16, 12])
        expected = tag + struct.pack("<I", crc32c(tag))
        # Calculate the single key's physical bucket without consulting the WAL.
        h = 14695981039346656037
        for byte in key:
            h = ((h ^ byte) * 1099511628211) & ((1 << 64) - 1)
        cell = ((h ^ (h >> 32)) % 4096) * 16
        for value, deadline in zip(values, [2**64-1, 2**64-1, 0]):
            body = key + value
            head = struct.pack("<IIQHHI", len(expected), cell, deadline, len(key),
                               len(value), crc32c(body))
            expected += head + struct.pack("<I", crc32c(head)) + body
        self.assertEqual(self.path.read_bytes(), expected)

    def test_crash_binary_overwrite_delete_and_deadline(self):
        with server(*self.create) as (port, proc), Client(port) as client:
            answers = client.pipeline([
                ("set", b"", b"x"), ("set", b"", b"\0\r\n"),
                ("set", "b", "remove"), ("del", "b"),
                ("set", "c", "temporary", "PX", 150),
                ("set", "d", "persistent", "EX", 60),
                ("get", b"")])
            self.assertEqual(answers, [b"OK", b"OK", b"OK", 1, b"OK", b"OK", b"\0\r\n"])
            proc.kill()
        time.sleep(.18)
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.pipeline([("get", k) for k in ("", "b", "c", "d")]),
                             [b"\0\r\n", None, None, b"persistent"])
            self.assertEqual(client.command("SET", b"", b"fresh"), b"OK")
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.command("GET", b""), b"fresh")

    def test_every_cut_of_tail(self):
        with server(*self.create) as (port, _), Client(port) as client:
            self.assertEqual(client.command("SET", "k", "before"), b"OK")
            prev = self.path.read_bytes()
            self.assertEqual(client.command("SET", "k", "after"), b"OK")
        full = self.path.read_bytes()
        self.assertGreater(len(full), len(prev))
        for size in range(len(prev), len(full)):
            with self.subTest(size=size):
                self.path.write_bytes(full[:size])
                with server(*self.args) as (port, _), Client(port) as client:
                    self.assertEqual(client.command("GET", "k"), b"before")
                    self.assertEqual(self.path.read_bytes(), prev)
                    self.assertEqual(client.command("SET", "k", "resumed"), b"OK")
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.command("GET", "k"), b"resumed")

    def test_complete_corruption_fails_closed(self):
        with server(*self.create) as (port, _), Client(port) as client:
            self.assertEqual(client.command("SET", "key", "value"), b"OK")
        full = self.path.read_bytes()
        for i in range(len(full)):
            with self.subTest(offset=i):
                damaged = bytearray(full)
                damaged[i] ^= 0x01
                self.path.write_bytes(damaged)
                self.refuse()
                self.assertEqual(self.path.read_bytes(), damaged)

    def test_record_reordering_is_not_a_torn_append(self):
        with server(*self.create) as (port, _), Client(port) as client:
            before = self.path.read_bytes()
            self.assertEqual(client.command("SET", "k", "one"), b"OK")
            middle = self.path.read_bytes()
            self.assertEqual(client.command("SET", "k", "two"), b"OK")
        full = self.path.read_bytes()
        self.path.write_bytes(before + full[len(middle):] + middle[len(before):])
        self.refuse()

    def test_restart_needs_the_original_log(self):
        self.refuse()
        self.assertFalse(self.path.exists())
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "saved"), b"OK")
        original = self.path.read_bytes()
        self.refuse("--init")
        self.assertEqual(self.path.read_bytes(), original)
        for size in (0, 1, 15):
            self.path.write_bytes(original[:size])
            self.refuse()
            self.refuse("--init")
            self.assertEqual(self.path.read_bytes(), original[:size])
        self.path.write_bytes(original)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), b"saved")

    def test_lock_and_symlink(self):
        with server(*self.create) as (port, _), Client(port) as client:
            self.refuse()
            self.assertEqual(client.command("PING"), b"PONG")
        real = self.path.with_suffix(".real")
        self.path.rename(real)
        self.path.symlink_to(real)
        self.refuse()

    def test_joint_short_write_releases_no_replies(self):
        port = port_number()
        argv = [SERVER, "--port", str(port), *self.create]
        with running(argv, port, preexec_fn=cap_file_size) as proc, ExitStack() as stack:
            peers = [stack.enter_context(Client(port)) for _ in range(8)]
            for c in peers:
                self.assertEqual(c.command("PING"), b"PONG")
            # Queue one failing batch while the owner is stopped. A staged
            # value must never reach the socket, even via another connection.
            proc.send_signal(signal.SIGSTOP)
            _, status = os.waitpid(proc.pid, os.WUNTRACED)
            self.assertTrue(os.WIFSTOPPED(status))
            for i, c in enumerate(peers):
                c.sock.sendall(frame("SET", "shared", i) + frame("GET", "shared"))
            proc.send_signal(signal.SIGCONT)
            self.assertGreater(proc.wait(timeout=3), 0)
            for c in peers:
                try:
                    self.assertEqual(c.file.read(1), b"")
                except ConnectionResetError:
                    pass  # kernel discarded unread input when the owner exited
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", "shared"))

    def test_kill_with_concurrent_pipelines(self):
        streams, count = 8, 256
        keys = [[f"key:{i}:{j}" for j in range(count)] for i in range(streams)]
        values = [bytes([i]) * 256 for i in range(streams)]
        with server(*self.create) as (port, proc), ExitStack() as stack:
            peers = [stack.enter_context(Client(port)) for _ in range(streams)]
            for c, names, v in zip(peers, keys, values):
                c.sock.sendall(b"".join(frame("set", k, v) for k in names))
            # Know a nonempty prefix on every connection, kill without
            # draining the rest, then count all replies that made it out.
            observed = []
            for c in peers:
                self.assertEqual(reply(c.file), b"OK")
                observed.append(1)
            proc.kill()
            proc.wait(timeout=3)
            for i, c in enumerate(peers):
                try:
                    while observed[i] < count:
                        self.assertEqual(reply(c.file), b"OK")
                        observed[i] += 1
                except (EOFError, ConnectionResetError):
                    pass
        with server(*self.args) as (port, _), Client(port) as c:
            for names, v, acknowledged in zip(keys, values, observed):
                results = c.pipeline([("GET", k) for k in names])
                survived = results.count(v)
                self.assertGreaterEqual(survived, acknowledged)
                self.assertEqual(results, [v] * survived + [None] * (count - survived))

    def test_short_write_no_acknowledgement(self):
        port = port_number()
        argv = [SERVER, "--port", str(port), *self.create]
        with running(argv, port, preexec_fn=cap_file_size) as proc, Client(port) as c:
            c.sock.sendall(frame("SET", "k", "uncommitted") + frame("GET", "k"))
            self.assertEqual(c.file.read(1), b"")
            self.assertGreater(proc.wait(timeout=3), 0)
        self.assertEqual(self.path.stat().st_size, 32)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", "k"))
            self.assertEqual(c.command("SET", "k", "new"), b"OK")
