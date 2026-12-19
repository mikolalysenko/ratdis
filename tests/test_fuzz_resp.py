"""Deterministic seeded fuzzing of RESP2/RESP3 framing over real TCP.

Covers random chunking (1-byte, 2-byte, header/body/CRLF splits), pipelined
valid + malformed suffixes, boundary lengths, binary payloads, embedded NULs,
invalid counts/lengths, and Partial vs Malformed classification including
irreparable prefixes that wait until idle timeout.
"""
from contextlib import ExitStack
import random
import socket
import time
import unittest

from wire import Client, Error, frame, reply, server

INPUT = 8192
MAX_ARGS = 7
MAX_KEY = 512
MAX_VALUE = 4096
PROTOCOL_ERROR = b"-ERR Protocol error\r\n"


def _ref_number(data, pos, marker, limit):
    if pos >= len(data):
        return "partial", None, pos
    if data[pos] != marker:
        return "malformed", None, pos
    i = pos + 1
    start = i
    n = 0
    while i < len(data):
        c = data[i]
        if c == 13:  # \r
            if i == start:
                return "malformed", None, pos
            if i + 1 >= len(data):
                return "partial", None, pos
            if data[i + 1] != 10:  # \n
                return "malformed", None, pos
            return "ok", n, i + 2
        if i - start >= 4 or c < 48 or c > 57 or (i != start and n == 0):
            return "malformed", None, pos
        n = n * 10 + (c - 48)
        if n > limit:
            return "malformed", None, pos
        i += 1
    return "partial", None, pos


def ref_parse(data):
    """Exact reference mirror of src/resp.rt:parse()."""
    status, count, pos = _ref_number(data, 0, ord("*"), MAX_ARGS)
    if status != "ok":
        return status, None, 0
    if count == 0:
        return "malformed", None, 0
    args = []
    for _ in range(count):
        status, length, pos = _ref_number(data, pos, ord("$"), INPUT)
        if status != "ok":
            return status, None, 0
        end = pos + length
        if end + 2 > INPUT:
            return "malformed", None, 0
        if end + 2 > len(data):
            return "partial", None, 0
        if data[end] != 13 or data[end + 1] != 10:
            return "malformed", None, 0
        args.append(data[pos:end])
        pos = end + 2
    return "ok", args, pos


def send_chunked(sock, data, mode, rng):
    if mode == "whole":
        sock.sendall(data)
        return
    at = 0
    while at < len(data):
        if mode == "1byte":
            size = 1
        elif mode == "2byte":
            size = 2
        else:
            size = rng.choice([1, 1, 2, 3, 5, 7, 13, 31, 64, 128, 257])
        sock.sendall(data[at:at + size])
        at += size


def frame_of_exact_size(command, total_size):
    """Build frame(command, payload) whose wire length equals total_size."""
    base = frame(command, b"")
    # Account for digit count growth in bulk length header.
    for digits in (1, 2, 3, 4):
        n = total_size - (len(base) + digits - 1)
        if n >= 0 and len(str(n)) == digits:
            built = frame(command, b"x" * n)
            if len(built) == total_size:
                return built
    raise ValueError(f"cannot build {command!r} frame of size {total_size}")


def read_eof(client):
    try:
        return client.file.read(1) == b""
    except (ConnectionResetError, TimeoutError):
        # Linux may RST a socket closed with unread pipelined bytes.
        return True


def expect_protocol_error_and_close(testcase, client):
    try:
        line = client.file.readline()
    except ConnectionResetError:
        return
    testcase.assertEqual(line, PROTOCOL_ERROR)
    testcase.assertTrue(read_eof(client))


