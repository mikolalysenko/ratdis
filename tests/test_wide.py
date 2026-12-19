"""Binary identities and ordered, bounded output at large shard counts."""
from contextlib import ExitStack
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

from test_cluster import free_range, slot_keys
from votes import wal
from wire import Client, Error, SERVER, frame, reply, server


def slot_map(base, hosts):
    count = len(hosts)
    wire = bytearray(b"*%d\r\n" % count)
    for i, host in enumerate(hosts):
        lo = (i * 16384 + count - 1) // count
        hi = ((i + 1) * 16384 + count - 1) // count - 1
        wire.extend(b"*3\r\n:%d\r\n:%d\r\n*3\r\n$%d\r\n%s\r\n:%d\r\n$40\r\n%040x\r\n"
                    % (lo, hi, len(host), host.encode(), base + i, base + i))
    return wire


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

    def test_small_map_alone_and_in_a_pipeline(self):
        # A complete single map can use the shared bytes before the 64 KiB
        # limit. A complete or partial successor must not get stranded.
        for count in (2, 97, 176, 177, 512, 690):
            with self.subTest(count=count):
                port = free_range(1, minimum=10000)
                wire = slot_map(port, ["127.0.0.1"] * count)
                self.assertLess(len(wire), 65536)
                with server("--cluster", str(port), str(count), port=port), Client(port) as c:
                    for protocol in (2, 3):
                        c.command("HELLO", protocol)
                        query = frame("cluSTER", "sLoTs")
                        following = frame("PING", b"next\x00")
                        for cut in (0, 1, len(following) - 1, len(following)):
                            c.sock.sendall(query + following[:cut])
                            self.assertTrue(c.file.read(len(wire)) == wire, "wrong map")
                            c.sock.sendall(following[cut:])
                            self.assertEqual(reply(c.file), b"next\x00")
                        c.sock.sendall(frame("PING") + query)
                        self.assertEqual(reply(c.file), b"PONG")
                        self.assertTrue(c.file.read(len(wire)) == wire, "wrong prefixed map")
                        c.sock.sendall(frame("PING") + 4 * query + frame("PING"))
                        self.assertEqual(reply(c.file), b"PONG")
                        for _ in range(4):
                            self.assertTrue(c.file.read(len(wire)) == wire, "wrong map")
                        self.assertEqual(reply(c.file), b"PONG")

    def test_final_map_at_sharing_threshold(self):
        key = slot_keys()[0]
        for size in (16383, 16384, 16385):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                base = free_range(1, minimum=10000)
                hosts = ["127.0.0.1"] * 176
                # Each 15-byte host adds six address bytes and one digit
                # to its bulk length. Vary the last host by one byte.
                hosts[1:11] = ["127.100.100.100"] * 10
                hosts[11] = {16383: "127.0.0.100", 16384: "127.0.10.100", 16385: "127.0.100.100"}[size]
                wire = slot_map(base, hosts)
                self.assertEqual(len(wire), size)
                args = ("--cluster", str(base), "176", "--advertise", ",".join(hosts),
                        "--dir", directory)
                with server(*args, "--init", port=base), Client(base) as c:
                    for tail in (b"", b"*"):
                        c.sock.sendall(frame("SET", key, tail) + frame("CLUSTER", "SLOTS") + tail)
                        self.assertEqual(reply(c.file), b"OK")
                        self.assertTrue(c.file.read(size) == wire, "incorrect bytes at threshold")
                        c.sock.sendall(frame("GET", key)[len(tail):])
                        self.assertEqual(reply(c.file), tail)
                with server(*args, port=base), Client(base) as c:
                    self.assertEqual(c.command("GET", key), b"*")

    def test_exact_output_boundary(self):
        # A four-digit ECHO payload gives nine bytes of bulk framing.
        # Check the switch from copied to shared bytes and the resumption
        # of unread commands when the final byte lands exactly at 64 KiB.
        base = free_range(1, minimum=10000)
        wire = slot_map(base, ["127.0.0.1"] * 690)
        with server("--cluster", str(base), "690", port=base), Client(base) as c:
            for size in (65535, 65536, 65537):
                body = b"x" * (size - len(wire) - 9)
                prefix = b"$%d\r\n" % len(body) + body + b"\r\n"
                self.assertEqual(len(prefix) + len(wire), size)
                c.sock.sendall(frame("ECHO", body) + frame("CLUSTER", "SLOTS") + frame("PING"))
                self.assertTrue(c.file.read(size) == prefix + wire, size)
                self.assertEqual(reply(c.file), b"PONG")

    def test_many_hosts_and_pipeline(self):
        # Split the host list below Linux's single-argument byte limit.
        port = free_range(1, minimum=10000)
        # Exercise full 15-byte addresses with five-digit ports.
        hosts = [f"127.100.{100 + i // 128}.{100 + i % 128}" for i in range(16384)]
        hosts[0] = "127.0.0.1"
        options = ["--cluster", str(port), "16384"]
        for start in range(0, len(hosts), 4096):
            options.extend(["--advertise", ",".join(hosts[start:start + 4096])])
        wire = slot_map(port, hosts)
        self.assertLessEqual(len(wire), 8 + 101 * len(hosts))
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
                # Every cached MOVED endpoint must use the same full-width
                # address and port seen in the corresponding discovery row.
                for start in range(1, len(keys), 256):
                    got = c.pipeline([("GET", k) for k in keys[start:start + 256]])
                    for i, answer in enumerate(got, start):
                        self.assertIsInstance(answer, Error)
                        self.assertEqual(answer, f"MOVED {i} {hosts[i]}:{port + i}".encode())

    def test_stalled_readers_share_map(self):
        port = free_range(1)
        key = slot_keys()[0]
        with server("--cluster", str(port), "16384", "--max-clients", "300",
                    port=port) as (_, process), ExitStack() as stack:
            # Map sends must go to high numbered tokens even when a live
            # socket has the same low byte. Establish the low tokens first.
            keepers = []
            for _ in range(256):
                c = stack.enter_context(Client(port))
                self.assertEqual(c.command("PING"), b"PONG")
                keepers.append(c)
            normal = keepers[0]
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
            for i, c in enumerate(keepers[:12]):
                self.assertEqual(c.command("ECHO", i), str(i).encode())
            self.assertIsNone(normal.command("GET", key))
            self.assertEqual(normal.command("SET", key, "now"), b"OK")
            self.assertEqual(normal.command("GET", key), b"now")
            # 12 retained maps would add more than 17 MiB. Allow ample
            # room for ordinary per-socket buffers and allocator noise.
            self.assertLess(resident_kib(process) - before, 8 * 1024)
