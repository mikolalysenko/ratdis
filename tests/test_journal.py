from contextlib import ExitStack
import ctypes
import errno
import os
from pathlib import Path
import random
import resource
import signal
import struct
import subprocess
import tempfile
import threading
import time
import unittest

from test_cache import colliders
from wire import Client, SERVER, frame, port_number, reply, running, server


def crc32c(data):
    state = 0xffffffff
    for byte in data:
        state ^= byte
        for _ in range(8):
            state = (state >> 1) ^ (0x82f63b78 if state & 1 else 0)
    return state ^ 0xffffffff


FRONTIER = "user.ratdis.frontier"


def boundary(end):
    marker = b"RDEND001" + struct.pack("<I", end)
    return marker + struct.pack("<I", crc32c(marker))


class Argument(ctypes.Structure):
    _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                ("a", ctypes.c_uint64), ("b", ctypes.c_uint64)]


def fail_syscall(name, *, equals=None, not_equals=None, error_code=errno.EIO):
    # Applied only in this test's child before exec. All other calls retain
    # their normal behavior.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                           ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Argument)]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.restype = None
    number = lib.seccomp_syscall_resolve_name(name)
    allow, error = 0x7fff0000, 0x00050000 | error_code
    ctx = lib.seccomp_init(allow)
    if not ctx or number < 0:
        raise RuntimeError(f"libseccomp could not resolve {name}")
    # SCMP_CMP_EQ = 4. Select a precise offset or length without relying
    # on a particular assignment of descriptor numbers in the child.
    args = [Argument(index, 4, value, 0) for index, value in equals or ()]
    # SCMP_CMP_NE = 1 can exempt an independently identified live file.
    args.extend(Argument(index, 1, value, 0) for index, value in not_equals or ())
    filters = (Argument * len(args))(*args)
    if lib.seccomp_rule_add_array(ctx, error, number, len(args), filters) or lib.seccomp_load(ctx):
        raise RuntimeError(f"could not install failure rule for {name}")
    lib.seccomp_release(ctx)


def fail_sync():
    fail_syscall(b"fdatasync")


def cap_file_size():
    # A short write followed by EFBIG, without needing an actual full disk.
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (32, 32))