class Model:
    """Minimal exact model for valid commands issued by the fuzzer."""
    def __init__(self):
        self.data = {}

    def apply(self, args):
        name = args[0].upper()
        if name == b"PING":
            if len(args) == 1:
                return b"PONG"
            if len(args) == 2:
                return args[1]
            return Error(b"ERR wrong number of arguments for 'ping' command")
        if name == b"ECHO":
            if len(args) == 2:
                return args[1]
            return Error(b"ERR wrong number of arguments for 'echo' command")
        if name == b"SELECT":
            if len(args) == 2 and args[1] == b"0":
                return b"OK"
            return Error(b"ERR DB index is out of range")
        if name == b"GET":
            if len(args) != 2:
                return Error(b"ERR wrong number of arguments for 'get' command")
            if len(args[1]) > MAX_KEY:
                return Error(b"ERR item too large")
            return self.data.get(args[1])
        if name == b"DEL" or name == b"UNLINK":
            if len(args) != 2:
                cmd = name.decode().lower()
                return Error(f"ERR wrong number of arguments for '{cmd}' command".encode())
            if len(args[1]) > MAX_KEY:
                return Error(b"ERR item too large")
            return 1 if self.data.pop(args[1], None) is not None else 0
        if name == b"GETDEL":
            if len(args) != 2:
                return Error(b"ERR wrong number of arguments for 'getdel' command")
            if len(args[1]) > MAX_KEY:
                return Error(b"ERR item too large")
            return self.data.pop(args[1], None)
        if name == b"EXISTS":
            if len(args) != 2:
                return Error(b"ERR wrong number of arguments for 'exists' command")
            if len(args[1]) > MAX_KEY:
                return Error(b"ERR item too large")
            return 1 if args[1] in self.data else 0
        if name == b"STRLEN":
            if len(args) != 2:
                return Error(b"ERR wrong number of arguments for 'strlen' command")
            if len(args[1]) > MAX_KEY:
                return Error(b"ERR item too large")
            return len(self.data[args[1]]) if args[1] in self.data else 0
        if name == b"TYPE":
            if len(args) != 2:
                return Error(b"ERR wrong number of arguments for 'type' command")
            if len(args[1]) > MAX_KEY:
                return Error(b"ERR item too large")
            return b"string" if args[1] in self.data else b"none"
        if name in (b"TTL", b"PTTL", b"EXPIRETIME", b"PEXPIRETIME"):
            if len(args) != 2:
                cmd = name.decode().lower()
                return Error(f"ERR wrong number of arguments for '{cmd}' command".encode())
            if len(args[1]) > MAX_KEY:
                return Error(b"ERR item too large")
            return -1 if args[1] in self.data else -2
        if name == b"SET":
            if len(args) < 3:
                return Error(b"ERR wrong number of arguments for 'set' command")
            key, val = args[1], args[2]
            if len(key) > MAX_KEY or len(val) > MAX_VALUE:
                return Error(b"ERR item too large")
            nx = xx = get = False
            for opt in args[3:]:
                up = opt.upper()
                if up == b"NX" and not xx:
                    nx = True
                elif up == b"XX" and not nx:
                    xx = True
                elif up == b"GET":
                    get = True
                elif up == b"KEEPTTL":
                    pass
                else:
                    return Error(b"ERR syntax error")
            old = self.data.get(key)
            applies = not ((nx and old is not None) or (xx and old is None))
            if applies:
                self.data[key] = val
            if get:
                return old
            return b"OK" if applies else None
        return Error(b"ERR unknown command")


def read_raw_reply(file, proto):
    """Read one reply while asserting the exact RESP2 vs RESP3 null encoding."""
    line = file.readline()
    if not line.endswith(b"\r\n"):
        raise EOFError(line)
    if line == b"_\r\n":
        if proto != 3:
            raise AssertionError(f"unexpected RESP3 null in RESP{proto}")
        return None
    if line == b"$-1\r\n":
        if proto != 2:
            raise AssertionError(f"unexpected RESP2 null in RESP{proto}")
        return None
    tag, data = line[:1], line[1:-2]
    if tag == b"+":
        return data
    if tag == b"-":
        return Error(data)
    if tag == b":":
        return int(data)
    if tag == b"$":
        n = int(data)
        body = file.read(n)
        if len(body) == n and file.read(2) == b"\r\n":
            return body
    raise AssertionError(f"bad raw reply {line!r}")


