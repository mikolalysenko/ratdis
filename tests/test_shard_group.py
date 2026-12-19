"""Keep cluster routing and voter identities consistent across a failover."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_cluster import free_range, moved, slot_keys
from votes import INSPECT, PREPARE, Voter, bootstrap, wal
from wire import Client, SERVER, server


class ShardedGroup(unittest.TestCase):
    def test_reject_out_of_range_identities_before_creation(self):
        paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(3)]
        for index, count in [(0, 0), (1, 1), (256, 256), (16384, 16384),
                             (0, 16385), (0, 65536), (65536, 257)]:
            with self.subTest(index=index, count=count):
                status = subprocess.run([SERVER, "--new-group", str(index), str(count), *paths],
                                        capture_output=True, timeout=5)
                self.assertGreater(status.returncode, 0)
                for path in paths:
                    self.assertEqual(list(path.iterdir()), [])

    def test_last_owner_recovers_through_voters(self):
        for count in (255, 256, 257, 16384):
            with self.subTest(count=count):
                self.check_group(count)

    def check_group(self, count):
        port = free_range(4, minimum=max(2048, count))
        index = count - 1
        start = 16384 - 16384 // count
        paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(5)]
        group = bootstrap(paths[:3], owner=index, count=count)
        voters = [Voter(path, port + 1 + i, i, index, count, group)
                  for i, path in enumerate(paths[:3])]
        flags = ["--cluster", str(port - index), str(count), "--quorum", str(group),
                 *(v.address() for v in voters)]
        keys = slot_keys()

        path = paths[0] / "ratdis.replica"
        saved = path.read_bytes()
        self.assertEqual(saved[60:76], wal(count, index))
        if count == 257:
            # Equal low bytes with either one of the high bytes changed.
            mismatched = [replace(voters[0], owner=0), replace(voters[0], count=513)]
            for wrong in mismatched:
                result = subprocess.run([*wrong.args(), "--check"], capture_output=True, timeout=5)
                self.assertGreater(result.returncode, 0)
                self.assertEqual(path.read_bytes(), saved)
            with voters[0].running():
                for wrong in mismatched:
                    with self.assertRaises((EOFError, ConnectionError)):
                        wrong.ask(PREPARE, 1)
                self.assertEqual(voters[0].ask(INSPECT)[1], 0)

        # The two majorities intersect at exactly one member. The new
        # owner has no files from the first, so must replay the shared voter.
        for term in range(2):
            with ExitStack() as stack:
                for voter in voters[term:term + 2]:
                    stack.enter_context(voter.running())
                stack.enter_context(server(*flags, "--dir", paths[3 + term], port=port))
                c = stack.enter_context(Client(port))
                self.assertEqual(c.command("SET", keys[start - 1], "remote"), moved(start - 1, port - 1))
                if term == 0:
                    if start != 16383:
                        self.assertEqual(c.command("SET", keys[start], "boundary"), b"OK")
                    self.assertEqual(c.command("SET", keys[-1], "last"), b"OK")
                if start != 16383:
                    self.assertEqual(c.command("GET", keys[start]), b"boundary")
                self.assertEqual(c.command("GET", keys[-1]), b"last")

        if count == 257:
            # Offline reconstruction uses the same split identity. The
            # surviving majority is retired before new voters can serve.
            dest = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(4)]
            rebuilt = int(subprocess.check_output([
                SERVER, "--rebuild-group", str(group), str(index), str(count),
                "0", paths[0], "2", paths[2], *dest[:3]], timeout=5))
            self.assertNotEqual(rebuilt, group)
            for i in (0, 2):
                self.assertTrue((paths[i] / "ratdis.retired").exists())
            renewed = [replace(v, path=dest[i], group=rebuilt) for i, v in enumerate(voters)]
            flags = ["--cluster", str(port - index), str(count), "--quorum", str(rebuilt),
                     *(v.address() for v in renewed)]
            with renewed[0].running(), renewed[1].running(), \
                    server(*flags, "--dir", dest[3], port=port), Client(port) as c:
                self.assertEqual(c.command("GET", keys[start]), b"boundary")
                self.assertEqual(c.command("GET", keys[-1]), b"last")
