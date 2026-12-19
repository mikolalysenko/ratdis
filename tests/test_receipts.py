"""Exercise sparse group replies and each peer's continuation on the wire."""
from contextlib import ExitStack
import signal
import tempfile
import unittest

from wire import Client, frame, reply, server


class Receipts(unittest.TestCase):
    def test_skips_different_lengths_full_buffers_and_disconnects(self):
        value = bytes(range(256)) * 16
        with tempfile.TemporaryDirectory() as d, server("--dir", d, "--init") as (port, proc), ExitStack() as stack:
            clients = [stack.enter_context(Client(port)) for _ in range(48)]
            for i, peer in enumerate(clients):
                self.assertEqual(peer.command("PING", str(i)), str(i).encode())
            self.assertEqual(clients[0].command("SET", "large", value), b"OK")
            for turn in range(3):
                quits = [stack.enter_context(Client(port)) for _ in range(8)]
                for peer in quits:
                    self.assertEqual(peer.command("PING"), b"PONG")
                # All sockets have been accepted. Make incomplete frames and
                # real sends ready together, then rotate the gaps between turns.
                proc.send_signal(signal.SIGSTOP)
                try:
                    for i, peer in enumerate(clients):
                        token = f"{turn}.{i}".encode()
                        kind = (i + turn) % 4
                        if kind == 0:
                            request = frame("PING", token)[:-1]
                        elif kind == 1:
                            request = frame("PING", token) + frame("GET", "large") * 20
                        elif kind == 2:
                            request = frame("PING", token * (i + 1))
                        else:
                            request = frame("SET", i, token) + frame("GET", i)
                        peer.sock.sendall(request)
                        if i % 6 == 0:
                            quits[i // 6].sock.sendall(frame("QUIT"))
                finally:
                    proc.send_signal(signal.SIGCONT)
                for i, peer in enumerate(clients):
                    token = f"{turn}.{i}".encode()
                    kind = (i + turn) % 4
                    if kind == 0:
                        peer.sock.sendall(b"\n")
                        self.assertEqual(reply(peer.file), token)
                    elif kind == 1:
                        self.assertEqual(reply(peer.file), token)
                        for _ in range(20):
                            self.assertEqual(reply(peer.file), value)
                    elif kind == 2:
                        self.assertEqual(reply(peer.file), token * (i + 1))
                    else:
                        self.assertEqual(reply(peer.file), b"OK")
                        self.assertEqual(reply(peer.file), token)
                    self.assertEqual(peer.command("PING", b"after-" + token), b"after-" + token)
                for peer in quits:
                    self.assertEqual(reply(peer.file), b"OK")
                    self.assertEqual(peer.file.read(1), b"")
