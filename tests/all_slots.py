"""Exercise every active owner at selected sizes and every one-byte count."""
from contextlib import ExitStack
import unittest

from test_cluster import free_range, moved, slot_keys
from wire import Client, server


class CompleteMap(unittest.TestCase):
    def test_row_boundaries(self):
        # Launch one owner at a time, so a large configured count never
        # translates into the same number of processes on a CI runner.
        keys = slot_keys()
        for count in (*range(2, 258), 511, 512, 513, 1000, 4096, 8193, 16383, 16384):
            index = count // 2
            port = free_range(1, minimum=max(2048, index + 1))
            base = port - index
            with server("--cluster", str(base), str(count), port=port), Client(port) as c:
                rows = c.command("CLUSTER", "SLOTS")
                self.assertEqual(len(rows), count)
                start = 0
                queries, answers = [], []
                for i, (lo, hi, node) in enumerate(rows):
                    self.assertEqual(start, lo)
                    self.assertLessEqual(lo, hi)
                    self.assertEqual(node[:2], [b"127.0.0.1", base + i])
                    for s in (lo, hi):
                        self.assertEqual(s * count // 16384, i)
                        queries.append(("GET", keys[s]))
                        answers.append(None if i == index else moved(s, base + i))
                    start = hi + 1
                self.assertEqual(start, 16384)
                self.assertEqual(c.pipeline(queries), answers)

    def test_every_owner(self):
        keys = slot_keys()
        for count in (2, 3, 4, 7, 8, 16, 32, 63, 64):
            with ExitStack() as pool:
                base = free_range(count)
                peers = []
                for i in range(count):
                    pool.enter_context(server("--cluster", str(base), str(count), port=base+i))
                    peers.append(pool.enter_context(Client(base+i)))
                slots = peers[0].command("CLUSTER", "SLOTS")
                row = [moved(s, base + s * count // 16384) for s in range(16384)]
                for i, peer in enumerate(peers):
                    self.assertEqual(peer.command("CLUSTER", "SLOTS"), slots)
                    lo, hi = slots[i][0], slots[i][1] + 1
                    self.assertEqual(peer.pipeline([("SET", k, k) for k in keys[lo:hi]]),
                                     [b"OK"] * (hi - lo))
                for i, peer in enumerate(peers):
                    lo, hi = slots[i][0], slots[i][1] + 1
                    want = row[:lo] + keys[lo:hi] + row[hi:]
                    for start in range(0, 16384, 512):
                        bank = keys[start:start+512]
                        self.assertEqual(peer.pipeline([("GET", k) for k in bank]),
                                         want[start:start+len(bank)])
                print(f"{count} active owners, {count * 16384:,} verified GETs", flush=True)


if __name__ == "__main__":
    unittest.main()
