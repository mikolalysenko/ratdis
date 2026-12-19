"""Exercise the installed readiness check and its failure modes."""
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from wire import port_number, server

PROBE = Path(__file__).resolve().parents[1] / "deploy" / "probe.py"


def check(port, *flags):
    return subprocess.run([sys.executable, "-IB", str(PROBE), "--port", str(port), *flags],
                          capture_output=True, text=True, timeout=5)


@contextmanager
def fixture(pieces, delay=0):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)

        def respond():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(1)
                conn.recv(1024)
                for block in pieces:
                    try:
                        conn.sendall(block)
                    except (ConnectionError, TimeoutError):
                        break
                    time.sleep(delay)
        worker = threading.Thread(target=respond, daemon=True)
        worker.start()
        try:
            yield listener.getsockname()[1]
        finally:
            worker.join(timeout=4)
            if worker.is_alive():
                raise TimeoutError("probe did not close its connection")


class Readiness(unittest.TestCase):
    def test_volatile_and_storage_mismatch(self):
        with server() as (port, _):
            p = check(port, "--storage", "volatile", "--mode", "standalone")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("ratdis_up 1\n", p.stdout)
            self.assertIn('ratdis_storage_info{mode="volatile"} 1\n', p.stdout)
            self.assertNotIn("ratdis_wal_bytes", p.stdout)
            for args in [("--storage", "quorum"), ("--mode", "cluster")]:
                p = check(port, *args)
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertEqual(p.stdout, "ratdis_up 0\n")

    def test_local_and_cluster(self):
        with tempfile.TemporaryDirectory() as d:
            with server("--dir", d, "--init") as (port, _):
                p = check(port, "--storage", "local", "--wait", "1")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("ratdis_wal_bytes 16\n", p.stdout)
                self.assertIn("ratdis_wal_limit 1073741824\n", p.stdout)
            base = port_number()
            with server("--cluster", str(base), "2", port=base):
                p = check(base, "--mode", "cluster")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("ratdis_cluster_enabled 1\n", p.stdout)

    def test_reply_framing_and_wrong_service(self):
        body = (b"server_name:ratdis\r\nloading:0\r\nredis_version:test\r\n"
                b"ratdis_storage:volatile\r\ncluster_enabled:0\r\n")
        with fixture([b"+PO", b"NG\r\n$", str(len(body)).encode(), b"\r\n", body, b"\r\n"], .005) as port:
            self.assertEqual(check(port).returncode, 0)
        for bad in (b"+PONG\r\n$8193\r\n", b"+PONG\r\n$4\r\noops\r\n",
                    b"+PONG\r\n$90\r\nshort", b"-ERR wrong service\r\n"):
            with self.subTest(reply=bad), fixture([bad]) as port:
                p = check(port)
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertEqual(p.stdout, "ratdis_up 0\n")

    def test_deadline_and_refusal(self):
        with fixture([b"+", b"P", b"O", b"N", b"G", b"\r", b"\n"] * 2, .05) as port:
            p = check(port, "--timeout", ".12")
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertTrue("expired" in p.stderr or "timed out" in p.stderr, p.stderr)
        p = check(port_number(), "--wait", ".2", "--timeout", ".1")
        self.assertEqual(p.returncode, 1, p.stderr)
        for bad in ("nan", "inf", "0", "-1"):
            self.assertEqual(check(port, "--timeout", bad).returncode, 2)
