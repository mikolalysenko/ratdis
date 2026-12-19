"""Tiny independent RESP2/3 client and isolated subprocess fixtures."""
import contextlib
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time

SERVER = str(Path(os.environ.get("RATDIS", "bazel-bin/ratdis")).resolve())


def frame(*args):
    result = bytearray(b"*%d\r\n" % len(args))
    for arg in args:
        data = arg if isinstance(arg, bytes) else str(arg).encode()
        result.extend(b"$%d\r\n" % len(data) + data + b"\r\n")
    return bytes(result)


class Error(bytes):
    pass


def reply(f):
    line = f.readline()
    if not line.endswith(b"\r\n"):
        raise EOFError(line)
    tag, data = line[:1], line[1:-2]
    if tag == b"+":
        return data
    if tag == b"-":
        return Error(data)
    if tag == b":":
        return int(data)
    if tag == b"_" and not data:
        return None
    if tag == b"%":
        return {reply(f): reply(f) for _ in range(int(data))}
    if tag == b"~":
        return [reply(f) for _ in range(int(data))]
    if tag == b"*":
        return [reply(f) for _ in range(int(data))]
    if tag in (b"$", b"="):
        n = int(data)
        if n == -1:
            return None
        body = f.read(n)
        if len(body) == n and f.read(2) == b"\r\n":
            if tag == b"=":
                if not body.startswith(b"txt:"):
                    raise AssertionError("expected verbatim text")
                return body[4:]
            return body
    raise AssertionError(f"bad response {line!r}")


class Client:
    def __init__(self, port, host="127.0.0.1"):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.file = self.sock.makefile("rb")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.file.close()
        self.sock.close()

    def command(self, *args):
        self.sock.sendall(frame(*args))
        return reply(self.file)

    def pipeline(self, requests):
        self.sock.sendall(b"".join(frame(*cmd) for cmd in requests))
        return [reply(self.file) for _ in requests]


def port_number():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def running(argv, port, *, cwd=None, preexec_fn=None, startup_timeout=12, host="127.0.0.1",
            poll_interval=.01):
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=log, stderr=log, preexec_fn=preexec_fn)
        try:
            deadline = time.monotonic() + startup_timeout
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with Client(port, host) as client:
                        if client.command("PING") == b"PONG":
                            break
                except (OSError, EOFError):
                    time.sleep(poll_interval)
            else:
                log.seek(0)
                raise RuntimeError(f"{argv[0]} did not start: {log.read(4096)!r}")
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


@contextlib.contextmanager
def server(*extra, port=None, startup_timeout=12, host="127.0.0.1"):
    port = port or port_number()
    with running([SERVER, "--port", str(port), *extra], port, startup_timeout=startup_timeout, host=host) as proc:
        yield port, proc


@contextlib.contextmanager
def redis(binary):
    port = port_number()
    argv = [binary, "--bind", "127.0.0.1", "--port", str(port),
            "--save", "", "--appendonly", "no"]
    with tempfile.TemporaryDirectory() as directory:
        with running(argv, port, cwd=directory):
            yield port
