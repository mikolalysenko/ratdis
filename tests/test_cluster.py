import binascii
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile
import unittest

from wire import Client, Error, SERVER, server

CLI = os.environ.get("REDIS_CLI") or shutil.which("redis-cli")


def free_range(n):
    # Client sockets opened during startup must not take a port meant
    # for a later owner. Stay below Linux's ephemeral source port range.
    low = int(Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()[0])
    for _ in range(100):
        base = 2048 + secrets.randbelow(low - n - 2048)
        try:
            with ExitStack() as sockets:
                for port in range(base, base + n):
                    sock = sockets.enter_context(socket.socket())
                    sock.bind(("127.0.0.1", port))
                return base
        except OSError:
            pass
    raise RuntimeError("unable to find consecutive free ports")


def slot(key):
    before, brace, tail = key.partition(b"{")
    tag, end, suffix = tail.partition(b"}")
    hashed = tag if brace and tag and end else key
    return binascii.crc_hqx(hashed, 0) & 16383


def moved(s, port):
    return b"MOVED %d 127.0.0.1:%d" % (s, port)


def slot_keys():
    keys = {}
    for i in range(65536):
        k = i.to_bytes(2, "big")
        keys[slot(k)] = k
    return [keys[i] for i in range(16384)]


class Cluster(unittest.TestCase):
    def test_every_slot_and_topology(self):
        keys = slot_keys()
        for count in (2, 4, 8, 16, 32, 64):
            base = free_range(count)
            width = 16384 // count
            with server("--cluster", str(base), str(count), port=base), Client(base) as c:
                rows = c.command("CLUSTER", "SLOTS")
                self.assertEqual(len(rows), count)
                for i, (lo, hi, node) in enumerate(rows):
                    self.assertEqual((lo, hi), (i * width, (i + 1) * width - 1))
                    self.assertEqual(node[:2], [b"127.0.0.1", base + i])
                    self.assertEqual(node[2], f"{base + i:040x}".encode())
                for start in range(0, 16384, 256):
                    queries = [("GET", keys[s]) for s in range(start, start + 256)]
                    results = c.pipeline(queries)
                    for s, r in enumerate(results, start):
                        if s < width:
                            self.assertIsNone(r)
                        else:
                            self.assertIsInstance(r, Error)
                            self.assertEqual(r, moved(s, base + s // width))

    def test_all_owners_and_partial_loss(self):
        count, width = 16, 1024
        base = free_range(count)
        keys = slot_keys()
        opts = ["--cluster", str(base), str(count)]
        # Even owners are durable. Losing both profiles in the same incident
        # must leave every unaffected slot available under the original map.
        lost = {0, 5, 10, 15}
        with ExitStack() as pool:
            nodes = {}
            disks = {i: pool.enter_context(tempfile.TemporaryDirectory())
                     for i in range(0, count, 2)}

            def start(i, initialize):
                extra = []
                if i in disks:
                    extra = ["--dir", disks[i]] + (["--init"] if initialize else [])
                nodes[i] = pool.enter_context(ExitStack())
                nodes[i].enter_context(server(*opts, *extra, port=base + i))

            def bank(i):
                return keys[i * width:(i + 1) * width]

            def verify(i, cold=False):
                names = bank(i)
                with Client(base + i) as c:
                    result = c.pipeline([("GET", k) for k in names])
                self.assertEqual(result, [None] * width if cold else names, i)

            for i in range(count):
                start(i, True)
            for i in range(count):
                with Client(base + i) as c:
                    self.assertEqual(c.pipeline([("SET", k, k) for k in bank(i)]), [b"OK"] * width)
            for i in lost:
                nodes[i].close()
            for i in range(count):
                if i not in lost:
                    verify(i)
            with Client(base + 1) as c:
                for i in lost:
                    self.assertEqual(c.command("SET", keys[i * width], "wrong"),
                                     moved(i * width, base + i))
            for i in lost:
                start(i, False)
            for i in range(count):
                verify(i, cold=i in lost and i not in disks)

    def test_tags_redirects_and_redis_cli(self):
        base = free_range(2)
        opts = ["--cluster", str(base), "2"]
        with server(*opts, port=base), server(*opts, port=base + 1):
            with Client(base) as a, Client(base + 1) as b:
                for key in [b"{foo}", b"a{foo}b", b"{}a{foo}", b"extra{", b"{{abc}}", b"\0", b""]:
                    s = slot(key)
                    own, other = (a, b) if s < 8192 else (b, a)
                    target = moved(s, base + s // 8192)
                    self.assertEqual(other.command("set", key, "wrong"), target)
                    self.assertIsNone(own.command("get", key))
                    self.assertEqual(own.command("set", key, key), b"OK")
                    self.assertEqual(other.command("del", key), target)
                    self.assertEqual(own.command("get", key), key)
                if CLI:
                    result = subprocess.check_output([CLI, "-c", "-p", str(base), "SET", "foo", "routed"])
                    self.assertEqual(result, b"OK\n")
                    self.assertEqual(b.command("get", "foo"), b"routed")

    def test_owner_loss_durable_restart_and_wrong_map(self):
        base = free_range(2)
        opts = ["--cluster", str(base), "2"]
        with tempfile.TemporaryDirectory() as directory, server(*opts, port=base), Client(base) as a:
            self.assertEqual(a.command("SET", "bar", "healthy"), b"OK")
            with server(*opts, "--dir", directory, "--init", port=base + 1), Client(base + 1) as b:
                self.assertEqual(b.command("SET", "foo", "survives"), b"OK")
                journal = Path(directory) / "ratdis.wal"
                saved = journal.read_bytes()
                self.assertEqual(b.command("DEL", "bar"), moved(slot(b"bar"), base))
                self.assertEqual(journal.read_bytes(), saved)
            self.assertEqual(a.command("GET", "bar"), b"healthy")
            self.assertEqual(a.command("SET", "foo", "misplaced"), moved(slot(b"foo"), base + 1))
            with self.assertRaises(OSError):
                with Client(base + 1):
                    self.fail("the stopped shard still accepts connections")
            for flags in [[], ["--cluster", str(base + 1), "2"], ["--cluster", str(base), "4"]]:
                argv = [SERVER, "--dir", directory, "--port", str(base + 1), *flags]
                result = subprocess.run(argv, capture_output=True, timeout=2)
                self.assertGreater(result.returncode, 0)
                self.assertEqual(journal.read_bytes(), saved)
            with server(*opts, "--dir", directory, port=base + 1), Client(base + 1) as b:
                self.assertEqual(b.command("GET", "foo"), b"survives")
                self.assertEqual(a.command("GET", "bar"), b"healthy")

    def test_volatile_restart_is_cold(self):
        base = free_range(2)
        opts = ["--cluster", str(base), "2"]
        with server(*opts, port=base), Client(base) as a:
            self.assertEqual(a.command("SET", "bar", "kept"), b"OK")
            with server(*opts, port=base + 1), Client(base + 1) as b:
                self.assertEqual(b.command("SET", "foo", "lost"), b"OK")
            self.assertEqual(a.command("GET", "foo"), moved(slot(b"foo"), base + 1))
            with server(*opts, port=base + 1), Client(base + 1) as b:
                self.assertIsNone(b.command("GET", "foo"))
                self.assertEqual(a.command("GET", "bar"), b"kept")

    def test_invalid_configurations(self):
        invalid = [("--port", "0"), ("--port", "65536"), ("--dir",), ("--init",), ("--init", "--init"),
                   ("--port", "7777", "--port", "7777"),
                   ("--cluster", "6380", "3"), ("--cluster", "6380", "1"),
                   ("--cluster", "6381", "4"), ("--port", "65535", "--cluster", "65535", "2")]
        for args in invalid:
            result = subprocess.run([SERVER, *args], capture_output=True, timeout=2)
            self.assertGreater(result.returncode, 0)
            self.assertIn(b"usage:", result.stderr)
