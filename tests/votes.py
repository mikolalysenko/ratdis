"""Independent client for the fixed three-member storage protocol."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time

from test_journal import crc32c
from wire import SERVER

INSPECT, PREPARE, FETCH, INSTALL, APPEND, OK, REFUSED = range(1, 8)
MAGIC = b"RDVOTE01"
HEAD = struct.Struct("<8sQBBBBQQQIIII")


def read_exact(sock, n):
    # A socket with a Python timeout can return the first available page
    # even with MSG_WAITALL. Leave the next protocol frame untouched.
    data = bytearray()
    while len(data) < n:
        part = sock.recv(n - len(data))
        if not part:
            raise EOFError(f"expected {n} bytes, received {len(data)}")
        data.extend(part)
    return bytes(data)


def bootstrap(paths, owner=0, count=1, *, binary=SERVER):
    args = [binary, "--new-group", str(owner), str(count), *paths]
    result = subprocess.run(args, capture_output=True, timeout=5, check=True)
    return int(result.stdout)


@dataclass(frozen=True)
class Voter:
    path: Path
    port: int
    member: int = 0
    owner: int = 0
    count: int = 1
    group: int = 0
    binary: str = SERVER

    def args(self):
        return [self.binary, "--dir", self.path, "--port", str(self.port), "--voter",
                str(self.group), str(self.member), str(self.owner), str(self.count)]

    def address(self):
        return f"127.0.0.1:{self.port}"

    def identity(self):
        magic = MAGIC if self.count < 256 else b"RDVO02" + bytes((self.count >> 8, self.owner >> 8))
        return magic, self.group, self.count & 255, self.owner & 255, self.member

    def packet(self, op, promise=0, point=(0, 0, 16), body=b"", checksum=None):
        if checksum is None:
            checksum = crc32c(body) if op == APPEND else 0
        size = len(body) if op == APPEND else 0
        data = HEAD.pack(*self.identity(), op, promise, *point, size, checksum, 0)[:-4]
        return data + struct.pack("<I", crc32c(data)) + body

    def ask(self, op, *args, **kw):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
            s.sendall(self.packet(op, *args, **kw))
            with s.makefile("rb") as f:
                header = f.read(HEAD.size)
                if len(header) != HEAD.size:
                    raise EOFError(header)
                fields = HEAD.unpack(header)
                if crc32c(header[:-4]) != fields[-1] or fields[:5] != self.identity():
                    raise ValueError("mismatching status reply")
                code, promised, term, gen, size, busy = fields[5:11]
                data = f.read(size) if code == OK and op == FETCH else b""
                return code, promised, (term, gen, size), busy, data

    @contextmanager
    def running(self, *args, preexec_fn=None, startup_timeout=10):
        with tempfile.TemporaryFile() as output:
            proc = subprocess.Popen([*self.args(), *args], stdout=output, stderr=output,
                                    preexec_fn=preexec_fn)
            try:
                deadline = time.monotonic() + startup_timeout
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        if self.ask(INSPECT)[0] == OK:
                            break
                    except (OSError, EOFError):
                        time.sleep(.01)
                else:
                    output.seek(0)
                    raise RuntimeError(f"voter failed to start: {output.read(1024)!r}")
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)


def wal(count=1, owner=0):
    magic = b"RATDIS01" if count < 256 else b"RATD02" + bytes((count >> 8, owner >> 8))
    header = magic + bytes([count & 255, owner & 255, 16, 12])
    return header + struct.pack("<I", crc32c(header))
