"""Keep cluster routing and voter identities consistent across a failover."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest

from test_cluster import free_range, moved, slot_keys
from votes import Voter, bootstrap
from wire import Client, server


class ShardedGroup(unittest.TestCase):
    def test_last_owner_recovers_through_voters(self):
        port = free_range(4)
        count, index = 255, 254
        paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(5)]
        group = bootstrap(paths[:3], owner=index, count=count)
        voters = [Voter(path, port + 1 + i, i, index, count, group)
                  for i, path in enumerate(paths[:3])]
        flags = ["--cluster", str(port - index), str(count), "--quorum", str(group),
                 *(v.address() for v in voters)]
        keys = slot_keys()

        # The two majorities intersect at exactly one member. The new
        # owner has no files from the first, so must replay the shared voter.
        for term in range(2):
            with ExitStack() as stack:
                for voter in voters[term:term + 2]:
                    stack.enter_context(voter.running())
                stack.enter_context(server(*flags, "--dir", paths[3 + term], port=port))
                c = stack.enter_context(Client(port))
                self.assertEqual(c.command("SET", keys[16319], "remote"), moved(16319, port - 1))
                if term == 0:
                    self.assertEqual(c.command("SET", keys[16320], "boundary"), b"OK")
                    self.assertEqual(c.command("SET", keys[-1], "last"), b"OK")
                self.assertEqual(c.command("GET", keys[16320]), b"boundary")
                self.assertEqual(c.command("GET", keys[-1]), b"last")
