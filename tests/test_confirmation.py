"""Make the second of two live voters return an invalid APPEND receipt."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import socket
import tempfile
from threading import Event
import unittest

from test_cluster import free_range
from test_journal import crc32c
from votes import Voter, bootstrap, HEAD, INSPECT, PREPARE, FETCH, INSTALL, APPEND, OK, wal
from wire import Client, frame, server


class Confirmation(unittest.TestCase):
    def reply_once(self, listener, voter, fault, armed):
        """Supply a second replica on loopback. Verify what the owner sent."""
        point, promise = (0, 0, 16), 0
        with listener.accept()[0] as peer, peer.makefile("rb") as src:
            peer.settimeout(4)
            while True:
                header = src.read(HEAD.size)
                fields = HEAD.unpack(header)
                self.assertEqual(fields[:5], voter.identity())
                self.assertEqual(crc32c(header[:-4]), fields[-1])
                op, term, *rest = fields[5:]
                parent = tuple(rest[:3])
                if op == INSPECT:
                    pass
                elif op == PREPARE:
                    self.assertGreater(term, promise)
                    promise = term
                elif op == FETCH:
                    self.assertEqual(parent, point)
                    peer.sendall(voter.packet(OK, promise, point) + wal())
                    continue
                elif op == INSTALL:
                    self.assertEqual(src.read(parent[2]), wal())
                    point = parent
                else:
                    self.assertEqual(op, APPEND)
                    self.assertEqual((term, parent), (promise, point))
                    size, checksum = rest[3:5]
                    body = src.read(size)
                    self.assertEqual((len(body), crc32c(body)), (size, checksum))
                    point = (*point[:2], point[2] + size)
                    if armed.is_set() and (size or fault == "read"):
                        data = list(HEAD.unpack(voter.packet(OK, promise, point)))
                        if fault == "cut":
                            peer.sendall(HEAD.pack(*data)[:-1])
                        else:
                            # Mutate just one field, then recalculate the checksum.
                            index = {"member": 4, "op": 5, "promise": 6, "term": 7, "gen": 8,
                                     "bytes": 9, "size": 10, "checksum": 11, "read": 8}[fault]
                            data[index] ^= 1
                            data[-1] = crc32c(HEAD.pack(*data)[:-4])
                            peer.sendall(HEAD.pack(*data))
                        return size
                peer.sendall(voter.packet(OK, promise, point))

    def exercise(self, fault):
        with ExitStack() as stack:
            dirs = [Path(stack.enter_context(tempfile.TemporaryDirectory())) for _ in range(4)]
            group = bootstrap(dirs[:3])
            port = free_range(4)
            voters = [Voter(dirs[i], port+i+1, i, group=group) for i in range(3)]
            stack.enter_context(voters[0].running())
            listener = stack.enter_context(socket.socket())
            listener.settimeout(5)
            listener.bind(("127.0.0.1", voters[1].port))
            listener.listen()
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            armed = Event()
            future = pool.submit(self.reply_once, listener, voters[1], fault, armed)
            _, owner = stack.enter_context(server("--quorum", str(group), *(v.address() for v in voters),
                                                   "--dir", dirs[3], port=port))
            c = stack.enter_context(Client(port))
            self.assertEqual(c.command("SET", "k", "before"), b"OK")
            armed.set()
            request = frame("GET", "k")
            if fault != "read":
                request = frame("SET", "k", "after") + request
            try:
                c.sock.sendall(request)
                self.assertEqual(c.file.read(1), b"")
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.assertEqual(future.result(timeout=5) == 0, fault == "read")
            self.assertGreater(owner.wait(timeout=5), 0)

    def test_one_good_reply_cannot_release_clients(self):
        for fault in ("member", "op", "promise", "term", "gen", "bytes", "size", "checksum", "cut", "read"):
            with self.subTest(fault=fault):
                self.exercise(fault)
