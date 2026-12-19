"""All 2,064,384 owner/slot combinations at the six supported cluster widths."""
from contextlib import ExitStack
import unittest

from test_cluster import free_range, moved, slot_keys
from wire import Client, server


class CompleteMap(unittest.TestCase):
    def test_every_owner(self):
        keys = slot_keys()
        for count in (2, 4, 8, 16, 32, 64):
            with ExitStack() as pool:
                base = free_range(count)
                width = 16384 // count
                peers = []
                for i in range(count):
                    pool.enter_context(server("--cluster", str(base), str(count), port=base+i))
                    peers.append(pool.enter_context(Client(base+i)))
                slots = peers[0].command("CLUSTER", "SLOTS")
                row = [moved(s, base + s // width) for s in range(16384)]
                for i, peer in enumerate(peers):
                    self.assertEqual(peer.command("CLUSTER", "SLOTS"), slots)
                    lo, hi = i * width, (i+1) * width
                    self.assertEqual(peer.pipeline([("SET", k, k) for k in keys[lo:hi]]),
                                     [b"OK"] * width)
                for i, peer in enumerate(peers):
                    lo, hi = i * width, (i+1) * width
                    want = row[:lo] + keys[lo:hi] + row[hi:]
                    for start in range(0, 16384, 512):
                        bank = keys[start:start+512]
                        self.assertEqual(peer.pipeline([("GET", k) for k in bank]),
                                         want[start:start+len(bank)])
                print(f"{count} active owners, {count * 16384:,} verified GETs", flush=True)


if __name__ == "__main__":
    unittest.main()
