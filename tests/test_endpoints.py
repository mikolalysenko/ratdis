"""Use separate addresses in an isolated Linux loopback range."""
from contextlib import ExitStack
from pathlib import Path
import socket
import tempfile
import unittest

from test_cluster import free_range, slot, slot_keys
from test_release import cli
from wire import Client, Error, server


class Endpoints(unittest.TestCase):
    def test_separate_bind_and_slot_addresses(self):
        with ExitStack() as stack:
            base = free_range(2)
            hosts = ["127.0.0.2", "127.100.10.101"]
            for i, host in enumerate(hosts):
                stack.enter_context(server("--cluster", str(base), "2", "--bind", host,
                                           "--advertise", ",".join(hosts), host=host, port=base+i))
            with Client(base, hosts[0]) as a, Client(base+1, hosts[1]) as b:
                slots = a.command("CLUSTER", "SLOTS")
                self.assertEqual(slots, b.command("CLUSTER", "SLOTS"))
                for i, item in enumerate(slots):
                    self.assertEqual(item[:2], [8192 * i, 8192 * (i+1) - 1])
                    self.assertEqual(item[2][:2], [hosts[i].encode(), base+i])
                self.assertEqual(a.command("GET", "foo"), f"MOVED 12182 {hosts[1]}:{base+1}".encode())
                self.assertEqual(b.command("SET", "foo", "v"), b"OK")
                self.assertEqual(b.command("GET", "foo"), b"v")
                self.assertEqual(b.command("DEL", "bar"), f"MOVED 5061 {hosts[0]}:{base}".encode())
            for i in range(2):
                with self.assertRaises(OSError):
                    socket.create_connection(("127.0.0.1", base+i), timeout=.5).close()

    def test_advertised_addresses_match_discovery_and_redirects(self):
        # Keep the only live listener on loopback. The other addresses
        # appear on the wire, but the test never follows a redirect.
        hosts = ["127.0.0.1", "10.0.0.1", "172.16.0.1", "172.31.255.254", "192.168.255.254"]
        base = free_range(1)
        keys = slot_keys()
        args = ("--cluster", str(base), str(len(hosts)), "--advertise", ",".join(hosts[:2]),
                "--advertise", ",".join(hosts[2:]))
        with server(*args, port=base), Client(base) as c:
            rows = c.command("CLUSTER", "SLOTS")
            self.assertEqual(len(rows), len(hosts))
            for i, host in enumerate(hosts):
                self.assertEqual(rows[i][2][:2], [host.encode(), base + i])
                if i:
                    slot = (16384 * i + len(hosts) - 1) // len(hosts)
                    self.assertEqual(c.command("GET", keys[slot]), f"MOVED {slot} {host}:{base + i}".encode())

    def test_moved_retry_uses_same_row_without_touching_source_log(self):
        # Two owners share one IP. A stale client must still identify
        # each destination unambiguously and retry at most once.
        hosts = ["127.0.0.1", "127.100.200.100", "127.0.0.1"]
        n = len(hosts)
        base = free_range(n)
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            owners = []
            logs = []
            for i, host in enumerate(hosts):
                home = Path(root) / str(i)
                home.mkdir(mode=0o700)
                logs.append(home / "ratdis.wal")
                stack.enter_context(server("--cluster", str(base), str(n), "--dir", home, "--init",
                                           "--bind", host, "--advertise", hosts[0],
                                           "--advertise", ",".join(hosts[1:]), host=host, port=base + i))
                owners.append(stack.enter_context(Client(base + i, host)))

            rows = owners[0].command("CLUSTER", "SLOTS")
            self.assertEqual(len(rows), n)
            self.assertEqual(len({r[2][2] for r in rows}), n)
            for i, stale in enumerate(owners):
                for j, target in enumerate(owners):
                    if i == j:
                        continue
                    # Keep a binary hash tag while changing the key prefix.
                    keys = (b"%d{\0%d}\xff" % (i, z) for z in range(256))
                    key = next(k for k in keys if slot(k) * n // 16384 == j)
                    s = slot(key)
                    lo, hi, node = rows[j]
                    self.assertTrue(lo <= s <= hi)
                    self.assertEqual(node[:2], [hosts[j].encode(), base + j])
                    expected = b"MOVED %d %s:%d" % (s, node[0], node[1])
                    requests = [("SET", key, key, "NX"), ("GET", key), ("GETDEL", key), ("UNLINK", key)]
                    before = logs[i].read_bytes()
                    got = stale.pipeline([("CLUSTER", "KEYSLOT", key), ("CLUSTER", "SLOTS"), *requests])
                    self.assertEqual(got[:2], [s, rows])
                    for result in got[2:]:
                        self.assertIsInstance(result, Error)
                        self.assertEqual(result, expected)
                    self.assertEqual(logs[i].read_bytes(), before)
                    self.assertEqual(target.pipeline(requests), [b"OK", key, key, 0])

    def test_rejects_unusable_or_ambiguous_maps(self):
        cluster = ["--cluster", "6380", "2"]
        for opts in [("--port", "+6380"), ("--bind", "0.0.0.0"), ("--bind", "8.8.8.8"),
                     ("--bind", "localhost"), ("--bind", "127.0.0.2", *cluster),
                     ("--advertise", "127.0.0.1"), (*cluster, "--advertise", "127.0.0.1"),
                     (*cluster, "--advertise", "127.0.0.1,"),
                     (*cluster, "--advertise", "192.168.2.2,8.8.8.8"),
                     (*cluster, "--advertise", "127.0.0.1,172.15.255.255"),
                     (*cluster, "--advertise", "127.0.0.1,172.32.0.1"),
                     (*cluster, "--advertise", "127.0.0.1", "--advertise", "127.0.00.2"),
                     (*cluster, "--advertise", "127.0.0.1,127.000.0.2"),
                     (*cluster, "--advertise", "127.0.0.1,127.0.0.2 "),
                     (*cluster, "--advertise", "127.0.0.1,127.0.0.2\r\n"),
                     (*cluster, "--advertise", "127.0.0.1,127.0.0.2,127.0.0.3")]:
            with self.subTest(opts=opts):
                result = cli(*opts)
                self.assertGreater(result.returncode, 0, result)
                self.assertIn(b"usage:", result.stderr)
