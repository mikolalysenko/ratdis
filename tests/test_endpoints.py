"""Use separate addresses in an isolated Linux loopback range."""
from contextlib import ExitStack
import socket
import unittest

from test_cluster import free_range
from test_release import cli
from wire import Client, server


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

    def test_rejects_unusable_or_ambiguous_maps(self):
        cluster = ["--cluster", "6380", "2"]
        for opts in [("--port", "+6380"), ("--bind", "0.0.0.0"), ("--bind", "8.8.8.8"),
                     ("--bind", "localhost"), ("--bind", "127.0.0.2", *cluster),
                     ("--advertise", "127.0.0.1"), (*cluster, "--advertise", "127.0.0.1"),
                     (*cluster, "--advertise", "127.0.0.1,"),
                     (*cluster, "--advertise", "192.168.2.2,8.8.8.8"),
                     (*cluster, "--advertise", "127.0.0.1,127.0.0.2,127.0.0.3")]:
            with self.subTest(opts=opts):
                result = cli(*opts)
                self.assertGreater(result.returncode, 0, result)
                self.assertIn(b"usage:", result.stderr)