class Journal(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.args = ["--dir", self.directory]
        self.create = [*self.args, "--init"]
        self.path = Path(self.directory) / "ratdis.wal"

    def refuse(self, *extra, port=None):
        result = subprocess.run([SERVER, "--port", str(port or port_number()), *self.args, *extra],
                                capture_output=True, timeout=3)
        # Refusing a corrupt journal should exit cleanly, not die by signal.
        self.assertGreater(result.returncode, 0, result)
        self.assertTrue(result.stderr)

    def recover(self):
        self.refuse()
        before = self.path.stat().st_ino
        self.assertTrue(self.path.with_suffix(".failed").is_file())
        result = subprocess.run([SERVER, *self.args, "--recover"], capture_output=True, timeout=4)
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(self.path.with_suffix(".failed").exists())
        self.assertNotEqual(self.path.stat().st_ino, before)

    def test_exact_record_format(self):
        self.assertEqual(crc32c(b"123456789"), 0xe3069283)
        key = b"k\0\r\n"
        values = [b"before", bytes(range(256)) * 16, b""]
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("set", key, values[0]), ("set", key, values[1]),
                                         ("del", key)]), [b"OK", b"OK", 1])
        tag = b"RATDIS01" + bytes([1, 0, 16, 12])
        expected = tag + struct.pack("<I", crc32c(tag))
        # Calculate the single key's physical bucket without consulting the WAL.
        h = 14695981039346656037
        for byte in key:
            h = ((h ^ byte) * 1099511628211) & ((1 << 64) - 1)
        cell = ((h ^ (h >> 32)) % 4096) * 16
        for value, deadline in zip(values, [2**64-1, 2**64-1, 0]):
            body = key + value
            head = struct.pack("<IIQHHI", len(expected), cell, deadline, len(key),
                               len(value), crc32c(body))
            expected += head + struct.pack("<I", crc32c(head)) + body
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(os.getxattr(self.path, FRONTIER), boundary(len(expected)))

    def test_replay_window_boundaries(self):
        # 14 full records leave 632 bytes in a 64 KiB read. The fifteenth
        # straddles that boundary. Exercise a second overlap and a short end.
        keys = [bytes([i]) * 512 for i in range(32)]
        values = [bytes([255 - i]) * 4096 for i in range(32)]
        values[-1] = b"last"
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", k, v) for k, v in zip(keys, values)]), [b"OK"] * 32)
        saved = self.path.read_bytes()
        self.assertEqual(len(saved), 16 + 31 * 4636 + 28 + 512 + 4)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", k) for k in keys]), values)
        for at in [14 * 4636, 65535, 65536, 28 * 4636, len(saved) - 17]:
            data = bytearray(saved)
            data[16 + at] ^= 0x80
            self.path.write_bytes(data)
            self.refuse("--check")
        self.path.write_bytes(saved)
        denied = subprocess.run([SERVER, *self.args, "--check"], capture_output=True, timeout=4,
                                preexec_fn=lambda: fail_syscall(b"pread64"))
        self.assertGreater(denied.returncode, 0, denied)
        self.assertEqual(self.path.read_bytes(), saved)

    def test_copy_failure_never_replaces_the_committed_inode(self):
        # 4 KiB records give replay offsets 16, 65552, ... . The new
        # generation instead reads whole pages starting at 0 and 65536.
        value = bytes(range(251)) * 16 + b"x" * 51
        self.assertEqual(28 + 1 + len(value), 4096)
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", "k", value)] * 20), [b"OK"] * 20)
        saved = self.path.read_bytes()
        ino = self.path.stat().st_ino
        stage = self.path.with_name("ratdis.wal.next")
        for call, filters, copied in [(b"pread64", [(3, 65536)], 65536),
                                     (b"write", [(2, len(saved) - 65536)], 65536),
                                     (b"fsetxattr", [], len(saved)),
                                     (b"fsync", [], len(saved)),
                                     (b"renameat2", [], len(saved))]:
            with self.subTest(call=call):
                result = subprocess.run([SERVER, *self.args, "--port", str(port_number())],
                                        preexec_fn=lambda: fail_syscall(call, equals=filters),
                                        timeout=6, capture_output=True)
                self.assertGreater(result.returncode, 0, result)
                self.assertEqual(self.path.stat().st_ino, ino)
                self.assertEqual(self.path.read_bytes(), saved)
                self.assertEqual(os.getxattr(self.path, FRONTIER), boundary(len(saved)))
                self.assertEqual(stage.read_bytes(), saved[:copied])
                stage.unlink()  # Isolate the next injection from cleanup IO.
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertNotEqual(self.path.stat().st_ino, ino)
            self.assertEqual(c.command("GET", "k"), value)

    def test_crash_binary_overwrite_delete_and_deadline(self):
        with server(*self.create) as (port, proc), Client(port) as client:
            answers = client.pipeline([
                ("set", b"", b"x"), ("set", b"", b"\0\r\n"),
                ("set", "b", "remove"), ("del", "b"),
                ("set", "c", "temporary", "PX", 150),
                ("set", "d", "persistent", "EX", 60),
                ("get", b"")])
            self.assertEqual(answers, [b"OK", b"OK", b"OK", 1, b"OK", b"OK", b"\0\r\n"])
            proc.kill()
        time.sleep(.18)
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.pipeline([("get", k) for k in ("", "b", "c", "d")]),
                             [b"\0\r\n", None, None, b"persistent"])
            self.assertEqual(client.command("SET", b"", b"fresh"), b"OK")
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.command("GET", b""), b"fresh")

    def test_replaying_reused_positions(self):
        keys = colliders(18)
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", k, k) for k in keys[:16]]), [b"OK"] * 16)
            self.assertEqual(c.command("SET", keys[0], "short", "PX", 25), b"OK")
            time.sleep(.05)
            # The expired position comes before a later matching key. Updating
            # that key must preserve the hole for the next insertion.
            self.assertEqual(c.pipeline([("DEL", keys[0]), ("SET", keys[15], "fresh"),
                                         ("SET", keys[16], "reuse"), ("DEL", keys[3]),
                                         ("SET", keys[17], "last")]),
                             [0, b"OK", b"OK", 1, b"OK"])
        expected = keys[:15] + [b"fresh", b"reuse", b"last"]
        expected[0] = expected[3] = None
        for _ in range(2):
            with server(*self.args) as (port, _), Client(port) as c:
                self.assertEqual(c.pipeline([("GET", k) for k in keys]), expected)
                self.assertTrue(c.command("SET", keys[0], "full").startswith(b"OOM"))

    def test_every_cut_of_tail(self):
        with server(*self.create) as (port, _), Client(port) as client:
            self.assertEqual(client.command("SET", "k", "before"), b"OK")
            prev = self.path.read_bytes()
            self.assertEqual(client.command("SET", "k", "after"), b"OK")
        full = self.path.read_bytes()
        self.assertGreater(len(full), len(prev))
        for size in range(len(prev), len(full) + 1):
            with self.subTest(size=size):
                self.path.write_bytes(full[:size])
                # Crash before the boundary update, even for a full-length write.
                os.setxattr(self.path, FRONTIER, boundary(len(prev)))
                with server(*self.args) as (port, _), Client(port) as client:
                    self.assertEqual(client.command("GET", "k"), b"before")
                    self.assertEqual(self.path.read_bytes(), prev)
                    self.assertEqual(client.command("SET", "k", "resumed"), b"OK")
        with server(*self.args) as (port, _), Client(port) as client:
            self.assertEqual(client.command("GET", "k"), b"resumed")

    def test_full_zeroed_tail_and_acked_truncation(self):
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "keep"), b"OK")
        data = self.path.read_bytes()
        for suffix in (bytes(8192), data[16:], bytes(512) + data[16:]):
            self.path.write_bytes(data + suffix)
            self.refuse("--check")
            with server(*self.args) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "k"), b"keep")
                self.assertEqual(self.path.read_bytes(), data)
        for n in range(16, len(data)):
            self.path.write_bytes(data[:n])
            self.refuse()
            self.refuse("--recover")
            self.assertEqual(self.path.read_bytes(), data[:n])

    def test_missing_bad_and_misaligned_boundary(self):
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "v"), b"OK")
        size = self.path.stat().st_size
        os.removexattr(self.path, FRONTIER)
        self.refuse()
        self.refuse("--recover")
        good = boundary(size)
        corrupt = [good[:i] + bytes([good[i] ^ 1]) + good[i+1:] for i in range(len(good))]
        for broken in [*corrupt, boundary(0), boundary(size+1), boundary(size-1), good[:-1], good+b"x"]:
            os.setxattr(self.path, FRONTIER, broken)
            self.refuse()
            self.refuse("--recover")

    def test_complete_corruption_fails_closed(self):
        with server(*self.create) as (port, _), Client(port) as client:
            self.assertEqual(client.command("SET", "key", "value"), b"OK")
        full = self.path.read_bytes()
        for i in range(len(full)):
            with self.subTest(offset=i):
                damaged = bytearray(full)
                damaged[i] ^= 0x01
                self.path.write_bytes(damaged)
                self.refuse()
                self.assertEqual(self.path.read_bytes(), damaged)

    def test_invalid_metadata_even_with_intact_checksums(self):
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "foo", "bar"), b"OK")
        valid = self.path.read_bytes()
        # The fixed header is present and its CRC is correct in each case.
        # An invalid size must never be treated as a torn body and truncated.
        for at, fmt, number in [(0, "<I", 17), (4, "<I", 65536), (8, "<Q", 2**63),
                                (8, "<Q", 0), (16, "<H", 513), (18, "<H", 4097)]:
            with self.subTest(at=at, number=number):
                changed = bytearray(valid)
                struct.pack_into(fmt, changed, 16 + at, number)
                struct.pack_into("<I", changed, 40, crc32c(changed[16:40]))
                self.path.write_bytes(changed)
                self.refuse()
                self.assertEqual(self.path.read_bytes(), changed)
        # "foo" hashes to slot 12182 on owner 1. Moving its otherwise
        # correct record into owner 0's log is also an error.
        tag = b"RATDIS01" + bytes([2, 0, 16, 12])
        changed = tag + struct.pack("<I", crc32c(tag)) + valid[16:]
        self.path.write_bytes(changed)
        port = port_number()
        self.refuse("--cluster", str(port), "2", port=port)
        self.assertEqual(self.path.read_bytes(), changed)

    def test_record_reordering_is_not_a_torn_append(self):
        with server(*self.create) as (port, _), Client(port) as client:
            before = self.path.read_bytes()
            self.assertEqual(client.command("SET", "k", "one"), b"OK")
            middle = self.path.read_bytes()
            self.assertEqual(client.command("SET", "k", "two"), b"OK")
        full = self.path.read_bytes()
        self.path.write_bytes(before + full[len(middle):] + middle[len(before):])
        self.refuse()

    def test_restart_needs_the_original_log(self):
        self.refuse()
        self.assertFalse(self.path.exists())
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "k", "saved"), b"OK")
        original = self.path.read_bytes()
        self.refuse("--init")
        self.assertEqual(self.path.read_bytes(), original)
        for size in (0, 1, 15):
            self.path.write_bytes(original[:size])
            self.refuse()
            self.refuse("--init")
            self.assertEqual(self.path.read_bytes(), original[:size])
        self.path.write_bytes(original)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.command("GET", "k"), b"saved")

    def test_lock_and_symlink(self):
        with server(*self.create) as (port, _), Client(port) as client:
            self.refuse()
            self.assertEqual(client.command("PING"), b"PONG")
        real = self.path.with_suffix(".real")
        self.path.rename(real)
        self.path.symlink_to(real)
        self.refuse()

    # REVIEW(claude): This injects an errno on a healthy disk. A failed block write or
    # flush under ext4, followed by power loss, is covered by tests/disk in a QEMU
    # guest. The hosted workflow runs that harness when its disk, soak or release
    # inputs are selected, and not on an ordinary check.
    def test_sync_failure_withholds_dependent_read(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        with server(*self.create) as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "before", "stable"), b"OK")
        old = self.path.read_bytes()
        port = port_number()
        argv = [SERVER, "--port", str(port), *self.args]
        with running(argv, port, preexec_fn=fail_sync) as proc, Client(port) as c:
            self.assertEqual(c.command("GET", "before"), b"stable")
            c.sock.sendall(frame("SET", "after", "uncertain") + frame("GET", "after"))
            self.assertEqual(c.file.read(1), b"")
            self.assertGreater(proc.wait(timeout=3), 0)
        # The bytes are visible through the kernel cache but the committed
        # boundary must not have advanced. An automatic restart is refused.
        data = self.path.read_bytes()
        self.assertTrue(data.startswith(old))
        self.assertEqual(len(data) - len(old), 28 + len("afteruncertain"))
        self.assertEqual(os.getxattr(self.path, FRONTIER), boundary(len(old)))
        self.recover()
        self.assertEqual(self.path.read_bytes(), old)
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("GET", "before"), ("GET", "after")]), [b"stable", None])

    def test_joint_short_write_releases_no_replies(self):
        port = port_number()
        argv = [SERVER, "--port", str(port), *self.create]
        with running(argv, port, preexec_fn=cap_file_size) as proc, ExitStack() as stack:
            peers = [stack.enter_context(Client(port)) for _ in range(8)]
            for c in peers:
                self.assertEqual(c.command("PING"), b"PONG")
            # Queue one failing batch while the owner is stopped. A staged
            # value must never reach the socket, even via another connection.
            proc.send_signal(signal.SIGSTOP)
            _, status = os.waitpid(proc.pid, os.WUNTRACED)
            self.assertTrue(os.WIFSTOPPED(status))
            for i, c in enumerate(peers):
                c.sock.sendall(frame("SET", "shared", i) + frame("GET", "shared"))
            proc.send_signal(signal.SIGCONT)
            self.assertGreater(proc.wait(timeout=3), 0)
            for c in peers:
                try:
                    self.assertEqual(c.file.read(1), b"")
                except ConnectionResetError:
                    pass  # kernel discarded unread input when the owner exited
        self.recover()
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", "shared"))

    def test_kill_with_concurrent_pipelines(self):
        streams, count = 8, 256
        keys = [[f"key:{i}:{j}" for j in range(count)] for i in range(streams)]
        values = [bytes([i]) * 256 for i in range(streams)]
        with server(*self.create) as (port, proc), ExitStack() as stack:
            peers = [stack.enter_context(Client(port)) for _ in range(streams)]
            for c, names, v in zip(peers, keys, values):
                c.sock.sendall(b"".join(frame("set", k, v) for k in names))
            # Know a nonempty prefix on every connection, kill without
            # draining the rest, then count all replies that made it out.
            observed = []
            for c in peers:
                self.assertEqual(reply(c.file), b"OK")
                observed.append(1)
            proc.kill()
            proc.wait(timeout=3)
            for i, c in enumerate(peers):
                try:
                    while observed[i] < count:
                        self.assertEqual(reply(c.file), b"OK")
                        observed[i] += 1
                except (EOFError, ConnectionResetError):
                    pass
        with server(*self.args) as (port, _), Client(port) as c:
            for names, v, acknowledged in zip(keys, values, observed):
                results = c.pipeline([("GET", k) for k in names])
                survived = results.count(v)
                self.assertGreaterEqual(survived, acknowledged)
                self.assertEqual(results, [v] * survived + [None] * (count - survived))

    def test_short_write_no_acknowledgement(self):
        port = port_number()
        argv = [SERVER, "--port", str(port), *self.create]
        with running(argv, port, preexec_fn=cap_file_size) as proc, Client(port) as c:
            c.sock.sendall(frame("SET", "k", "uncommitted") + frame("GET", "k"))
            self.assertEqual(c.file.read(1), b"")
            self.assertGreater(proc.wait(timeout=3), 0)
        self.assertEqual(self.path.stat().st_size, 32)
        self.recover()
        with server(*self.args) as (port, _), Client(port) as c:
            self.assertIsNone(c.command("GET", "k"))
            self.assertEqual(c.command("SET", "k", "new"), b"OK")

    def test_multibyte_corruption_fuzz_fails_closed(self):
        rng = random.Random(20261219)
        with server(*self.create) as (port, _), Client(port) as c:
            c.pipeline([
                ("SET", b"k0", b"v0" * 64),
                ("SET", b"k1\x00", bytes(range(256)) * 2, "PX", 60000),
                ("SET", b"k2", b"middle" * 50),
                ("DEL", b"k0"),
                ("SET", b"k3\r\n", b"payload" * 80),
            ])
            mid = self.path.read_bytes()
            c.pipeline([
                ("SET", b"k4", b"after-mid" * 40),
                ("SET", b"k5", b"tail" * 32, "PX", 60000),
            ])
        saved = self.path.read_bytes()
        self.assertGreater(len(saved), len(mid) + 128)
        good_mark = os.getxattr(self.path, FRONTIER)

        # Build deterministic multi-byte corruption corpus.
        cases = []
        # 1. Random multi-byte flips (2..16 distinct offsets).
        for i in range(15):
            buf = bytearray(saved)
            k = rng.randint(2, 16)
            for pos in rng.sample(range(len(saved)), k):
                buf[pos] ^= rng.randint(1, 255)
            cases.append((f"multiflip-{i}", bytes(buf)))
        # 2. Zeroed blocks of various lengths across header, record edges, and body.
        for size in (1, 8, 16, 28, 32, 64, 128, 512):
            start = rng.randrange(0, len(saved) - size)
            buf = bytearray(saved)
            buf[start:start + size] = b"\x00" * size
            cases.append((f"zero-{size}", bytes(buf)))
        # 3. Swapped chunks (16, 28, 32, 64 bytes) and swapped record regions.
        for size in (16, 28, 32, 64):
            a = rng.randrange(0, len(saved) // 2 - size)
            b = rng.randrange(len(saved) // 2, len(saved) - size)
            buf = bytearray(saved)
            buf[a:a + size], buf[b:b + size] = buf[b:b + size], buf[a:a + size]
            cases.append((f"swap-{size}", bytes(buf)))
        # 4. Truncated offsets while frontier still claims full length.
        for cut in (0, 1, 15, 16, 44, len(mid), len(saved) - 64, len(saved) - 28, len(saved) - 16, len(saved) - 1):
            cases.append((f"trunc-{cut}", saved[:cut]))
        # 5. Torn 16..64 byte write windows inside the committed prefix.
        for i in range(10):
            win = rng.randint(16, 64)
            start = rng.randrange(0, len(saved) - win)
            buf = bytearray(saved)
            fill = rng.choice([b"\x00" * win, b"\xff" * win, rng.randbytes(win)])
            buf[start:start + win] = fill
            cases.append((f"torn-committed-{i}-{win}", bytes(buf)))

        for idx, (label, damaged) in enumerate(cases):
            with self.subTest(case=label):
                self.path.write_bytes(damaged)
                os.setxattr(self.path, FRONTIER, good_mark)
                self.refuse("--check")
                self.assertEqual(self.path.read_bytes(), damaged)
                self.refuse()
                self.assertEqual(self.path.read_bytes(), damaged)
                if idx % 5 == 0:
                    self.refuse("--recover")
                    self.assertEqual(self.path.read_bytes(), damaged)

        # 6. Torn 16..64 byte uncommitted tails past FRONTIER=mid: --check must refuse,
        #    normal startup must discard only the torn tail and preserve exact committed prefix.
        mid_mark = boundary(len(mid))
        tail_bytes = saved[len(mid):]
        for win in (16, 23, 32, 48, 64):
            with self.subTest(torn_tail=win):
                damaged = mid + tail_bytes[:win]
                self.path.write_bytes(damaged)
                os.setxattr(self.path, FRONTIER, mid_mark)
                self.refuse("--check")
                self.assertEqual(self.path.read_bytes(), damaged)
                with server(*self.args) as (port, _), Client(port) as c:
                    self.assertEqual(c.command("GET", b"k3\r\n"), b"payload" * 80)
                    self.assertIsNone(c.command("GET", b"k4"))
                    self.assertEqual(self.path.read_bytes(), mid)

    def test_cross_client_causal_persistence_under_sigkill(self):
        rng = random.Random(8842)
        with server(*self.create) as (port, proc), Client(port) as c:
            self.assertEqual(c.command("PING"), b"PONG")
            proc.kill()
            proc.wait(timeout=3)

        # Variant 1: A writes k1 and receives +OK; B waits for +OK, reads k1, writes k2;
        # kill server around B's write. Restart must guarantee: k2 survives => k1 survives,
        # and A's acked k1 must always survive.
        for round_idx in range(12):
            k1 = f"causal:a:{round_idx}".encode()
            k2 = f"causal:b:{round_idx}".encode()
            v1 = rng.randbytes(64)
            v2 = rng.randbytes(64)
            a_acked = threading.Event()
            b_saw_v1 = threading.Event()
            a_done = {"ok": False}
            b_done = {"k2_ok": False, "err": None}

            with server(*self.args) as (port, proc), Client(port) as a, Client(port) as b:
                def run_a():
                    try:
                        if a.command("SET", k1, v1) == b"OK":
                            a_done["ok"] = True
                    except (OSError, EOFError):
                        pass
                    finally:
                        a_acked.set()

                def run_b():
                    try:
                        a_acked.wait(timeout=5)
                        if not a_done["ok"]:
                            return
                        got = b.command("GET", k1)
                        if got != v1:
                            b_done["err"] = (got, v1)
                            return
                        b_saw_v1.set()
                        if b.command("SET", k2, v2) == b"OK":
                            b_done["k2_ok"] = True
                    except (OSError, EOFError):
                        pass

                ta = threading.Thread(target=run_a)
                tb = threading.Thread(target=run_b)
                ta.start()
                tb.start()
                if b_saw_v1.wait(timeout=5):
                    time.sleep(rng.random() * 0.001)
                proc.kill()
                proc.wait(timeout=3)
                ta.join(timeout=3)
                tb.join(timeout=3)

            self.assertIsNone(b_done["err"], (round_idx, b_done["err"]))
            with server(*self.args) as (port, _), Client(port) as check:
                got1, got2 = check.pipeline([("GET", k1), ("GET", k2)])
                if a_done["ok"]:
                    self.assertEqual(got1, v1, (round_idx, "acked k1 lost"))
                if got2 == v2:
                    self.assertEqual(got1, v1, (round_idx, "causal violation: k2 survived without k1"))
                if b_done["k2_ok"]:
                    self.assertEqual(got2, v2, (round_idx, "acked k2 lost"))

        # Variant 2: 3-client causal chain A->B->C where kill hits concurrently without waiting.
        for round_idx in range(12):
            keys = [f"chain:{round_idx}:{i}".encode() for i in range(3)]
            vals = [rng.randbytes(48) for _ in range(3)]
            ready = threading.Barrier(4, timeout=5)
            acked = [False, False, False]

            with server(*self.args) as (port, proc), ExitStack() as stack:
                clients = [stack.enter_context(Client(port)) for _ in range(3)]

                def hop(idx):
                    try:
                        ready.wait(timeout=5)
                        if idx > 0:
                            if clients[idx].command("GET", keys[idx - 1]) != vals[idx - 1]:
                                return
                        if clients[idx].command("SET", keys[idx], vals[idx]) == b"OK":
                            acked[idx] = True
                    except (OSError, EOFError):
                        pass

                threads = [threading.Thread(target=hop, args=(i,)) for i in range(3)]
                for t in threads:
                    t.start()
                ready.wait(timeout=5)
                time.sleep(rng.random() * 0.002)
                proc.kill()
                proc.wait(timeout=3)
                for t in threads:
                    t.join(timeout=3)

            with server(*self.args) as (port, _), Client(port) as check:
                got = check.pipeline([("GET", k) for k in keys])
                for i in range(3):
                    if acked[i]:
                        self.assertEqual(got[i], vals[i], (round_idx, i, "acked write lost"))
                if got[2] == vals[2]:
                    self.assertEqual(got[1], vals[1], (round_idx, "chain violation 2->1"))
                if got[1] == vals[1]:
                    self.assertEqual(got[0], vals[0], (round_idx, "chain violation 1->0"))