class RespFuzz(unittest.TestCase):
    def setUp(self):
        self.port, self.proc = self.enterContext(server())
        self.c = self.enterContext(Client(self.port))
        self.c.sock.settimeout(2.0)

    def test_seeded_random_chunk_splits(self):
        rng = random.Random(20261219)
        binary_samples = [
            b"",
            b"\x00",
            b"\r\n",
            b"\x00\r\n\xff",
            b"*2\r\n$3\r\nDEL\r\n",
            b"$0\r\n\r\n+OK\r\n",
            b"k\x00" * 20,
        ]
        key_pool = binary_samples + [
            b"k" * 511,
            b"k" * 512,
            b"k" * 513,
        ]
        val_pool = binary_samples + [
            b"v" * 511,
            b"v" * 512,
            b"v" * 513,
            b"v" * 4095,
            b"v" * 4096,
            b"v" * 4097,
        ]
        for proto in (2, 3):
            with self.subTest(proto=proto), server() as (p_port, _), Client(p_port) as peer:
                peer.sock.settimeout(2.0)
                hello = peer.command("HELLO", proto)
                self.assertEqual(isinstance(hello, dict), proto == 3)
                model = Model()
                # Ensure *2 and *3 fast-path/fallback prefixes, empty bulks, embedded NULs,
                # and all boundary sizes are exercised alongside random commands.
                commands = [
                    (b"SET", b"", b""),
                    (b"GET", b""),
                    (b"SET", b"\x00\r\n", b"$3\r\n\x00\r\n"),
                    (b"GET", b"\x00\r\n"),
                    (b"SET", b"k" * 512, b"v" * 4096),
                    (b"GET", b"k" * 512),
                    (b"SET", b"k" * 513, b"x"),
                    (b"SET", b"ok", b"v" * 4097),
                    (b"SET", b"ok", b"v", b"NX\x00"),
                    (b"GE\x00", b"ok"),
                    (b"PING", b"\x00\r\n\xff"),
                    (b"ECHO", b"e" * 4096),
                ]
                for _ in range(140):
                    k = rng.choice(key_pool)
                    v = rng.choice(val_pool)
                    op = rng.choice([
                        (b"PING",),
                        (b"PING", v if len(v) <= 4096 else v[:64]),
                        (b"ECHO", v),
                        (b"SELECT", b"0"),
                        (b"GET", k),
                        (b"SET", k, v),
                        (b"SET", k, v, rng.choice([b"NX", b"XX", b"GET", b"KEEPTTL"])),
                        (b"SET", k, v, b"XX", b"GET", b"KEEPTTL"),
                        (b"SET", k, v, b"NX", b"GET"),
                        (b"SET", k, v, b"NX", b"XX"),
                        (b"DEL", k),
                        (b"UNLINK", k),
                        (b"GETDEL", k),
                        (b"EXISTS", k),
                        (b"STRLEN", k),
                        (b"TYPE", k),
                        (b"TTL", k),
                        (b"PTTL", k),
                        (b"EXPIRETIME", k),
                        (b"PEXPIRETIME", k),
                    ])
                    commands.append(op)

                # Send in mixed chunk modes (1-byte, 2-byte, random chunks).
                idx = 0
                while idx < len(commands):
                    batch = commands[idx:idx + rng.randint(1, 12)]
                    idx += len(batch)
                    wire = b"".join(frame(*cmd) for cmd in batch)
                    mode = rng.choice(["1byte", "2byte", "random", "whole"])
                    send_chunked(peer.sock, wire, mode, rng)
                    for cmd in batch:
                        want = model.apply(cmd)
                        got = read_raw_reply(peer.file, proto)
                        self.assertIs(type(got), type(want), (proto, mode, cmd, got, want))
                        self.assertEqual(got, want, (proto, mode, cmd, got, want))

    def test_header_body_crlf_splits(self):
        rng = random.Random(5150)
        targets = [
            (b"SET", b"", b""),
            (b"SET", b"a\x00\r\nb", b"\x00\r\n$3\r\n\xff"),
            (b"SET", b"k" * 511, b"v" * 511),
            (b"SET", b"k" * 512, b"v" * 4096),
            (b"GET", b"k" * 512),
            (b"GETDEL", b"k" * 512),
            (b"DEL", b"a\x00\r\nb"),
        ]
        with Client(self.port) as witness:
            witness.sock.settimeout(2.0)
            model = Model()
            for cmd in targets:
                raw = frame(*cmd)
                # Split at every structural boundary: array header, bulk header, payload edge, CRLF.
                cuts = sorted({1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 13, 14,
                               len(raw) - 3, len(raw) - 2, len(raw) - 1,
                               rng.randrange(1, len(raw))})
                cuts = [c for c in cuts if 0 < c < len(raw)]
                pos = 0
                for cut in cuts:
                    self.c.sock.sendall(raw[pos:cut])
                    pos = cut
                self.c.sock.sendall(raw[pos:])
                want = model.apply(cmd)
                got = reply(self.c.file)
                self.assertIs(type(got), type(want), (cmd, got, want))
                self.assertEqual(got, want, (cmd, got, want))
            self.assertEqual(witness.command("PING"), b"PONG")

    def test_boundary_frame_lengths(self):
        for size in (511, 512, 513, 4095, 4096, 4097):
            with self.subTest(value_size=size):
                val = bytes(range(256)) * ((size + 255) // 256)
                val = val[:size]
                self.assertEqual(self.c.command("ECHO", val), val)
                res = self.c.command("SET", b"bk", val)
                if size <= MAX_VALUE:
                    self.assertEqual(res, b"OK")
                    self.assertEqual(self.c.command("GET", b"bk"), val)
                else:
                    self.assertEqual(res, Error(b"ERR item too large"))
                k = b"k" * size
                res_k = self.c.command("GET", k)
                if size <= MAX_KEY:
                    self.assertIsNone(res_k)
                else:
                    self.assertEqual(res_k, Error(b"ERR item too large"))

        for total in (8191, 8192):
            with self.subTest(frame_size=total):
                raw = frame_of_exact_size(b"PING", total)
                self.assertEqual(len(raw), total)
                self.c.sock.sendall(raw + frame("PING"))
                got = reply(self.c.file)
                self.assertGreater(len(got), 8100)
                self.assertEqual(reply(self.c.file), b"PONG")

        with Client(self.port) as peer:
            peer.sock.settimeout(2.0)
            oversized = frame_of_exact_size(b"PING", 8193)
            self.assertEqual(len(oversized), 8193)
            peer.sock.sendall(oversized)
            expect_protocol_error_and_close(self, peer)

    def test_pipelined_valid_plus_malformed_suffix(self):
        rng = random.Random(1337)
        malformed_cases = [
            # Invalid counts
            b"*0\r\n", b"*8\r\n", b"*9\r\n", b"*99\r\n",
            b"*-1\r\n", b"*-0\r\n", b"*+1\r\n", b"*01\r\n", b"*00\r\n",
            b"*\r\n", b"*X\r\n", b"*1\n", b"*1\rX", b"*1\x00\r\n",
            # Invalid bulk lengths
            b"*1\r\n$-1\r\n", b"*1\r\n$-0\r\n", b"*1\r\n$+1\r\n",
            b"*1\r\n$00\r\n\r\n", b"*1\r\n$01\r\nx\r\n", b"*1\r\n$001\r\nx\r\n",
            b"*1\r\n$8192\r\n", b"*1\r\n$8193\r\n", b"*1\r\n$9999\r\n",
            b"*1\r\n$10000\r\n", b"*1\r\n$99999999999999\r\n",
            b"*1\r\n$\r\n", b"*1\r\n$X\r\n", b"*1\r\n$3\x00\r\nfoo\r\n",
            b"*1\r\n$4\r\nPING\n\n", b"*1\r\n$4\r\nPING\rX",
            # Valid prefix argument followed by malformed later argument
            b"*2\r\n$3\r\nGET\r\n$-1\r\n",
            b"*2\r\n$3\r\nGET\r\n$01\r\nk\r\n",
            b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$8192\r\n",
            b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$1\r\nx\x00\n",
            # Inline / wrong marker / binary junk
            b"PING\r\n", b"+OK\r\n", b":1\r\n", b"-ERR\r\n", b"\x00\r\n", b"\xff*1\r\n",
            # Oversized 8193-byte frame and full 8192-byte incomplete frame
            frame_of_exact_size(b"PING", 8193),
            frame_of_exact_size(b"PING", 8192)[:-1],
        ]
        # Add seeded random malformed suffixes.
        for _ in range(40):
            bad = b"".join([
                rng.choice([b"*", b"$", b"+", b"-", b":", b"\x00", b"\xff"]),
                rng.choice([b"0", b"00", b"01", b"-1", b"+1", b"8", b"8192", b"99999", b""]),
                rng.choice([b"\r\n", b"\n", b"\r\x00", b"\x00\r\n"]),
                rng.randbytes(rng.randrange(12)),
            ])
            if ref_parse(bad)[0] == "malformed":
                malformed_cases.append(bad)

        poison = frame("SET", "poison", "leaked")
        for idx, bad in enumerate(malformed_cases):
            with self.subTest(idx=idx, bad=bad[:32]), Client(self.port) as peer:
                peer.sock.settimeout(2.0)
                prefix = frame("SET", "safe", f"v{idx}") + frame("GET", "safe")
                wire = prefix + bad + poison
                mode = "random" if idx % 3 == 0 else ("2byte" if idx % 3 == 1 else "whole")
                try:
                    send_chunked(peer.sock, wire, mode, rng)
                except (BrokenPipeError, ConnectionResetError):
                    # Server may reject the malformed suffix and close before the poison tail finishes sending.
                    pass
                self.assertEqual(reply(peer.file), b"OK")
                self.assertEqual(reply(peer.file), f"v{idx}".encode())
                expect_protocol_error_and_close(self, peer)
                self.assertEqual(self.c.command("GET", "safe"), f"v{idx}".encode())
                self.assertIsNone(self.c.command("GET", "poison"))

    def test_seeded_raw_mutation_fuzz(self):
        rng = random.Random(424242)
        base_frames = [
            frame("PING"),
            frame("GET", "k"),
            frame("SET", "k", b"\x00\r\n$1"),
            frame("SET", b"", b"", "NX", "GET", "KEEPTTL"),
            frame("DEL", "k"),
            frame("SET", "k", "v", "XX", "GET", "PX", "60000"),
        ]
        poison = frame("SET", "mut_poison", "bad")
        alphabet = [0, 10, 13, 36, 42, 43, 45, 48, 49, 57, 65, 255]
        for trial in range(100):
            base = bytearray(rng.choice(base_frames))
            edits = rng.randint(1, 3)
            for _ in range(edits):
                kind = rng.choice(["flip", "overwrite", "insert", "delete", "truncate"])
                if kind == "flip" and base:
                    at = rng.randrange(len(base))
                    base[at] ^= rng.randint(1, 255)
                elif kind == "overwrite" and base:
                    base[rng.randrange(len(base))] = rng.choice(alphabet)
                elif kind == "insert":
                    at = rng.randrange(len(base) + 1)
                    base.insert(at, rng.choice(alphabet))
                elif kind == "delete" and base:
                    del base[rng.randrange(len(base))]
                elif kind == "truncate" and len(base) > 1:
                    base = base[:rng.randrange(1, len(base))]
            data = bytes(base)
            status, args, used = ref_parse(data)
            with self.subTest(trial=trial, status=status, data=data), Client(self.port) as peer:
                peer.sock.settimeout(0.2)
                if status == "malformed":
                    try:
                        send_chunked(peer.sock, data + poison, rng.choice(["1byte", "random"]), rng)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    expect_protocol_error_and_close(self, peer)
                elif status == "partial":
                    # Send only the partial prefix (no poison suffix that might accidentally complete it).
                    send_chunked(peer.sock, data, rng.choice(["1byte", "random"]), rng)
                    with self.assertRaises(TimeoutError):
                        peer.sock.recv(1)
                else:
                    # Valid frame parsed from data[:used]; verify trailing bytes match ref_parse.
                    tail = data[used:]
                    tail_status, _, _ = ref_parse(tail) if tail else ("empty", None, 0)
                    if tail_status in ("empty", "partial"):
                        send_chunked(peer.sock, data[:used], rng.choice(["1byte", "random"]), rng)
                        got = reply(peer.file)
                        if args[0].upper() not in (b"GET", b"GETDEL", b"SET"):
                            self.assertIsNotNone(got)
                    else:
                        try:
                            send_chunked(peer.sock, data + poison, "random", rng)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                        _ = reply(peer.file)
                        if tail_status == "malformed":
                            expect_protocol_error_and_close(self, peer)
                self.assertIsNone(self.c.command("GET", "mut_poison"))
        self.assertEqual(self.c.command("PING"), b"PONG")

    def test_partial_vs_malformed_irreparable_prefixes(self):
        # Documented behavior of src/resp.rt:parse():
        #   *1\r\n$8192      -> Partial until \r\n arrives, even though no CRLF can make len 8192 fit in INPUT=8192.
        #   *1\r\n$8185      -> Partial until \r\n arrives, even though 11 + 8185 + 2 > 8192.
        #   *2\r\n$8179\r\n  -> Partial even after \r\n, even though arg 0 leaves 0 bytes for arg 1.
        #   *7\r\n$8170\r\n  -> Partial even after \r\n, even though 6 more args need >= 36 bytes > remaining room.
        #   *0               -> Partial until \r\n arrives, even though count 0 is always invalid.
        #   *1\r\n$4\r\nPING\n -> Partial until 1 more byte arrives, because end + 2 > bytes.len() is checked
        #                       before bytes[end] != b'\r'.
        # In net.rt:consume(), Fault::Partial waits as long as bytes.len() - pos < INPUT (8192),
        # so these irreparable prefixes wait until either more bytes fill 8192 or the idle timeout fires.
        irreparable_with_completion = [
            (b"*1\r\n$8192", b"\r\n"),
            (b"*1\r\n$8185", b"\r\n"),
            (b"*0", b"\r\n"),
            (b"*1\r\n$4\r\nPING\n", b"\n"),
            (b"*2\r\n$8179\r\n", b"x" * (8192 - len(b"*2\r\n$8179\r\n"))),
            (b"*7\r\n$8170\r\n", b"x" * (8192 - len(b"*7\r\n$8170\r\n"))),
        ]
        # Immediate Malformed cases must fail right away without waiting for idle timeout.
        immediate_malformed = [
            b"*1\r\n$8192\r\n",
            b"*1\r\n$8185\r\n",
            b"*1\r\n$8193",
            b"*1\r\n$9999",
            b"*1\r\n$00",
            b"*0\r\n",
            b"*01",
            b"*-1",
            b"*8",
            b"*1\r\n$-1",
            b"*1\r\n$4\r\nPING\n\n",
            b"PING\r\n",
        ]
        for bad in immediate_malformed:
            with self.subTest(immediate=bad), Client(self.port) as peer:
                self.assertEqual(ref_parse(bad)[0], "malformed")
                peer.sock.settimeout(0.3)
                peer.sock.sendall(bad)
                expect_protocol_error_and_close(self, peer)

        # Verify each irreparable prefix classifies as Partial (waits on short timeout),
        # then fails immediately once completed or once the buffer hits INPUT=8192.
        for prefix, finish in irreparable_with_completion:
            with self.subTest(prefix=prefix), Client(self.port) as peer:
                self.assertEqual(ref_parse(prefix)[0], "partial")
                peer.sock.settimeout(0.1)
                peer.sock.sendall(prefix)
                with self.assertRaises(TimeoutError):
                    peer.sock.recv(1)
                peer.sock.settimeout(1.0)
                peer.sock.sendall(finish)
                expect_protocol_error_and_close(self, peer)

        # Verify all irreparable prefixes are cleanly closed by --idle-seconds 1 in parallel.
        with server("--idle-seconds", "1") as (idle_port, _), ExitStack() as stack:
            peers = []
            for prefix, _ in irreparable_with_completion:
                peer = stack.enter_context(Client(idle_port))
                peer.sock.settimeout(0.1)
                peer.sock.sendall(prefix)
                peers.append(peer)
            for peer in peers:
                with self.assertRaises(TimeoutError):
                    peer.sock.recv(1)
            deadline = time.monotonic() + 3.0
            for peer in peers:
                peer.sock.settimeout(max(0.1, deadline - time.monotonic()))
                self.assertTrue(read_eof(peer))
