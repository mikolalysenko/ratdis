"""Offline k-fold expansion of one frozen standalone owner."""
import ctypes
import fcntl
import os
from pathlib import Path
import resource
import signal
import struct
import subprocess
import tempfile
import time
import unittest

from test_cache import bucket, colliders
from test_cluster import free_range, moved, slot, slot_keys
from test_initialization import no_space
from test_journal import FRONTIER, boundary, crc32c
from votes import wal
from wire import Client, SERVER, server


def freeze(path):
    st = path.stat()
    return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, path.read_bytes(),
            os.getxattr(path, FRONTIER))


def records(raw):
    pos = 16
    while pos < len(raw):
        at, cell, expiry, n, m, payload, header = struct.unpack_from("<IIQHHII", raw, pos)
        data = raw[pos + 28:pos + 28 + n + m]
        if (pos != at or len(data) != n + m or crc32c(data) != payload or
                crc32c(raw[pos:pos + 24]) != header):
            raise AssertionError(f"invalid record at {pos}")
        yield cell, data[:n], data[n:], expiry
        pos += 28 + n + m


def short_child():
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    # A child containing only the clock fits. A second child containing
    # a live value must stop with only a short stage.
    resource.setrlimit(resource.RLIMIT_FSIZE, (44, 44))


def few_descriptors():
    resource.setrlimit(resource.RLIMIT_NOFILE, (12, 12))


