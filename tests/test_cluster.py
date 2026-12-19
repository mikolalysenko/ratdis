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

from wire import Client, Error, SERVER, redis, running, server

CLI = os.environ.get("REDIS_CLI") or shutil.which("redis-cli")
REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")


def free_range(n, minimum=2048):
    # Client sockets opened during startup must not take a port meant
    # for a later owner. Stay below Linux's ephemeral source port range.
    low = int(Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()[0])
    for _ in range(100):
        base = minimum + secrets.randbelow(low - n - minimum)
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
        for count in (2, 3, 4, 7, 8, 16, 32, 64, 65, 128, 255, 256, 257, 4097, 16383, 16384):
            base = free_range(1)
            with server("--cluster", str(base), str(count), port=base), Client(base) as c:
                rows = c.command("CLUSTER", "SLOTS")
                self.assertEqual(len(rows), count)
                next_slot = 0
                widths = []
                for i, (lo, hi, node) in enumerate(rows):
                    self.assertEqual(lo, next_slot)
                    self.assertLessEqual(lo, hi)
                    self.assertEqual(lo * count // 16384, i)
                    self.assertEqual(hi * count // 16384, i)
                    next_slot = hi + 1
                    widths.append(next_slot - lo)
                    self.assertEqual(node[:2], [b"127.0.0.1", base + i])
                    self.assertEqual(node[2], f"{base + i:040x}".encode())
                self.assertEqual(next_slot, 16384)
                self.assertLessEqual(max(widths) - min(widths), 1)
                if 16384 % count == 0:
                    self.assertEqual(widths, [16384 // count] * count)
                for start in range(0, 16384, 256):
                    queries = [("GET", keys[s]) for s in range(start, start + 256)]
                    results = c.pipeline(queries)
                    for s, r in enumerate(results, start):
                        owner = s * count // 16384
                        if owner == 0:
                            self.assertIsNone(r)
                        else:
                            self.assertIsInstance(r, Error)
                            self.assertEqual(r, moved(s, base + owner))

    @unittest.skipUnless(REDIS, "redis-server not found")
    def test_keyslot_matches_redis(self):
        # A Redis cluster node can calculate KEYSLOT before joining a cluster.
        # Assign the bus port too, so no unrelated server is contacted.
        ref = free_range(3)
        argv = [str(Path(REDIS).resolve()), "--bind", "127.0.0.1", "--port", str(ref),
                "--cluster-enabled", "yes", "--cluster-port", str(ref + 1),
                "--save", "", "--appendonly", "no"]
        # Newer releases require an explicit acknowledgement for a
        # plaintext test bus. Keep both sockets private to loopback.
        with redis(REDIS) as port, Client(port) as probe:
            if probe.command("CONFIG", "GET", "cluster-bus-port-protected-mode"):
                argv += ["--cluster-bus-port-protected-mode", "no"]
        keys = slot_keys() + [b"", b"{}", b"{}a{foo}", b"{part", b"{foo}{bar}", b"{{a}}",
                              b"prefix{\x00\xff}suffix", b"x" * 512, b"{" + b"x" * 510 + b"}"]
        with tempfile.TemporaryDirectory() as d, running(argv, ref, cwd=d), Client(ref) as reference, \
                server("--cluster", str(ref + 2), "16384", port=ref + 2), Client(ref + 2) as c:
            for start in range(0, len(keys), 256):
                bank = keys[start:start + 256]
                commands = [("CLUSTER", "KEYSLOT", k) for k in bank]
                expected = reference.pipeline(commands)
                self.assertEqual(expected, [slot(k) for k in bank])
                self.assertEqual(c.pipeline(commands), expected)

    def test_large_map_pipeline_and_durable_last_owner(self):
        # Four copies exceed a 64 KiB output group. The trailing commands
        # must still run, in order, after the buffered map replies drain.
        port = free_range(1)
        count = 255
        base = port + 1 - count
        opts = ["--cluster", str(base), str(count)]
        keys = slot_keys()
        with tempfile.TemporaryDirectory() as d:
            with server(*opts, "--dir", d, "--init", port=port), Client(port) as c:
                rows = c.command("CLUSTER", "SLOTS")
                self.assertEqual(rows[-1][:2], [16320, 16383])
                self.assertEqual(rows[-1][2][1], port)
                self.assertIn(b"cluster_size:255\r\n", c.command("CLUSTER", "INFO"))
                result = c.pipeline([("CLUSTER", "SLOTS")] * 4 + [
                    ("SET", keys[16320], "first"), ("SET", keys[16383], "last"),
                    ("GET", keys[16319]), ("GET", keys[16320])])
                self.assertEqual(result, [rows] * 4 + [b"OK", b"OK", moved(16319, port - 1), b"first"])
            path = Path(d) / "ratdis.wal"
            original = path.read_bytes()
            self.assertEqual(original[:12], b"RATDIS01" + bytes((255, 254, 16, 12)))
            wrong = [SERVER, "--dir", d, "--port", str(port), "--cluster", str(base + 1), "254", "--check"]
            self.assertGreater(subprocess.run(wrong, capture_output=True, timeout=5).returncode, 0)
            self.assertEqual(path.read_bytes(), original)
            with server(*opts, "--dir", d, port=port), Client(port) as c:
                self.assertEqual(c.command("GET", keys[16320]), b"first")
                self.assertEqual(c.command("GET", keys[16383]), b"last")

    def test_maximum_port(self):
        for count in (255, 256, 257, 16384):
            with tempfile.TemporaryDirectory() as d:
                argv = [SERVER, "--dir", d, "--port", "65535", "--cluster", str(65536 - count), str(count)]
                subprocess.run([*argv, "--init-only"], check=True, timeout=5)
                subprocess.run([*argv, "--check"], check=True, timeout=5)

    def test_all_owners_and_partial_loss(self):
        for count, lost in ((16, {0, 5, 10, 15}), (7, {0, 3, 6})):
            with self.subTest(count=count):
                self.partial_loss(count, lost)

    def partial_loss(self, count, lost):
        base = free_range(count)
        banks = [[] for _ in range(count)]
        for s, key in enumerate(slot_keys()):
            banks[s * count // 16384].append(key)
        opts = ["--cluster", str(base), str(count)]
        # Even owners are durable. Losing both profiles in the same incident
        # must leave every unaffected slot available under the original map.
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

            def verify(i, cold=False):
                names = banks[i]
                with Client(base + i) as c:
                    result = c.pipeline([("GET", k) for k in names])
                self.assertEqual(result, [None] * len(names) if cold else names, i)

            for i in range(count):
                start(i, True)
            for i in range(count):
                with Client(base + i) as c:
                    names = banks[i]
                    self.assertEqual(c.pipeline([("SET", k, k) for k in names]), [b"OK"] * len(names))
            for i in lost:
                nodes[i].close()
            reachable = 0
            for i in range(count):
                if i not in lost:
                    verify(i)
                    reachable += len(banks[i])
            q, r = divmod(16384, count)
            active = count - len(lost)
            self.assertLessEqual(active * q + max(0, r - len(lost)), reachable)
            self.assertLessEqual(reachable, active * q + min(active, r))
            with Client(base + 1) as c:
                for i in lost:
                    key = banks[i][0]
                    self.assertEqual(c.command("SET", key, "wrong"), moved(slot(key), base + i))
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
                   ("--cluster", "6380", "0"), ("--cluster", "6380", "1"),
                   ("--cluster", "6380", "16385"), ("--cluster", "6380", "65536"),
                   ("--port", "65535", "--cluster", "49153", "16384"), ("--port", "65535", "--cluster", "65282", "255"),
                   ("--cluster", "6381", "4"), ("--port", "65535", "--cluster", "65535", "2")]
        for args in invalid:
            result = subprocess.run([SERVER, *args], capture_output=True, timeout=2)
            self.assertGreater(result.returncode, 0)
            self.assertIn(b"usage:", result.stderr)
