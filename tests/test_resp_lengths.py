"""Exact wire boundaries for borrowed request payloads and bulk replies."""
import unittest

from wire import Client, frame, reply, server


def binary(n):
    return (bytes(range(256)) * ((n + 255) // 256))[:n]


class Lengths(unittest.TestCase):
    def setUp(self):
        self.port, _ = self.enterContext(server())
        self.client = self.enterContext(Client(self.port))

    def test_exact_bulk_headers(self):
        # A numeric decoder would accept a noncanonical reply such as $01.
        # Compare all the bytes, including the following response.
        for mode in (2, 3):
            self.client.command("HELLO", mode)
            for n in (0, 1, 9, 10, 11, 42, 99, 100, 101, 255, 511, 512, 999, 1000, 1001, 4096):
                with self.subTest(mode=mode, n=n):
                    key, value = binary(min(n, 512)), binary(n)
                    request = frame("sET", key, value) + frame("gEt", key) + frame("DeL", key)
                    expected = b"+OK\r\n$%d\r\n" % n + value + b"\r\n:1\r\n"
                    self.client.sock.sendall(request)
                    self.assertEqual(self.client.file.read(len(expected)), expected)

    def test_fragmented_multidigit_headers(self):
        key, value = b"~" * 100, binary(1000)
        body = frame("SET", key, value)
        with Client(self.port) as witness:
            for payload in (key, value):
                header = b"$%d\r\n" % len(payload)
                at = body.index(header)
                for cut in range(at + 1, at + len(header) + 1):
                    with self.subTest(cut=cut):
                        self.client.sock.sendall(frame("PING") + body[:cut])
                        self.assertEqual(reply(self.client.file), b"PONG")
                        self.assertIsNone(witness.command("GET", key))
                        self.client.sock.sendall(body[cut:] + frame("GET", key))
                        self.assertEqual(reply(self.client.file), b"OK")
                        self.assertEqual(reply(self.client.file), value)
                        self.assertEqual(witness.command("DEL", key), 1)

    def test_pipeline_switches_between_short_and_full_frames(self):
        # Exercise the shared frame with all seven slots populated, two
        # short requests, then a partial seven-argument replacement.
        key = b"slot\0\r\n"
        old, new = b"first\x00", frame("DEL", key) + b"\xff"
        prefix = frame("SET", key, old, "PX", 3600000, "GET", "NX") + frame("GET", key) + frame("PING")
        change = frame("SET", key, new, "XX", "GET", "PX", 3600000)
        suffix = frame("GET", key) + frame("SET", key, b"") + frame("DEL", key)
        with Client(self.port) as witness:
            for cut in range(1, len(change)):
                with self.subTest(cut=cut):
                    self.client.sock.sendall(prefix + change[:cut])
                    self.assertEqual([reply(self.client.file) for _ in range(3)], [None, old, b"PONG"])
                    self.assertEqual(witness.command("GET", key), old)
                    self.client.sock.sendall(change[cut:] + suffix)
                    self.assertEqual([reply(self.client.file) for _ in range(4)], [old, new, b"OK", 1])

    def test_malformed_length_stops_the_pipeline(self):
        for digits in (b"00", b"01", b"001", b"0001", b"00001", b"+1", b"-0",
                       b"1:", b"12/", b"123@", b"1\x00", b"12\x80", b"123\xff"):
            with self.subTest(digits=digits), Client(self.port) as peer:
                payload = b"" if digits.endswith(b"0") else b"x"
                bad = b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$" + digits + b"\r\n" + payload + b"\r\n"
                peer.sock.sendall(frame("SET", "k", "kept") + bad + frame("SET", "k", "leak"))
                self.assertEqual(reply(peer.file), b"OK")
                self.assertEqual(peer.file.readline(), b"-ERR Protocol error\r\n")
                self.assertEqual(peer.file.read(1), b"")
                self.assertEqual(self.client.command("GET", "k"), b"kept")