class Split(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, = self.fresh(1)
        self.wal = self.source / "ratdis.wal"

    def fresh(self, n=2):
        return [Path(tempfile.mkdtemp(dir=self.root)) for _ in range(n)]

    def call(self, *args, success=True, inject=None):
        result = subprocess.run([SERVER, *args], preexec_fn=inject,
                                capture_output=True, timeout=12)
        self.assertGreaterEqual(result.returncode, 0, result)
        self.assertEqual(result.returncode == 0, success, result)
        return result.stdout

    def split(self, paths, index=0, count=1, **options):
        before = freeze(self.wal)
        output = self.call("--split", self.source, str(index), str(count), *paths, **options)
        self.assertEqual(freeze(self.wal), before)
        return output

    def check(self, path, index, count, success=True):
        self.call("--dir", path, "--cluster", "2000", str(count),
                  "--port", str(2000 + index), "--check", success=success)

    def test_full_row_binary_contents_expiry_and_restarts(self):
        children = self.fresh(3)
        keys = slot_keys()
        group = colliders(16)
        # Preserve the maximal occupancy of a second bucket in one child.
        pinned = []
        extras = [b"", b"{abc}\x00", b"{}x{y}", b"a{\x00\xff}b", b"\xff" * 512]
        extras += [keys[i] for i in (0, 5461, 5462, 10922, 10923, 16383)]
        occupied = {bucket(k) for k in extras + [b"expires", b"expired", *group]}
        rows = {}
        for i in range(200000):
            k = b"{fixed}" + i.to_bytes(4, "big")
            b = bucket(k)
            if b in occupied:
                continue
            pinned = rows.setdefault(b, [])
            pinned.append(k)
            if len(pinned) == 16:
                break
        self.assertEqual(len(pinned), 16)
        values = {k: k[::-1] for k in extras + group}
        values.update({k: bytes(range(256)) * 16 for k in pinned})
        with server("--dir", self.source, "--init") as (port, _), Client(port) as client:
            self.assertEqual(client.pipeline([("SET", k, v) for k, v in values.items()]),
                             [b"OK"] * len(values))
            values[b"expires"] = b"long"
            self.assertEqual(client.command("SET", "expires", b"long", "PX", 300000), b"OK")
            self.assertEqual(client.command("SET", "expired", "short", "PX", 1), b"OK")
            for key in group[::3]:
                self.assertEqual(client.command("DEL", key), 1)
                del values[key]
        time.sleep(.02)
        # Derive the exact expected physical order from the source image.
        source = {cell: (k, v, t) for cell, k, v, t in records(self.wal.read_bytes()) if cell != 65536}
        message = self.split(children)
        cut = int(message.split()[-2])
        self.assertIn(b"owners 0 through 2 of 3", message)
        self.assertEqual({k: v for k, v, t in source.values() if t > cut}, values)
        seen = {}
        for i, child in enumerate(children):
            path = child / "ratdis.wal"
            raw = path.read_bytes()
            self.assertEqual(raw[:16], wal(3, i))
            self.assertEqual(os.getxattr(path, FRONTIER), boundary(len(raw)))
            self.assertEqual(list(child.iterdir()), [path])
            expected = [(65536, b"", b"", cut)]
            offsets = {}
            for cell, (key, value, deadline) in sorted(source.items()):
                if deadline <= cut or slot(key) * 3 // 16384 != i:
                    continue
                b = cell // 16
                self.assertEqual(b, bucket(key))
                rank = offsets.get(b, 0)
                expected.append((b * 16 + rank, key, value, deadline))
                offsets[b] = rank + 1
                self.assertNotIn(key, seen)
                seen[key] = value
            self.assertEqual(list(records(raw)), expected)
            self.check(child, i, 3)
            self.check(child, (i + 1) % 3, 3, False)
            for _ in range(2):
                base = free_range(3)
                port = base + i
                with server("--dir", child, "--cluster", str(base), "3", port=port), Client(port) as c:
                    for key in [*values, *group[::3], b"expired"]:
                        owner = slot(key) * 3 // 16384
                        answer = values.get(key) if owner == i else moved(slot(key), base + owner)
                        self.assertEqual(c.command("GET", key), answer)
        self.assertEqual(seen, values)
        total = sum((child / "ratdis.wal").stat().st_size for child in children)
        headers = 44 * len(children)
        payload = sum(28 + len(k) + len(v) for k, v in values.items())
        self.assertEqual(total, headers + payload)
        self.assertLessEqual(total, headers + min(self.wal.stat().st_size - 16, 303824896))

    def test_expand_past_byte_boundary_and_to_last_redis_slot(self):
        keys = slot_keys()
        for count in (129, 8192):
            self.source, = self.fresh(1)
            self.wal = self.source / "ratdis.wal"
            idx = count - 1
            port = free_range(1, minimum=idx + 1)
            samples = [keys[(i * 16384 + count * 2 - 1) // (count * 2)]
                       for i in (2 * idx, 2 * idx + 1)]
            with server("--dir", self.source, "--init", "--cluster", str(port - idx),
                        str(count), port=port), Client(port) as c:
                self.assertEqual(c.pipeline([("SET", k, k) for k in samples]), [b"OK"] * 2)
            children = self.fresh()
            self.split(children, idx, count)
            for index, child, key in zip((idx * 2, idx * 2 + 1), children, samples):
                data = (child / "ratdis.wal").read_bytes()
                self.assertEqual(data[:16], wal(count * 2, index))
                self.assertEqual([row[1] for row in records(data)], [b"", key])
                self.check(child, index, count * 2)

    def test_preflight_locks_aliases_and_occupied_names(self):
        a, b = self.fresh()
        with server("--dir", self.source, "--init"):
            self.split([a, b], success=False)
        using = os.open(b, os.O_DIRECTORY)
        try:
            fcntl.flock(using, fcntl.LOCK_EX)
            self.split([a, b], success=False)
        finally:
            os.close(using)
        with self.wal.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.split([a, b], success=False)
        alias = self.root / "symlink"
        alias.symlink_to(b)
        for other in (self.source, a, a / ".." / a.name, alias,
                      f"{alias}/", f"{alias}/.", f"{alias}/../{b.name}", self.root / "missing"):
            self.split([a, other], success=False)
        self.assertFalse(list(b.iterdir()))
        for target in (b, self.source):
            for name in ("ratdis.failed", "ratdis.wal.next", "ratdis.wal.init", "ratdis.mirror",
                         "ratdis.mirror.next", "ratdis.promise", "ratdis.promise.next",
                         "ratdis.retired", "ratdis.retired.next", "ratdis.seed",
                         "ratdis.replica", "ratdis.replica.next"):
                stale = target / name
                stale.touch(mode=0o600)
                stale.write_bytes(b"preserve me")
                self.split([a, b], success=False)
                self.assertEqual(stale.read_bytes(), b"preserve me")
                stale.unlink()
        self.assertFalse(list(a.iterdir()))
        self.call("--dir", b, "--init-only")
        initial = freeze(b / "ratdis.wal")
        self.split([a, b], success=False)
        self.assertEqual(freeze(b / "ratdis.wal"), initial)
        self.assertFalse(list(a.iterdir()))

    def test_bad_layout_and_damaged_or_uncommitted_source(self):
        a, b = self.fresh()
        self.call("--dir", self.source, "--init-only")
        self.split([a], success=False)
        for i, n in ((1, 1), (0, 0), (-1, 1), ("+0", 1), (0, 2), (0, 8193), (65535, 65536)):
            self.split([a, b], i, n, success=False)
        raw = self.wal.read_bytes()
        for broken in (raw + b"tail", raw[:-1], b"x" + raw[1:]):
            self.wal.write_bytes(broken)
            self.split([a, b], success=False)
        self.assertFalse(list(a.iterdir()))
        self.assertFalse(list(b.iterdir()))

    def test_short_write_preserves_verified_earlier_child_and_refuses_retry(self):
        a, b, c = self.fresh(3)
        key = slot_keys()[8000]
        with server("--dir", self.source, "--init") as (port, _), Client(port) as client:
            self.assertEqual(client.command("SET", key, "held"), b"OK")
        self.split([a, b, c], success=False, inject=short_child)
        self.check(a, 0, 3)
        self.check(b, 1, 3, False)
        self.assertFalse((b / "ratdis.wal").exists())
        stage = b / "ratdis.wal.next"
        self.assertEqual(len(stage.read_bytes()), 44)
        saved = freeze(a / "ratdis.wal")
        self.split([a, b, c], success=False)
        self.assertEqual(freeze(a / "ratdis.wal"), saved)
        self.split([c, b], success=False)
        self.assertFalse(list(c.iterdir()))
        self.split(self.fresh(3))

    def test_staging_and_readback_failures_never_publish(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        self.call("--dir", self.source, "--init-only")
        for name, terms in [(b"write", [(2, 16)]), (b"fsetxattr", []), (b"pread64", [(3, 16)]),
                            (b"fsync", []), (b"renameat2", [(4, 1)])]:
            with self.subTest(failure=name):
                a, b = self.fresh()
                self.split([a, b], success=False, inject=no_space(name, *terms))
                self.assertEqual(list(a.iterdir()), [a / "ratdis.wal.next"])
                self.assertFalse(list(b.iterdir()))
                self.check(a, 0, 2, False)

    def test_clock_rollback_cannot_restore_expired_data(self):
        with server("--dir", self.source, "--init") as (port, _), Client(port) as c:
            self.assertEqual(c.command("SET", "persistent", "keep"), b"OK")
            self.assertEqual(c.command("SET", "expired", "gone", "PX", 300000), b"OK")
        # Simulate a source whose last confirmed clock is far ahead of
        # this host. A new clock sample must not fall below that floor.
        floor = 2**63 - 1
        raw = self.wal.read_bytes()
        header = struct.pack("<IIQHHI", len(raw), 65536, floor, 0, 0, crc32c(b""))
        raw += header + struct.pack("<I", crc32c(header))
        self.wal.write_bytes(raw)
        os.setxattr(self.wal, FRONTIER, boundary(len(raw)))
        children = self.fresh()
        self.split(children)
        keys = []
        for i, path in enumerate(children):
            self.check(path, i, 2)
            clock, *rows = records((path / "ratdis.wal").read_bytes())
            self.assertEqual(clock, (65536, b"", b"", floor))
            keys.extend(row[1] for row in rows)
        self.assertEqual(keys, [b"persistent"])

    def test_fatal_signal_between_spills_leaves_only_whole_children(self):
        # Force the third child to spill a full 16-way bucket, then hit
        # SIGXFSZ at exactly the first byte of a later write on that inode.
        keys = []
        i = 0
        while len(keys) < 16:
            key = b"{foo}" + i.to_bytes(4, "big")
            if bucket(key) == 0:
                keys.append(key)
            i += 1
        last = b"{foo}tail"
        self.assertGreater(bucket(last), 0)
        self.assertEqual(slot(last) * 3 // 16384, 2)
        value = b"X" * 4096
        limit = 44 + sum(28 + len(k) + len(value) for k in keys)

        def interrupt():
            signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

        with server("--dir", self.source, "--init") as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("SET", k, value) for k in [*keys, last]]), [b"OK"] * 17)
        a, b, c = self.fresh(3)
        before = freeze(self.wal)
        result = subprocess.run([SERVER, "--split", self.source, "0", "1", a, b, c],
                                preexec_fn=interrupt, capture_output=True, timeout=12)
        self.assertEqual(result.returncode, -signal.SIGXFSZ, result)
        self.assertEqual(freeze(self.wal), before)
        self.check(a, 0, 3)
        self.check(b, 1, 3)
        self.check(c, 2, 3, False)
        self.assertFalse((c / "ratdis.wal").exists())
        self.assertEqual((c / "ratdis.wal.next").stat().st_size, limit)
        rebuilt = self.fresh(3)
        self.split(rebuilt)
        self.check(rebuilt[2], 2, 3)
        data = (rebuilt[2] / "ratdis.wal").read_bytes()
        self.assertEqual([r[1] for r in records(data)], [b"", *keys, last])

    def test_large_fanout_with_low_descriptor_limit(self):
        self.call("--dir", self.source, "--init-only")
        children = self.fresh(40)
        self.split(children, inject=few_descriptors)
        for i, path in enumerate(children):
            raw = (path / "ratdis.wal").read_bytes()
            self.assertEqual(raw[:16], wal(40, i))
            self.assertEqual(len(raw), 44)
