"""Tests for client authentication (--requirepass-file, AUTH, HELLO AUTH, -NOAUTH, RESET)."""
import contextlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

from test_cluster import free_range
from wire import Client, Error, SERVER, frame, port_number, reply

REDIS = (os.environ.get("REDIS_SERVER")
         or shutil.which("redis-server")
         or ("/redis/redis-server" if Path("/redis/redis-server").is_file() else None))

PASS16 = b"s3cr3t-P@ss!0123"
PASS64 = b"A" * 31 + b"-" + b"b" * 32
PASS65 = b"C" * 32 + b"_" + b"d" * 32
PASS512 = (b"XyZ9!#$" * 74)[:512]
NOAUTH_LINE = b"-NOAUTH Authentication required.\r\n"
WRONGPASS_MSG = b"WRONGPASS invalid username-password pair or user is disabled."


def write_secret(path: Path, data: bytes, mode: int = 0o600) -> Path:
    path.write_bytes(data)
    os.chmod(path, mode)
    return path


@contextlib.contextmanager
def auth_server(argv_extra, *, startup_timeout=12):
    port = port_number()
    argv = [SERVER, "--port", str(port), *argv_extra]
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + startup_timeout
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with Client(port) as c:
                        res = c.command("PING")
                        if isinstance(res, Error) and res.startswith(b"NOAUTH"):
                            break
                except (OSError, EOFError):
                    time.sleep(0.01)
            else:
                log.seek(0)
                raise RuntimeError(f"{argv[0]} did not start: {log.read(4096)!r}")
            yield port, proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


