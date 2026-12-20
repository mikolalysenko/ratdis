import os
import random
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

from test_cluster import free_range
from wire import Client, Error, frame, redis, reply, running, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")
CLI = os.environ.get("REDIS_CLI") or shutil.which("redis-cli")


def bucket(key):
    h = 14695981039346656037
    for c in key:
        h = ((h ^ c) * 1099511628211) % (1 << 64)
    return (h ^ (h >> 32)) & 4095


def colliders(n):
    keys = []
    i = 0
    while len(keys) < n:
        key = i.to_bytes(4, "little")
        if bucket(key) == 0:
            keys.append(key)
        i += 1
    return keys


class Cache(unittest.TestCase):
    def setUp(self):
        self.port, self.proc = self.enterContext(server())
        self.c = self.enterContext(Client(self.port))

    def test_binary_and_pipeline(self):
        k, v = b"\0a\r\nb", bytes(range(256)) * 16
        commands = [("PING",), ("ping", k), ("GET", k), ("sEt", k, v),
                    ("Get", k), ("set", k, b""), ("get", k), ("DEL", k),
                    ("del", k), ("set", b"", k), ("get", b""), ("GET", k)]
        self.assertEqual(self.c.pipeline(commands),
                         [b"PONG", k, None, b"OK", v, b"OK", b"", 1, 0, b"OK", k, None])

    def test_split_at_every_byte(self):
        request = frame("SET", b"k", b"a\r\n$3\0", "PX", 60000)
        with Client(self.port) as witness:
            for cut in range(1, len(request)):
                # Make the server consume a complete predecessor and move
                # the incomplete suffix before we send any more bytes.
                self.c.sock.sendall(frame("PING") + request[:cut])
                self.assertEqual(reply(self.c.file), b"PONG")
                self.assertIsNone(witness.command("get", "k"))
                self.c.sock.sendall(request[cut:] + frame("get", "k"))
                self.assertEqual(reply(self.c.file), b"OK")
                self.assertEqual(reply(self.c.file), b"a\r\n$3\0")
                self.assertEqual(witness.command("del", "k"), 1)
        self.c.sock.sendall(request[:-1])
        self.c.sock.shutdown(socket.SHUT_WR)
        self.assertEqual(self.c.file.read(1), b"")
        with Client(self.port) as witness:
            self.assertIsNone(witness.command("get", "k"))

    def test_common_command_boundaries(self):
        # Move a short prefix to offset zero, stop at every candidate boundary,
        # then append another valid request. No fragment may execute early.
        key = b"\x00\r\n$"
        value = b"*2\r\n$3\r\nDEL\r\n\x00\xff"
        requests = [(("sEt", key, value), b"OK"), (("gEt", key), value), (("DeL", key), 1)]
        with Client(self.port) as witness:
            for command, answer in requests:
                body = frame(*command)
                for cut in range(1, len(body)):
                    if command[0] == "sEt":
                        witness.command("DEL", key)
                        before = None
                    else:
                        self.assertEqual(witness.command("SET", key, value), b"OK")
                        before = value
                    self.c.sock.sendall(frame("PING") + body[:cut])
                    self.assertEqual(reply(self.c.file), b"PONG")
                    self.assertEqual(witness.command("GET", key), before)
                    self.c.sock.sendall(body[cut:] + frame("ECHO", key))
                    self.assertEqual(reply(self.c.file), answer)
                    self.assertEqual(reply(self.c.file), key)

        # Both array arities at the physical frame bound. Oversized keys are
        # command errors. A single extra input byte is a fatal framing error.
        for command, args in [(b"GET", ()), (b"SET", (b"",))]:
            n = 8192 - len(frame(command, b"x" * 1000, *args)) + 1000
            exact = frame(command, b"x" * n, *args)
            self.assertEqual(len(exact), 8192)
            self.c.sock.sendall(exact + frame("PING"))
            self.assertEqual(reply(self.c.file), b"ERR item too large")
            self.assertEqual(reply(self.c.file), b"PONG")
            with Client(self.port) as peer:
                peer.sock.sendall(frame(command, b"x" * (n + 1), *args))
                self.assertIsInstance(reply(peer.file), Error)
                # Linux may reset a socket closed with unread request bytes.
                try:
                    self.assertEqual(peer.file.read(1), b"")
                except ConnectionResetError:
                    pass

    def test_common_malformed_markers_and_terminators(self):
        # Replace every delimiter and length digit in small GET/SET frames.
        # The next well-formed SET is never allowed to run across a framing error.
        for body in (frame("GET", "k"), frame("SET", "k", "v")):
            for i, char in enumerate(body):
                if char not in b"*\r\n$0123456789":
                    continue
                with self.subTest(body=body, i=i), Client(self.port) as peer:
                    peer.sock.sendall(body[:i] + b"!" + body[i + 1:] + frame("SET", "k", "leak"))
                    self.assertIsInstance(reply(peer.file), Error)
                    self.assertEqual(peer.file.read(1), b"")
                    self.assertIsNone(self.c.command("GET", "k"))

    def test_exact_input_limit_and_fragmented_pipeline(self):
        echo = bytes(range(256)) * 31 + bytes(range(233))
        self.assertEqual(len(frame("PING", echo)), 8192)
        self.assertEqual(self.c.pipeline([("ping", echo), ("PING",)]), [echo, b"PONG"])
        with Client(self.port) as other:
            other.sock.sendall(frame("PING", echo + b"x"))
            self.assertIsInstance(reply(other.file), Error)

        rng = random.Random(41)
        packets = []
        expected = []
        for i in range(200):
            value = rng.randbytes(rng.randrange(60))
            packets.extend([frame("SET", i, value), frame("GET", i), frame("DEL", i)])
            expected.extend([b"OK", value, 1])
        wire = b"".join(packets)
        at = 0
        while at < len(wire):
            size = rng.randrange(1, 150)
            self.c.sock.sendall(wire[at:at + size])
            at += size
        self.assertEqual([reply(self.c.file) for _ in expected], expected)

    def test_expiry(self):
        cmd = self.c.command
        self.assertEqual(cmd("set", "a", "old", "pX", 80), b"OK")
        self.assertEqual(cmd("set", "b", "old", "px", 80), b"OK")
        self.assertEqual(cmd("set", "a", "new"), b"OK")
        self.assertEqual(cmd("set", "c", "kept", "ex", 10), b"OK")
        time.sleep(.12)
        self.assertIsNone(cmd("GET", "b"))
        self.assertEqual(cmd("DEL", "b"), 0)
        self.assertEqual(cmd("GET", "a"), b"new")
        self.assertEqual(cmd("GET", "c"), b"kept")

    def test_rejected_commands_preserve_state_and_alignment(self):
        key = b"k" * 512
        self.assertEqual(self.c.command("SET", key, "old"), b"OK")
        invalid = [("SET", key), ("SET", key, "v", "NXX"),
                   ("SET", key, "v", "KEEPTTL", "1"), ("GET", key, "extra"),
                   ("DEL",), ("unknown",), ("SET", key, b"x" * 4097),
                   ("SET", key + b"!", b"v"), ("GET", key + b"!")]
        for ttl in (0, -1, b"", b"0x1", b"+1", b"01", b"1 ", 2**64, 2**63-1, b"9"*40):
            invalid.append(("SET", key, "v", "PX", ttl))
        invalid.append(("SET", key, "v", "EX", 2**62))
        answers = self.c.pipeline(invalid + [("GET", key), ("PING",)])
        for ans in answers[:-2]:
            self.assertIsInstance(ans, Error)
        self.assertEqual(answers[-2:], [b"old", b"PONG"])

    @unittest.skipUnless(REDIS, "redis-server unavailable")
    def test_redis_arity_and_expiry_errors(self):
        cases = [("PING", "a", "b"), ("GET",), ("GET", "a", "b"), ("DEL",),
                 ("SET",), ("SET", "k"), ("SET", "k", "x", "EX"),
                 ("SET", "k", "x", "unknown", 2)]
        for unit in ("PX", "EX"):
            for text in [0, -1, "-0", "+1", "-01", "01", "", "1 ", " 1", b"1\x00", b"\xff",
                         -2**63, -2**63-1, 2**63-1, 2**63, 2**64, "1" * 50]:
                cases.append(("SET", "k", "x", unit, text))
        with redis(REDIS) as port, Client(port) as reference:
            for c in (self.c, reference):
                self.assertEqual(c.command("SET", "k", "preserved"), b"OK")
            expected = reference.pipeline(cases)
            actual = self.c.pipeline(cases)
            for case, want, got in zip(cases, expected, actual):
                self.assertIsInstance(want, Error, case)
                self.assertIsInstance(got, Error, case)
                self.assertEqual(got, want, case)
            self.assertEqual(self.c.command("GET", "k"), b"preserved")

    def test_malformed_closes_only_that_peer(self):
        bad = [b"GET k\r\n", b"*0\r\n", b"*8\r\n", b"*-1\r\n",
               b"*1\r\n$99999999999999\r\n", b"*1\r\n$8192\r\n",
               b"*01\r\n", b"*1\r\n$-1\r\n", b"*1\r\n$4\r\nPING\n\n",
               b"*1\r\n$X\r\n", b"*1\r\n$\r\n", b"*1\r\n$01\r\nx\r\n"]
        for data in bad:
            with Client(self.port) as peer:
                peer.sock.sendall(frame("set", "k", "kept") + data + frame("del", "k"))
                self.assertEqual(reply(peer.file), b"OK")
                self.assertIsInstance(reply(peer.file), Error)
                self.assertEqual(peer.file.read(1), b"")
            self.assertEqual(self.c.command("get", "k"), b"kept")

    def test_full_bucket_does_not_evict_or_alias(self):
        keys = colliders(17)
        with tempfile.TemporaryDirectory() as d, server("--dir", d, "--init") as (port, _), Client(port) as c:
            for k in keys[:16]:
                self.assertEqual(c.command("SET", k, k), b"OK")
            self.assertTrue(c.command("SET", keys[-1], "bad").startswith(b"OOM"))
            self.assertEqual(c.pipeline([("GET", k) for k in keys]), keys[:16] + [None])
            self.assertEqual(c.command("DEL", keys[0]), 1)
            self.assertEqual(c.command("SET", keys[15], "overwrite"), b"OK")
            self.assertEqual(c.command("SET", keys[16], "new"), b"OK")
            self.assertEqual(c.command("GET", keys[15]), b"overwrite")
            self.assertEqual(c.command("GET", keys[16]), b"new")
            self.assertIsNone(c.command("GET", keys[0]))

    def test_backpressure_and_order(self):
        value = bytes(range(256)) * 16
        self.c.command("SET", "k", value)
        with Client(self.port) as slow:
            count = 2048
            slow.sock.sendall(frame("get", "k") * count + frame("ping"))
            time.sleep(.03)
            self.assertEqual(self.c.command("PING"), b"PONG")
            for _ in range(count):
                self.assertEqual(reply(slow.file), value)
            self.assertEqual(reply(slow.file), b"PONG")
        self.assertEqual(self.c.command("DEL", "k"), 1)

    @unittest.skipUnless(CLI, "requires redis-cli")
    def test_redis_cli(self):
        result = subprocess.check_output([CLI, "-p", str(self.port), "set", "foo", "bar"])
        self.assertEqual(result, b"OK\n")
        self.assertEqual(self.c.command("get", "foo"), b"bar")

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_randomized_against_redis(self):
        rng = random.Random(7)
        keys = [rng.randbytes(rng.randrange(33)) for _ in range(256)]
        with redis(REDIS) as port, Client(port) as reference:
            for _ in range(100):
                commands = []
                for _ in range(100):
                    cmd, k = rng.choice(["GET", "GET", "SET", "DEL"]), rng.choice(keys)
                    if cmd == "SET":
                        commands.append((cmd, k, rng.randbytes(rng.randrange(256))))
                    else:
                        commands.append((cmd, k))
                self.assertEqual(self.c.pipeline(commands), reference.pipeline(commands))

    def _assert_matches_redis(self, cmd, got, want):
        self.assertIs(type(got), type(want), (cmd, got, want))
        op = cmd[0].upper() if isinstance(cmd[0], str) else cmd[0].decode().upper()
        if op in ("TTL", "EXPIRETIME") and isinstance(want, int) and want >= 0:
            self.assertGreaterEqual(got, 0, (cmd, got, want))
            self.assertLessEqual(abs(got - want), 2, (cmd, got, want))
        elif op in ("PTTL", "PEXPIRETIME") and isinstance(want, int) and want >= 0:
            self.assertGreaterEqual(got, 0, (cmd, got, want))
            self.assertLessEqual(abs(got - want), 2000, (cmd, got, want))
        else:
            self.assertEqual(got, want, (cmd, got, want))

    @unittest.skipUnless(REDIS, "requires redis-server")
    def test_extended_randomized_against_redis(self):
        rng = random.Random(20261219)
        binary = bytes(range(256))
        keys = [
            b"",
            b"\x00",
            b"\r\n",
            b"\x00\r\n\xff$*",
            b"*2\r\n$3\r\nDEL\r\n",
            b"{tag}\x00\xff",
            b"{{a}}",
            b"k" * 512,
            (b"\x00\r\n$" * 128),
            b"\xff" * 511,
        ]
        while len(keys) < 48:
            size = rng.choice([1, 2, 7, 16, 30, 31, 64, 511, 512])
            keys.append(rng.randbytes(size))

        def rand_val():
            choice = rng.randrange(12)
            if choice == 0:
                return b""
            if choice == 1:
                return b"x" * 4096
            if choice == 2:
                return binary * 16  # 4096 binary bytes
            if choice == 3:
                return b"\x00\r\n\xff$0\r\n\r\n*"
            if choice == 4:
                return rng.randbytes(4095)
            return rng.randbytes(rng.randrange(257))

        set_flag_choices = [
            (),
            ("NX",),
            ("XX",),
            ("GET",),
            ("KEEPTTL",),
            ("NX", "GET"),
            ("XX", "GET"),
            ("XX", "KEEPTTL"),
            ("GET", "KEEPTTL"),
            ("NX", "GET", "KEEPTTL"),
            ("NX", "XX"),
        ]
        cmd_names = [
            "GET", "GET", "SET", "SET", "SET",
            "DEL", "UNLINK", "GETDEL", "EXISTS", "STRLEN", "TYPE",
            "TTL", "PTTL", "EXPIRETIME", "PEXPIRETIME",
            "PING", "ECHO", "SELECT",
        ]
        with redis(REDIS) as port, Client(port) as reference:
            # Exercise HELLO, COMMAND, INFO, CLIENT (4 of the 21 commands) before differential batches.
            for proto in (2, 3):
                got_hello = self.c.command("HELLO", proto)
                want_hello = reference.command("HELLO", proto)
                self.assertEqual(isinstance(got_hello, dict), proto == 3)
                self.assertEqual(isinstance(want_hello, dict), proto == 3)
                gm = got_hello if proto == 3 else dict(zip(got_hello[::2], got_hello[1::2]))
                wm = want_hello if proto == 3 else dict(zip(want_hello[::2], want_hello[1::2]))
                for field in (b"proto", b"role", b"mode"):
                    self.assertEqual(gm[field], wm[field], (proto, field))
                self.assertEqual(gm[b"modules"], [])
                self.assertEqual(self.c.command("COMMAND", "COUNT"), 92)
                self.assertGreater(reference.command("COMMAND", "COUNT"), 0)
                info = self.c.command("INFO", "SERVER")
                self.assertIsInstance(info, bytes)
                self.assertIn(b"# Server", info)
                ref_info = reference.command("INFO", "SERVER")
                self.assertIsInstance(ref_info, bytes)

                # CLIENT metadata commands (SETNAME/GETNAME/ID/SETINFO).
                self.assertEqual(self.c.command("CLIENT", "SETNAME", f"fuzz-{proto}"),
                                 reference.command("CLIENT", "SETNAME", f"fuzz-{proto}"))
                self.assertEqual(self.c.command("CLIENT", "GETNAME"),
                                 reference.command("CLIENT", "GETNAME"))
                self.assertGreater(self.c.command("CLIENT", "ID"), 0)
                self.assertGreater(reference.command("CLIENT", "ID"), 0)
                self.assertEqual(self.c.command("CLIENT", "SETINFO", "lib-name", "ratdis-test"),
                                 reference.command("CLIENT", "SETINFO", "lib-name", "ratdis-test"))
                self.assertEqual(self.c.command("CLIENT", "SETINFO", "lib-ver", "1.0"),
                                 reference.command("CLIENT", "SETINFO", "lib-ver", "1.0"))

                for _ in range(30):
                    commands = []
                    for _ in range(80):
                        op = rng.choice(cmd_names)
                        k = rng.choice(keys)
                        if op == "SET":
                            v = rand_val()
                            mode = rng.randrange(5)
                            if mode == 0:
                                flags = rng.choice(set_flag_choices)
                            elif mode == 1:
                                flags = ("EX", rng.randint(60, 3600))
                            elif mode == 2:
                                flags = ("PX", rng.randint(60000, 3600000))
                            elif mode == 3:
                                extra = rng.choice([("NX",), ("XX",), ("GET",), ("NX", "GET"), ("XX", "GET")])
                                unit, val = rng.choice([("EX", rng.randint(60, 3600)),
                                                        ("PX", rng.randint(60000, 3600000))])
                                flags = extra + (unit, val)
                            else:
                                flags = ("KEEPTTL", "EX", 60)
                            commands.append(("SET", k, v, *flags))
                        elif op == "PING":
                            commands.append(("PING",) if rng.randrange(2) else ("PING", rand_val()))
                        elif op == "ECHO":
                            commands.append(("ECHO", rand_val()))
                        elif op == "SELECT":
                            commands.append(("SELECT", 0))
                        else:
                            commands.append((op, k))
                    got_batch = self.c.pipeline(commands)
                    want_batch = reference.pipeline(commands)
                    for cmd, got, want in zip(commands, got_batch, want_batch):
                        self._assert_matches_redis(cmd, got, want)

            # Verify short lease expiry matches Redis across all inspection/removal commands.
            exp_key = b"exp\x00key"
            self.assertEqual(self.c.command("SET", exp_key, b"temp\xff", "PX", 80), b"OK")
            self.assertEqual(reference.command("SET", exp_key, b"temp\xff", "PX", 80), b"OK")
            time.sleep(0.15)
            checks = [
                ("GET", exp_key), ("EXISTS", exp_key), ("STRLEN", exp_key),
                ("TYPE", exp_key), ("TTL", exp_key), ("PTTL", exp_key),
                ("EXPIRETIME", exp_key), ("PEXPIRETIME", exp_key),
                ("GETDEL", exp_key), ("DEL", exp_key), ("UNLINK", exp_key),
            ]
            self.assertEqual(self.c.pipeline(checks), reference.pipeline(checks))

            # Exercise QUIT (command #21) on fresh peers to both servers.
            for target_port in (self.port, port):
                with Client(target_port) as peer:
                    peer.sock.sendall(frame("QUIT") + frame("PING"))
                    self.assertEqual(reply(peer.file), b"OK")
                    try:
                        self.assertEqual(peer.file.read(1), b"")
                    except ConnectionResetError:
                        pass

        # Exercise CLUSTER KEYSLOT against a cluster-enabled Redis instance.
        ref_port = free_range(3)
        argv = [REDIS, "--bind", "127.0.0.1", "--port", str(ref_port),
                "--cluster-enabled", "yes", "--cluster-port", str(ref_port + 1),
                "--save", "", "--appendonly", "no"]
        with redis(REDIS) as probe_port, Client(probe_port) as probe:
            if probe.command("CONFIG", "GET", "cluster-bus-port-protected-mode"):
                argv += ["--cluster-bus-port-protected-mode", "no"]
        slot_inputs = list(keys) + [
            b"{" + b"z" * 510 + b"}",
            b"a{b}c{d}",
            b"{}",
            b"prefix{\x00\r\n}suffix",
        ]
        while len(slot_inputs) < 200:
            slot_inputs.append(rng.randbytes(rng.choice([0, 1, 5, 16, 64, 512])))
        with tempfile.TemporaryDirectory() as directory, \
                running(argv, ref_port, cwd=directory), Client(ref_port) as ref_c, \
                server("--cluster", str(ref_port + 2), "2", port=ref_port + 2), \
                Client(ref_port + 2) as rat_c:
            cmds = [("CLUSTER", "KEYSLOT", k) for k in slot_inputs]
            self.assertEqual(rat_c.pipeline(cmds), ref_c.pipeline(cmds))
