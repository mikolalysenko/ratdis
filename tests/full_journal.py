"""Optional 1 GiB journal test. Set RATDIS and pass an explicit scratch directory."""
from argparse import ArgumentParser
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from wire import Client, Error, SERVER, port_number, server

LIMIT = 1 << 30
LAST = b"last value" + b"!" * 4041


class Capacity(unittest.TestCase):
    def check_full(self, port):
        with Client(port) as c:
            result = c.pipeline([
                ("GET", "k"), ("SET", "k", "wrong"), ("SET", "x", "new"),
                ("DEL", "k"), ("GETDEL", "k"), ("UNLINK", "k"), ("DEL", "x"), ("GETDEL", "x"),
                ("GET", "k"), ("GET", "x"), ("STRLEN", "k"), ("TTL", "k"), ("PING",)])
            conditional = c.pipeline([("SET", "k", "no", "NX"), ("SET", "k", "no", "NX", "GET"),
                                      ("SET", "x", "no", "XX"), ("SET", "k", "no", "XX", "GET"),
                                      ("GET", "k")])
        self.assertEqual(conditional[:3], [None, LAST, None])
        self.assertIsInstance(conditional[3], Error)
        self.assertEqual(conditional[3:], [b"OOM journal full", LAST])
        self.assertEqual(result[0], LAST)
        self.assertEqual(result[6:], [0, None, LAST, None, len(LAST), -1, b"PONG"])
        for answer in result[1:6]:
            self.assertIsInstance(answer, Error)
            self.assertEqual(answer, b"OOM journal full")

    def test_capacity(self):
        with tempfile.TemporaryDirectory(dir=self.scratch) as directory:
            path = Path(directory) / "ratdis.wal"
            args = ("--dir", directory, "--compact-at-mib", "0")
            # 16 signature bytes + 262,143 records of 4,096 bytes + 4,080.
            value = bytes(range(256)) * 15 + bytes(range(227))
            start = time.monotonic()
            with server(*args, "--init") as (port, _):
                with Client(port) as c:
                    remaining = 262143
                    while remaining:
                        batch = min(remaining, 128)
                        self.assertEqual(c.pipeline([("SET", "k", value)] * batch), [b"OK"] * batch)
                        remaining -= batch
                    self.assertEqual(path.stat().st_size, LIMIT - 4080)
                    # The data record alone fits. A TTL would also need a 28-byte
                    # clock. Refuse the entire operation without burning that space.
                    self.assertEqual(c.command("SET", "k", LAST, "EX", 60), b"OOM journal full")
                    self.assertEqual(path.stat().st_size, LIMIT - 4080)
                    self.assertEqual(c.command("GET", "k"), value)
                    self.assertEqual(c.command("SET", "k", LAST), b"OK")
                self.assertEqual(path.stat().st_size, LIMIT)
                self.check_full(port)
            print(f"filled and checked in {time.monotonic() - start:.2f}s", flush=True)
            start = time.monotonic()
            with server(*args, startup_timeout=120) as (port, _):
                print(f"reopened in {time.monotonic() - start:.2f}s", flush=True)
                self.check_full(port)
                self.assertEqual(path.stat().st_size, LIMIT)
            with path.open("ab") as f:
                f.write(b"x")
            proc = subprocess.run([SERVER, "--port", str(port_number()), *args],
                                  capture_output=True, timeout=5)
            self.assertGreater(proc.returncode, 0)
            self.assertEqual(path.stat().st_size, LIMIT + 1)
            # Restore the exact old boundary. A default restart compacts it
            # before admitting more writes, with the same last live value.
            with path.open("r+b") as f:
                f.truncate(LIMIT)
            with server("--dir", directory, startup_timeout=120) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "k"), LAST)
                self.assertEqual(path.stat().st_size, 16 + 4080)
                self.assertEqual(c.command("SET", "k", "writable"), b"OK")
            with server("--dir", directory) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "k"), b"writable")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("scratch", type=Path)
    Capacity.scratch = parser.parse_args().scratch
    unittest.main(argv=["full_journal.py"])
