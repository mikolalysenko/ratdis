"""Election recovery must use the winning voter and its entire response."""
from contextlib import ExitStack
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest

from test_cluster import free_range
from test_journal import crc32c
from test_recovery import encode
from votes import FETCH, HEAD, INSPECT, OK, PREPARE, Voter, bootstrap, read_exact, wal
from wire import Client, SERVER


class Acquire(unittest.TestCase):
    def election(self, source, fault=None):
        # Two real voters can elect an owner without the third one. Once
        # the third reports a newer position it must be the FETCH source.
        with ExitStack() as stack:
            dirs = [Path(stack.enter_context(tempfile.TemporaryDirectory())) for _ in range(4)]
            group = bootstrap(dirs[:3])
            port = free_range(4)
            voters = [Voter(dirs[i], port + 1 + i, i, group=group) for i in range(3)]
            winner = voters[source]
            for voter in voters:
                if voter != winner:
                    stack.enter_context(voter.running())
            listener = stack.enter_context(socket.socket())
            listener.settimeout(4)
            listener.bind(("127.0.0.1", winner.port))
            listener.listen()
            argv = [SERVER, "--quorum", str(group), *(v.address() for v in voters),
                    "--port", str(port), "--dir", dirs[3]]
            owner = stack.enter_context(subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                                                         stderr=subprocess.DEVNULL))
            stack.callback(lambda: owner.kill() if owner.poll() is None else None)
            image = wal() + encode(16, 0, b"k", b"winner")
            if fault == "empty offer":
                image = wal()
            point = (4, 2, len(image))
            with listener.accept()[0] as peer:
                peer.settimeout(4)
                self.assertEqual(read_exact(peer, HEAD.size), winner.packet(INSPECT))
                peer.sendall(winner.packet(OK, 4, point))
                self.assertEqual(read_exact(peer, HEAD.size), winner.packet(PREPARE, 5))
                peer.sendall(winner.packet(OK, 5, point))
                self.assertEqual(read_exact(peer, HEAD.size), winner.packet(FETCH, 5, point))

                fields = list(HEAD.unpack(winner.packet(OK, 5, point)))
                if fault == "empty offer":
                    fields[10] = 10
                elif fault == "unknown capability":
                    fields[10] = 11
                elif fault == "short":
                    image = image[:-1]
                elif fault is not None:
                    index = {"member": 4, "status": 5, "promise": 6, "term": 7, "generation": 8,
                             "length": 9, "checksum": 11}[fault]
                    fields[index] ^= 1
                fields[-1] = crc32c(HEAD.pack(*fields)[:-4])
                peer.sendall(HEAD.pack(*fields) + image)

            mirror = dirs[3] / "ratdis.mirror"
            if fault and fault != "unknown capability":
                self.assertGreater(owner.wait(timeout=4), 0)
                self.assertFalse(mirror.exists())
                for voter in voters:
                    if voter != winner:
                        self.assertEqual(voter.ask(INSPECT)[:3], (OK, 5, (0, 0, 16)))
                return

            # The winning voter has disconnected. The other two must
            # install its exact image before the first read is released.
            deadline = time.monotonic() + 5
            while owner.poll() is None and time.monotonic() < deadline:
                try:
                    with Client(port) as client:
                        self.assertEqual(client.command("GET", "k"), b"winner")
                    break
                except ConnectionRefusedError:
                    time.sleep(.01)
            else:
                self.fail("newly elected owner did not start")
            self.assertEqual(mirror.read_bytes(), image)
            for voter in voters:
                if voter != winner:
                    self.assertEqual((voter.path / "ratdis.replica").read_bytes()[HEAD.size:], image)

    def test_each_slot_can_supply_the_only_newest_parent(self):
        for source in range(3):
            with self.subTest(source=source):
                self.election(source)

    def test_unknown_capability_falls_back_to_install(self):
        self.election(2, "unknown capability")

    def test_rejected_fetch_cannot_fall_back_to_older_majority(self):
        for fault in ("member", "status", "promise", "term", "generation", "length",
                      "checksum", "empty offer", "short"):
            with self.subTest(fault=fault):
                self.election(2, fault)
