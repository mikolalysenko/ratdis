"""Binary identities and ordered, bounded output at large shard counts."""
from contextlib import ExitStack
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

from test_cluster import free_range, slot_keys
from votes import wal
from wire import Client, SERVER, frame, reply, server


def resident_kib(process):
    for line in Path(f"/proc/{process.pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    raise RuntimeError("server exited")


class Wide(unittest.TestCase):
    def test_journal_binds_high_bytes(self):
        keys = slot_keys()
        for count, index in [(256, 255), (257, 256), (16384, 16383)]:
            port = free_range(1, minimum=max(2048, index + 1))
            opts = ["--cluster", str(port - index), str(count)]
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "ratdis.wal"
                with server(*opts, "--dir", directory, "--init", port=port), Client(port) as c:
                    self.assertEqual(c.command("SET", keys[-1], "wide"), b"OK")
                original = path.read_bytes()
                self.assertEqual(original[:16], wal(count, index))
                check = [SERVER, "--dir", directory, "--port", str(port), "--check"]
                if count == 257:
                    for wrong_count, wrong_index in [(257, 0), (513, 256), (1, 0)]:
                        wrong = [] if wrong_count == 1 else [
                            "--cluster", str(port - wrong_index), str(wrong_count)]
                        result = subprocess.run([*check, *wrong], capture_output=True, timeout=5)
                        self.assertGreater(result.returncode, 0)
                        self.assertEqual(path.read_bytes(), original)
                subprocess.run([*check, *opts], check=True, timeout=5)
                with server(*opts, "--dir", directory, port=port), Client(port) as c:
                    self.assertEqual(c.command("GET", keys[-1]), b"wide")

    def test_many_hosts_and_pipeline(self):
        # Split the host list below Linux's single-argument byte limit.
        port = free_range(1)
        hosts = [f"127.100.{i // 256}.{i % 256}" for i in range(16384)]
        hosts[0] = "127.0.0.1"
        options = ["--cluster", str(port), "16384"]
        for start in range(0, len(hosts), 4096):
            options.extend(["--advertise", ",".join(hosts[start:start + 4096])])
        wire = bytearray(b"*16384\r\n")
        for i, host in enumerate(hosts):
            wire.extend(b"*3\r\n:%d\r\n:%d\r\n*3\r\n$%d\r\n%s\r\n:%d\r\n$40\r\n%040x\r\n"
                        % (i, i, len(host), host.encode(), port + i, port + i))
        keys = slot_keys()
        with tempfile.TemporaryDirectory() as directory:
            with server(*options, "--dir", directory, "--init", port=port), Client(port) as c:
                echo = b"\x00\xff" * 2048
                c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                c.sock.sendall(frame("ECHO", echo) + frame("SET", keys[0], "first") +
                               frame("CLUSTER", "SLOTS") + frame("cLuStEr", "sLoTs") +
                               frame("GET", keys[0]) + frame("SET", keys[0], "last") +
                               frame("GET", keys[-1]) + frame("PING") + frame("QUIT") +
                               frame("SET", keys[0], "must not run"))
                self.assertEqual(reply(c.file), echo)
                self.assertEqual(reply(c.file), b"OK")
                for _ in range(2):
                    self.assertTrue(c.file.read(len(wire)) == wire, "wrong discovery bytes")
                self.assertEqual(reply(c.file), b"first")
                self.assertEqual(reply(c.file), b"OK")
                self.assertEqual(reply(c.file), f"MOVED 16383 {hosts[-1]}:{port+16383}".encode())
                self.assertEqual(reply(c.file), b"PONG")
                self.assertEqual(reply(c.file), b"OK")
                self.assertEqual(c.file.read(1), b"")
            with server(*options, "--dir", directory, port=port), Client(port) as c:
                self.assertEqual(c.command("GET", keys[0]), b"last")

    def test_stalled_readers_share_map(self):
        port = free_range(1)
        key = slot_keys()[0]
        with server("--cluster", str(port), "16384", port=port) as (_, process), ExitStack() as stack:
            normal = stack.enter_context(Client(port))
            before = resident_kib(process)
            # Almost 100 MiB of logical replies per stalled reader. Each
            # still has a write in the input buffer after all those maps.
            requests = frame("PING") + frame("CLUSTER", "SLOTS") * 64 + frame("SET", key, "late")
            for _ in range(12):
                sock = stack.enter_context(socket.socket())
                sock.settimeout(5)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
                sock.connect(("127.0.0.1", port))
                sock.sendall(requests)
                reader = stack.enter_context(sock.makefile("rb"))
                self.assertEqual(reader.read(7), b"+PONG\r\n")
            self.assertEqual(normal.command("PING"), b"PONG")
            self.assertIsNone(normal.command("GET", key))
            self.assertEqual(normal.command("SET", key, "now"), b"OK")
            self.assertEqual(normal.command("GET", key), b"now")
            # 12 retained maps would add more than 17 MiB. Allow ample
            # room for ordinary per-socket buffers and allocator noise.
            self.assertLess(resident_kib(process) - before, 8 * 1024)