@contextlib.contextmanager
def redis_auth(binary, password: bytes):
    port = port_number()
    argv = [binary, "--bind", "127.0.0.1", "--port", str(port),
            "--save", "", "--appendonly", "no", "--requirepass", password.decode("ascii")]
    with tempfile.TemporaryDirectory() as directory:
        with tempfile.TemporaryFile() as log:
            proc = subprocess.Popen(argv, cwd=directory, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 12
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        with Client(port) as c:
                            res = c.command("PING")
                            if isinstance(res, Error) and res.startswith(b"NOAUTH"):
                                break
                    except (OSError, EOFError):
                        time.sleep(0.01)
                else:
                    log.seek(0)
                    raise RuntimeError(f"{binary} did not start: {log.read(4096)!r}")
                yield port
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()


class ClientAuthGating(unittest.TestCase):
    def assertNoAuth(self, res):
        self.assertIsInstance(res, Error)
        self.assertEqual(bytes(res), NOAUTH_LINE[1:-2])

    def assertWrongPass(self, res):
        self.assertIsInstance(res, Error)
        self.assertEqual(bytes(res), WRONGPASS_MSG)

    def _run_suite(self, extra_args, pw: bytes):
        with tempfile.TemporaryDirectory() as d:
            pw_file = write_secret(Path(d) / "pass", pw + b"\n")
            with auth_server(["--requirepass-file", str(pw_file), *extra_args]) as (port, _):
                # Every command except AUTH, HELLO, QUIT must return -NOAUTH.
                blocked = [
                    ("PING",),
                    ("PING", "hello"),
                    ("ECHO", "hello"),
                    ("GET", "k"),
                    ("SET", "k", "v"),
                    ("DEL", "k"),
                    ("INFO",),
                    ("INFO", "SERVER"),
                    ("COMMAND",),
                    ("COMMAND", "COUNT"),
                    ("CLUSTER", "SLOTS"),
                    ("CLUSTER", "INFO"),
                    ("CLUSTER", "KEYSLOT", "k"),
                    ("DBSIZE",),
                    ("HSET", "h", "f", "v"),
                    ("MGET", "a", "b"),
                    ("TIME",),
                    ("ROLE",),
                    ("SELECT", "0"),
                    ("CLIENT", "ID"),
                    ("CLIENT", "GETNAME"),
                    ("CLIENT", "SETNAME", "x"),
                    ("RESET",),
                    ("MULTI",),
                    ("WATCH", "k"),
                    ("BOGUS",),
                ]
                with Client(port) as c:
                    for cmd in blocked:
                        self.assertNoAuth(c.command(*cmd))
                    # Raw wire check for exact CRLF prefix.
                    c.sock.sendall(frame("PING"))
                    self.assertEqual(c.file.readline(), NOAUTH_LINE)
                    # MULTI followed by SET must not close connection or mutate store.
                    c.sock.sendall(frame("MULTI") + frame("SET", "k", "nope"))
                    self.assertEqual(c.file.readline(), NOAUTH_LINE)
                    self.assertEqual(c.file.readline(), NOAUTH_LINE)
                    # Wrong password / wrong username do not close connection.
                    self.assertWrongPass(c.command("AUTH", "wrong-password-000"))
                    self.assertWrongPass(c.command("AUTH", b""))
                    self.assertWrongPass(c.command("AUTH", "other", pw))
                    self.assertWrongPass(c.command("AUTH", "Default", pw))
                    self.assertWrongPass(c.command("AUTH", "DEFAULT", pw))
                    self.assertWrongPass(c.command("auth", "default", pw + b"!"))
                    self.assertWrongPass(c.command("AUTH", "default", pw[:-1]))
                    # Wrong arity fails cleanly without authenticating.
                    self.assertIsInstance(c.command("AUTH"), Error)
                    self.assertIsInstance(c.command("AUTH", "default", pw, "extra"), Error)
                    self.assertNoAuth(c.command("GET", "k"))
                    # QUIT extra fails without closing; QUIT closes cleanly before auth.
                    self.assertIsInstance(c.command("QUIT", "extra"), Error)
                    self.assertEqual(c.command("QUIT"), b"OK")
                    self.assertEqual(c.file.read(1), b"")

                # AUTH password + pipelining + RESET re-lock.
                with Client(port) as c:
                    c.sock.sendall(frame("PING") + frame("aUtH", pw) + frame("PING") + frame("GET", "k"))
                    self.assertNoAuth(reply(c.file))
                    self.assertEqual(reply(c.file), b"OK")
                    self.assertEqual(reply(c.file), b"PONG")
                    self.assertIsNone(reply(c.file))
                    self.assertEqual(c.command("SET", "k", "secret-val"), b"OK")
                    self.assertEqual(c.command("GET", "k"), b"secret-val")
                    # INFO and CLIENT metadata never leak the password.
                    info = c.command("INFO")
                    self.assertNotIn(pw, info)
                    self.assertIn(b"total_commands_processed:", info)
                    self.assertIn(b"rejected_writes:0\r\n", info)
                    self.assertIn(b"keyspace_hits:1\r\n", info)
                    self.assertIn(b"keyspace_misses:1\r\n", info)
                    # Wrong AUTH while already authenticated returns WRONGPASS.
                    self.assertWrongPass(c.command("AUTH", "wrong"))
                    self.assertWrongPass(c.command("AUTH", "nobody", pw))
                    # RESET followed by pipelined PING re-locks immediately.
                    c.sock.sendall(frame("RESET") + frame("PING"))
                    self.assertEqual(reply(c.file), b"RESET")
                    self.assertNoAuth(reply(c.file))
                    # AUTH default password re-unlocks.
                    self.assertEqual(c.command("AUTH", "default", pw), b"OK")
                    self.assertEqual(c.command("GET", "k"), b"secret-val")

                # HELLO gating, RESP mode preservation on failure, and 7-arg SETNAME+AUTH.
                with Client(port) as c:
                    self.assertNoAuth(c.command("HELLO"))
                    self.assertNoAuth(c.command("HELLO", 2))
                    self.assertNoAuth(c.command("HELLO", 3))
                    self.assertNoAuth(c.command("HELLO", 4))
                    self.assertNoAuth(c.command("HELLO", 3, "SETNAME", "alice"))
                    self.assertNoAuth(c.command("HELLO", 3, "SETNAME", "bad name"))
                    self.assertNoAuth(c.command("HELLO", 3, "AUTH"))
                    self.assertNoAuth(c.command("HELLO", 3, "AUTH", "default"))
                    self.assertWrongPass(c.command("HELLO", 3, "AUTH", "default", "nope"))
                    self.assertWrongPass(c.command("HELLO", 3, "AUTH", "other", pw))
                    self.assertWrongPass(c.command("HELLO", 3, "AUTH", "Default", pw))
                    self.assertWrongPass(c.command("HELLO", 3, "SETNAME", "bad name", "AUTH", "default", "nope"))
                    # Unauthenticated HELLO 4 AUTH valid returns NOPROTO without unlocking.
                    bad_proto = c.command("HELLO", 4, "AUTH", "default", pw)
                    self.assertIsInstance(bad_proto, Error)
                    self.assertTrue(bad_proto.startswith(b"NOPROTO"))
                    self.assertNoAuth(c.command("PING"))
                    # Bad SETNAME with valid AUTH fails without unlocking or switching to RESP3.
                    self.assertIsInstance(c.command("HELLO", 3, "AUTH", "default", pw, "SETNAME", "bad name"), Error)
                    self.assertNoAuth(c.command("PING"))
                    # Authenticate with HELLO 3 AUTH default pw -> RESP3 map & stays RESP3.
                    hello = c.command("HELLO", 3, "AUTH", "default", pw)
                    self.assertIsInstance(hello, dict)
                    self.assertEqual(hello[b"proto"], 3)
                    self.assertNotIn(pw, repr(hello).encode())
                    c.sock.sendall(frame("GET", "missing"))
                    self.assertEqual(c.file.readline(), b"_\r\n")
                    # Wrong HELLO AUTH while already RESP3 does not switch to RESP2.
                    self.assertWrongPass(c.command("HELLO", 2, "AUTH", "default", "nope"))
                    c.sock.sendall(frame("GET", "missing"))
                    self.assertEqual(c.file.readline(), b"_\r\n")
                    # RESET clears RESP3 and name and re-locks session.
                    self.assertEqual(c.command("RESET"), b"RESET")
                    self.assertNoAuth(c.command("GET", "missing"))
                    self.assertNoAuth(c.command("CLIENT", "GETNAME"))
                    # Authenticate with 7-arg HELLO 3 AUTH default pw SETNAME alice.
                    hello = c.command("HELLO", 3, "AUTH", "default", pw, "SETNAME", "alice")
                    self.assertIsInstance(hello, dict)
                    self.assertEqual(c.command("CLIENT", "GETNAME"), b"alice")
                    # Re-lock and authenticate with reversed order: SETNAME before AUTH.
                    self.assertEqual(c.command("RESET"), b"RESET")
                    hello2 = c.command("HELLO", 2, "SETNAME", "bob", "AUTH", "default", pw)
                    self.assertIsInstance(hello2, list)
                    c.sock.sendall(frame("GET", "missing"))
                    self.assertEqual(c.file.readline(), b"$-1\r\n")
                    self.assertEqual(c.command("CLIENT", "GETNAME"), b"bob")
                    # Unrelated client remains unauthenticated.
                    with Client(port) as other:
                        self.assertNoAuth(other.command("PING"))

    def test_volatile_mode(self):
        self._run_suite([], PASS16)

    def test_durable_mode_and_reopen(self):
        with tempfile.TemporaryDirectory() as data_dir, tempfile.TemporaryDirectory() as secret_dir:
            pw_file = write_secret(Path(secret_dir) / "pass", PASS64 + b"\r\n")
            with auth_server(["--dir", data_dir, "--init", "--requirepass-file", str(pw_file)]) as (port, _):
                with Client(port) as c:
                    self.assertNoAuth(c.command("SET", "persisted", "yes"))
                    self.assertEqual(c.command("AUTH", "default", PASS64), b"OK")
                    self.assertEqual(c.command("SET", "persisted", "yes"), b"OK")
            with auth_server(["--dir", data_dir, "--requirepass-file", str(pw_file)]) as (port, _):
                with Client(port) as c:
                    self.assertNoAuth(c.command("GET", "persisted"))
                    self.assertEqual(c.command("AUTH", PASS64), b"OK")
                    self.assertEqual(c.command("GET", "persisted"), b"yes")

    def test_cluster_slots_blocked_before_auth(self):
        base = free_range(2)
        with tempfile.TemporaryDirectory() as d:
            pw_file = write_secret(Path(d) / "pass", PASS16)
            proc = subprocess.Popen(
                [SERVER, "--port", str(base), "--cluster", str(base), "2", "--requirepass-file", str(pw_file)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 10
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        with Client(base) as c:
                            self.assertNoAuth(c.command("CLUSTER", "SLOTS"))
                            self.assertNoAuth(c.command("CLUSTER", "NODES"))
                            self.assertNoAuth(c.command("CLUSTER", "SHARDS"))
                            self.assertNoAuth(c.command("CLUSTER", "MYID"))
                            hello = c.command("HELLO", 3, "AUTH", "default", PASS16)
                            self.assertEqual(hello[b"mode"], b"cluster")
                            slots = c.command("CLUSTER", "SLOTS")
                            self.assertEqual(len(slots), 2)
                            break
                    except (OSError, EOFError):
                        time.sleep(0.02)
                else:
                    raise RuntimeError("cluster auth server did not start")
            finally:
                proc.kill()
                proc.wait()
                proc.stdout.close()
                proc.stderr.close()

    def test_password_lengths_and_boundaries(self):
        for data, pw in [
            (PASS16, PASS16),
            (PASS16 + b"\n", PASS16),
            (PASS16 + b"\r\n", PASS16),
            (PASS64, PASS64),
            (PASS65, PASS65),
            (PASS512, PASS512),
            (PASS512 + b"\n", PASS512),
            (PASS512 + b"\r\n", PASS512),
        ]:
            with tempfile.TemporaryDirectory() as d:
                pw_file = write_secret(Path(d) / "pass", data)
                with auth_server(["--requirepass-file", str(pw_file)]) as (port, _):
                    with Client(port) as c:
                        self.assertWrongPass(c.command("AUTH", pw[:-1] + bytes([pw[-1] ^ 1])))
                        self.assertEqual(c.command("AUTH", pw), b"OK")
                        self.assertEqual(c.command("PING"), b"PONG")


class SecretFileValidation(unittest.TestCase):
    def assertRejected(self, path: Path, secret: bytes = PASS16, extra=()):
        port = port_number()
        run = subprocess.run(
            [SERVER, "--port", str(port), "--requirepass-file", str(path), *extra],
            capture_output=True, timeout=5,
        )
        self.assertNotEqual(run.returncode, 0, f"expected rejection for {path}")
        if secret:
            self.assertNotIn(secret, run.stdout + run.stderr)

    def test_rejects_missing_and_bad_modes(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            self.assertRejected(base / "missing")
            for mode in (0o644, 0o640, 0o660, 0o444, 0o604, 0o4600):
                p = write_secret(base / f"m_{oct(mode)}", PASS16, mode=mode)
                self.assertRejected(p)

    def test_rejects_symlink_fifo_hardlink_directory(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            good = write_secret(base / "good", PASS16)
            sym = base / "sym"
            os.symlink(good, sym)
            self.assertRejected(sym)

            fifo = base / "fifo"
            os.mkfifo(fifo, 0o600)
            self.assertRejected(fifo)

            link_a = write_secret(base / "link_a", PASS16)
            link_b = base / "link_b"
            os.link(link_a, link_b)
            self.assertRejected(link_a)
            self.assertRejected(link_b)

            subdir = base / "dir"
            subdir.mkdir(mode=0o700)
            self.assertRejected(subdir)

    def test_rejects_bad_contents(self):
        bad_payloads = [
            b"",
            b"a" * 15,
            b"a" * 15 + b"\n",
            b"a" * 15 + b"\r\n",
            b"a" * 513,
            b"a" * 513 + b"\n",
            b"a" * 514 + b"\r\n",
            b"12345678 12345678",
            b"12345678\t12345678",
            b"12345678\x0012345678",
            b"12345678\x0712345678",
            b"12345678\x7f12345678",
            PASS16 + b"\n\n",
            PASS16 + b"\r",
            PASS16 + b"\r\n\n",
            b"\n" + PASS16,
        ]
        with tempfile.TemporaryDirectory() as d:
            for idx, payload in enumerate(bad_payloads):
                p = write_secret(Path(d) / f"bad_{idx}", payload)
                self.assertRejected(p, secret=payload.strip() if len(payload.strip()) >= 8 else b"")

    def test_rejects_incompatible_cli_flags(self):
        with tempfile.TemporaryDirectory() as d:
            pw_file = write_secret(Path(d) / "pass", PASS16)
            data_dir = Path(d) / "data"
            data_dir.mkdir(mode=0o700)
            for flag in ("--check", "--init-only", "--recover"):
                self.assertRejected(pw_file, extra=("--dir", str(data_dir), flag))
            run = subprocess.run(
                [SERVER, "--port", str(port_number()), "--requirepass-file", ""],
                capture_output=True, timeout=5,
            )
            self.assertNotEqual(run.returncode, 0)


@unittest.skipUnless(REDIS, "requires Redis reference")
class RedisAuthDifferential(unittest.TestCase):
    def test_matches_redis_auth_and_hello_errors(self):
        with tempfile.TemporaryDirectory() as d:
            pw_file = write_secret(Path(d) / "pass", PASS16)
            with redis_auth(REDIS, PASS16) as rport, auth_server(["--requirepass-file", str(pw_file)]) as (pport, _):
                with Client(rport) as r, Client(pport) as p:
                    for cmd, prefix in [
                        (("PING",), b"NOAUTH"),
                        (("GET", "k"), b"NOAUTH"),
                        (("INFO",), b"NOAUTH"),
                        (("HELLO", 3), b"NOAUTH"),
                        (("AUTH", "wrong"), b"WRONGPASS"),
                        (("AUTH", "other", PASS16), b"WRONGPASS"),
                        (("AUTH", "Default", PASS16), b"WRONGPASS"),
                        (("HELLO", 3, "AUTH", "default", "wrong"), b"WRONGPASS"),
                    ]:
                        pr = p.command(*cmd)
                        rr = r.command(*cmd)
                        self.assertIsInstance(pr, Error, f"expected error on {cmd}")
                        self.assertIsInstance(rr, Error, f"expected redis error on {cmd}")
                        self.assertTrue(pr.startswith(prefix), f"ratdis {cmd}: {pr!r}")
                        self.assertTrue(rr.startswith(prefix), f"redis {cmd}: {rr!r}")
                        if cmd != ("HELLO", 3):
                            self.assertEqual(bytes(pr), bytes(rr), f"mismatch on {cmd}")
                    # Authenticate with HELLO 3 AUTH default pw.
                    ph = p.command("HELLO", 3, "AUTH", "default", PASS16)
                    rh = r.command("HELLO", 3, "AUTH", "default", PASS16)
                    self.assertEqual(ph[b"proto"], rh[b"proto"])
                    self.assertEqual(p.command("SET", "k", "v"), r.command("SET", "k", "v"))
                    self.assertEqual(p.command("GET", "k"), r.command("GET", "k"))
                    self.assertEqual(p.command("RESET"), r.command("RESET"))
                    self.assertEqual(bytes(p.command("PING")), bytes(r.command("PING")))
                    self.assertEqual(p.command("AUTH", PASS16), r.command("AUTH", PASS16))
                    self.assertEqual(p.command("PING"), r.command("PING"))
                    self.assertEqual(p.command("RESET"), r.command("RESET"))
                    self.assertEqual(p.command("AUTH", "default", PASS16), r.command("AUTH", "default", PASS16))
                    self.assertEqual(p.command("PING"), r.command("PING"))


if __name__ == "__main__":
    unittest.main()
