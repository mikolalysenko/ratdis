"""Elect two owners over voters that hold the exact maximum table.

Allow at least 3 GiB of scratch space and 2 GiB of RAM. Use a private,
disposable directory. Reports peak resident memory and election times.
"""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import socket
import tempfile
import time
import unittest

from full_table import CEILING, CHUNK, COUNT, WIDTH, populate, value
from test_cluster import free_range
from votes import HEAD, INSPECT, INSTALL, OK, PREPARE, Voter, bootstrap
from wire import Client, server


def peak(proc):
    for line in Path(f"/proc/{proc.pid}/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1])
    raise AssertionError("Linux process peak RSS missing")


class FullGroup(unittest.TestCase):
    def fill(self, directory, keys):
        # A standalone owner writes one clock record and every cell once.
        with server("--dir", directory, "--compact-at-mib", "0", "--init") as (port, _), \
                Client(port) as client:
            client.sock.settimeout(60)
            self.assertEqual(client.command("SET", keys[0], value(0), "EX", 86400), b"OK")
            for lo in range(1, COUNT, CHUNK):
                batch = [("SET", keys[i], value(i)) for i in range(lo, min(COUNT, lo + CHUNK))]
                self.assertEqual(client.pipeline(batch), [b"OK"] * len(batch))
        path = Path(directory) / "ratdis.wal"
        self.assertEqual(path.stat().st_size, CEILING)
        return path

    def upload(self, voter, path):
        point = (1, 0, CEILING)
        with voter.running() as proc:
            self.assertEqual(voter.ask(PREPARE, 1)[:2], (OK, 1))
            with socket.create_connection(("127.0.0.1", voter.port), timeout=150) as stream:
                stream.sendall(voter.packet(INSTALL, 1, point))
                with path.open("rb") as source:
                    self.assertEqual(stream.sendfile(source), CEILING)
                raw = stream.recv(HEAD.size, socket.MSG_WAITALL)
                self.assertEqual(raw, voter.packet(OK, 1, point))
            self.assertEqual(voter.ask(INSPECT)[2], point)
            return peak(proc)

    def verify(self, client, keys, last):
        for lo in range(0, COUNT, CHUNK):
            got = client.pipeline([("GET", key) for key in keys[lo:lo + CHUNK]])
            for i, payload in enumerate(got, lo):
                self.assertEqual(payload, value(last if i == COUNT - 1 else i), i)

    def test_maximum_election(self):
        keys = populate()
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            source = Path(directory) / "source"
            source.mkdir(mode=0o700)
            path = self.fill(source, keys)
            paths = [Path(directory) / f"member{i}" for i in range(3)]
            for candidate in paths:
                candidate.mkdir(mode=0o700)
            group = bootstrap(paths)
            port = free_range(4)
            members = [Voter(d, port + i + 1, i, group=group) for i, d in enumerate(paths)]
            opts = ["--quorum", str(group), *(v.address() for v in members)]
            # Two voters accept the same snapshot. The first election also
            # has to fill an empty third member. The second runs after one
            # voter missed a write, so only the other can supply it.
            resident = [self.upload(v, path) for v in members[:2]]
            path.unlink()
            last = COUNT - 1
            for term, indices in ((2, (0, 1, 2)), (3, (0, 2))):
                owner = Path(directory) / f"owner{term}"
                owner.mkdir(mode=0o700)
                with ExitStack() as stack:
                    procs = {i: stack.enter_context(members[i].running(startup_timeout=150))
                             for i in indices}
                    before = time.monotonic()
                    _, process = stack.enter_context(
                        server(*opts, "--dir", owner, port=port, startup_timeout=480))
                    ready = time.monotonic()
                    size = CEILING + (term - 2) * WIDTH
                    self.assertEqual([members[i].ask(INSPECT)[2] for i in indices],
                                     [(term, 0, size)] * len(indices))
                    with Client(port) as client:
                        client.sock.settimeout(60)
                        self.verify(client, keys, last)
                        resident.extend(peak(p) for p in procs.values())
                        print(json.dumps({"term": term, "members": indices, "bytes": size,
                                          "owner_kib": peak(process), "peak_voter_kib": max(resident),
                                          "election_s": round(ready - before, 3),
                                          "verify_s": round(time.monotonic() - ready, 3)}), flush=True)
                        if term == 2:
                            procs[0].kill()
                            procs[0].wait(timeout=10)
                            last = COUNT + 1
                            self.assertEqual(client.command("SET", keys[-1], value(last)), b"OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scratch", type=Path)
    FullGroup.scratch = parser.parse_args().scratch
    unittest.main(argv=["full_group.py"])
