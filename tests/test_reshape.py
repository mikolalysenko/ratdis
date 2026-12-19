"""Offline arbitrary N -> M expansion across one or two adjacent owners."""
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

from test_cache import bucket
from test_cluster import free_range, moved, slot, slot_keys
from test_initialization import no_space
from test_journal import FRONTIER, boundary, crc32c
from test_split import freeze, records
from votes import wal
from wire import Client, SERVER, server


def edge(n, i):
    return (i * 16384 + n - 1) // n


def owner(s, n):
    return s * n // 16384


def parents(old, new, child):
    lo = edge(new, child)
    hi = edge(new, child + 1) - 1
    a = owner(lo, old)
    b = owner(hi, old)
    return (a,) if a == b else (a, b)


def find_tag(old, new, src, child):
    i = 0
    while True:
        tag = f"r{i}".encode()
        s = slot(tag)
        if owner(s, old) == src and owner(s, new) == child:
            return tag
        i += 1


def tagged_colliders(tag, target_bucket, count):
    prefix = b"{" + tag + b"}"
    found = []
    i = 0
    while len(found) < count:
        candidate = prefix + i.to_bytes(4, "big")
        if bucket(candidate) == target_bucket:
            found.append(candidate)
        i += 1
    return found


def short_child():
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (44, 44))


class Reshape(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def fresh(self, n=1):
        return [Path(tempfile.mkdtemp(dir=self.root)) for _ in range(n)]

    def call(self, *args, success=True, inject=None):
        result = subprocess.run([SERVER, *args], preexec_fn=inject,
                                capture_output=True, timeout=20)
        self.assertGreaterEqual(result.returncode, 0, result)
        self.assertEqual(result.returncode == 0, success, result)
        return result.stdout, result.stderr

    def check_owner(self, path, index, count, success=True):
        args = ["--dir", path, "--port", str(2000 + index), "--check"]
        if count > 1:
            args = ["--dir", path, "--cluster", "2000", str(count),
                    "--port", str(2000 + index), "--check"]
        self.call(*args, success=success)

    def populate_cluster(self, count, items, ttl_items=(), expired_items=(), deleted_keys=()):
        dirs = self.fresh(count)
        base = free_range(count)
        for i in range(count):
            mine = [(k, v) for k, v in items.items() if owner(slot(k), count) == i]
            mine_ttl = [(k, v, px) for k, v, px in ttl_items if owner(slot(k), count) == i]
            mine_exp = [(k, v) for k, v in expired_items if owner(slot(k), count) == i]
            mine_del = [k for k in deleted_keys if owner(slot(k), count) == i]
            opts = ["--dir", dirs[i], "--init"]
            if count > 1:
                opts += ["--cluster", str(base), str(count)]
            with server(*opts, port=base + i), Client(base + i) as c:
                if mine:
                    self.assertEqual(c.pipeline([("SET", k, v) for k, v in mine]),
                                     [b"OK"] * len(mine))
                for k, v, px in mine_ttl:
                    self.assertEqual(c.command("SET", k, v, "PX", px), b"OK")
                for k, v in mine_exp:
                    self.assertEqual(c.command("SET", k, v, "PX", 1), b"OK")
                for k in mine_del:
                    self.assertEqual(c.command("SET", k, b"temp"), b"OK")
                    self.assertEqual(c.command("DEL", k), 1)
        return dirs

    def expand_and_verify(self, old, new, items, ttl_items=(), expired_items=(), deleted_keys=()):
        srcs = self.populate_cluster(old, items, ttl_items, expired_items, deleted_keys)
        if expired_items:
            time.sleep(0.02)
        src_frozen = [freeze(d / "ratdis.wal") for d in srcs]
        src_records = [
            {cell: (k, v, t) for cell, k, v, t in records((d / "ratdis.wal").read_bytes())
             if cell != 65536}
            for d in srcs
        ]
        live_expected = dict(items)
        for k, v, _ in ttl_items:
            live_expected[k] = v
        all_absent = [k for k, _ in expired_items] + list(deleted_keys)

        dests = self.fresh(new)
        seen = {}
        one_count = 0
        two_count = 0
        for child in range(new):
            ps = parents(old, new, child)
            if len(ps) == 1:
                one_count += 1
            else:
                two_count += 1
            src_paths = [srcs[p] for p in ps]
            out, _ = self.call("--reshape-check", str(old), str(new), str(child), *src_paths)
            check_cut = int(out.split(b" at ")[1].split(b" ms")[0])
            expected_live = [k for k in live_expected if owner(slot(k), new) == child]
            self.assertIn(f"({len(expected_live)} live keys".encode(), out)
            self.assertFalse(list(dests[child].iterdir()))

            out, _ = self.call("--reshape", str(old), str(new), str(child), *src_paths, dests[child])
            cut = int(out.split(b" at ")[1].split(b" ms")[0])
            self.assertGreaterEqual(cut, check_cut)
            for p in ps:
                self.assertEqual(freeze(srcs[p] / "ratdis.wal"), src_frozen[p])

            path = dests[child] / "ratdis.wal"
            raw = path.read_bytes()
            self.assertEqual(raw[:16], wal(new, child))
            self.assertEqual(os.getxattr(path, FRONTIER), boundary(len(raw)))
            self.assertEqual(list(dests[child].iterdir()), [path])

            expected_records = [(65536, b"", b"", cut)]
            by_bucket = {}
            for p in ps:
                for cell, (key, value, deadline) in sorted(src_records[p].items()):
                    if deadline <= cut or owner(slot(key), new) != child:
                        continue
                    b = cell // 16
                    self.assertEqual(b, bucket(key))
                    by_bucket.setdefault(b, []).append((key, value, deadline))
                    self.assertNotIn(key, seen)
                    seen[key] = (value, deadline)
            for b in sorted(by_bucket):
                for rank, (key, value, deadline) in enumerate(by_bucket[b]):
                    expected_records.append((b * 16 + rank, key, value, deadline))
            self.assertEqual(list(records(raw)), expected_records)
            self.check_owner(dests[child], child, new)
            self.check_owner(dests[child], (child + 1) % new, new, False)

        self.assertEqual({k: v for k, (v, _) in seen.items()}, live_expected)
        for k, _, _ in ttl_items:
            p = owner(slot(k), old)
            src_deadlines = {sk: t for sk, _, t in src_records[p].values() if t > 0}
            self.assertEqual(seen[k][1], src_deadlines[k])

        base = free_range(new)
        for child in range(new):
            with server("--dir", dests[child], "--cluster", str(base), str(new),
                        port=base + child), Client(base + child) as c:
                for k in [*live_expected, *all_absent]:
                    target = owner(slot(k), new)
                    answer = live_expected.get(k) if target == child else moved(slot(k), base + target)
                    self.assertEqual(c.command("GET", k), answer)
        return one_count, two_count

    def test_three_to_five_full_expansion(self):
        keys = slot_keys()
        boundary_slots = sorted({
            0, 16383,
            *(edge(3, i) for i in range(3)),
            *(edge(3, i + 1) - 1 for i in range(3)),
            *(edge(5, i) for i in range(5)),
            *(edge(5, i + 1) - 1 for i in range(5)),
        })
        items = {keys[s]: f"val-{s}".encode() for s in boundary_slots}
        items.update({
            b"": b"empty-key",
            b"{abc}\x00": b"\x00\x01\xff",
            b"{}x{y}": b"",
            b"a{\x00\xff}b": b"X" * 4096,
            b"\xff" * 512: b"max-key",
        })
        ttl_items = [
            (keys[edge(5, 1) + 1], b"ttl-left", 300000),
            (keys[edge(3, 1) + 1], b"ttl-right", 300000),
            (keys[edge(5, 3) + 1], b"ttl-cross", 300000),
        ]
        expired_items = [
            (b"expired-0", b"gone-0"),
            (keys[5460], b"gone-boundary-0"),
            (keys[5464], b"gone-boundary-1"),
        ]
        deleted_keys = [b"deleted-a", keys[10921], keys[10924]]
        all_groups = [set(items), {x[0] for x in ttl_items}, {x[0] for x in expired_items}, set(deleted_keys)]
        self.assertEqual(sum(len(g) for g in all_groups), len(set().union(*all_groups)))
        one_count, two_count = self.expand_and_verify(
            3, 5, items, ttl_items, expired_items, deleted_keys)
        self.assertEqual((one_count, two_count), (3, 2))

    def test_two_to_three_five_to_seven_and_one_to_three(self):
        keys = slot_keys()
        for old, new in ((2, 3), (5, 7), (1, 3)):
            with self.subTest(old=old, new=new):
                spots = sorted({
                    0, 16383,
                    *(edge(old, i) for i in range(old)),
                    *(edge(old, i + 1) - 1 for i in range(old)),
                    *(edge(new, i) for i in range(new)),
                    *(edge(new, i + 1) - 1 for i in range(new)),
                })
                items = {keys[s]: f"{old}-{new}-{s}".encode() for s in spots}
                ttl_items = [(keys[edge(new, new - 1) + 1], b"keep-ttl", 300000)]
                expired_items = [(keys[edge(new, 1) + 1], b"short")]
                ones, twos = self.expand_and_verify(old, new, items, ttl_items, expired_items)
                if old == 1:
                    self.assertEqual(twos, 0)
                    self.assertEqual(ones, new)
                else:
                    self.assertGreater(twos, 0)

    def test_wide_signature_crossing(self):
        keys = slot_keys()
        # 255 -> 257 child 129 crosses from old owner 127 to 128; child 256 comes from 254.
        old, new = 255, 257
        self.assertEqual(parents(old, new, 129), (127, 128))
        self.assertEqual(parents(old, new, 256), (254,))
        k_left = keys[edge(new, 129)]
        k_right = keys[edge(new, 130) - 1]
        self.assertEqual((owner(slot(k_left), old), owner(slot(k_left), new)), (127, 129))
        self.assertEqual((owner(slot(k_right), old), owner(slot(k_right), new)), (128, 129))
        srcs = self.fresh(3)
        for dir_path, idx, key in (
            (srcs[0], 127, k_left),
            (srcs[1], 128, k_right),
            (srcs[2], 254, keys[edge(new, 256)]),
        ):
            port = free_range(1, minimum=2000 + idx)
            with server("--dir", dir_path, "--init", "--cluster", str(port - idx),
                        str(old), port=port), Client(port) as c:
                self.assertEqual(c.command("SET", key, key), b"OK")
        dest_cross, dest_single = self.fresh(2)
        self.call("--reshape-check", str(old), str(new), "129", srcs[0], srcs[1])
        self.call("--reshape", str(old), str(new), "129", srcs[0], srcs[1], dest_cross)
        raw = (dest_cross / "ratdis.wal").read_bytes()
        self.assertEqual(raw[:16], wal(new, 129))
        self.assertEqual({r[1] for r in records(raw) if r[0] != 65536}, {k_left, k_right})
        self.check_owner(dest_cross, 129, new)

        self.call("--reshape", str(old), str(new), "256", srcs[2], dest_single)
        raw = (dest_single / "ratdis.wal").read_bytes()
        self.assertEqual(raw[:16], wal(new, 256))
        self.assertEqual({r[1] for r in records(raw) if r[0] != 65536},
                         {keys[edge(new, 256)]})
        self.check_owner(dest_single, 256, new)

    def test_joined_bucket_overflow_refused_before_dest_write(self):
        # In 3 -> 5, child 1 owns slots 3277..6553, joining owner 0 (3277..5461)
        # and owner 1 (5462..6553).
        self.assertEqual(parents(3, 5, 1), (0, 1))
        tag0 = find_tag(3, 5, 0, 1)
        tag1 = find_tag(3, 5, 1, 1)
        self.assertEqual((owner(slot(tag0), 3), owner(slot(tag0), 5)), (0, 1))
        self.assertEqual((owner(slot(tag1), 3), owner(slot(tag1), 5)), (1, 1))
        left_keys = tagged_colliders(tag0, 0, 9)
        right_keys = tagged_colliders(tag1, 0, 8)
        for k in left_keys:
            self.assertEqual((bucket(k), owner(slot(k), 3), owner(slot(k), 5)), (0, 0, 1))
        for k in right_keys:
            self.assertEqual((bucket(k), owner(slot(k), 3), owner(slot(k), 5)), (0, 1, 1))

        src0, src1, dest = self.fresh(3)
        base = free_range(3)
        with server("--dir", src0, "--init", "--cluster", str(base), "3", port=base), Client(base) as c:
            self.assertEqual(c.pipeline([("SET", k, b"L") for k in left_keys]), [b"OK"] * 9)
        with server("--dir", src1, "--init", "--cluster", str(base), "3", port=base + 1), Client(base + 1) as c:
            self.assertEqual(c.pipeline([("SET", k, b"R") for k in right_keys]), [b"OK"] * 8)

        snap0 = freeze(src0 / "ratdis.wal")
        snap1 = freeze(src1 / "ratdis.wal")
        out, err = self.call("--reshape-check", "3", "5", "1", src0, src1, success=False)
        self.assertIn(b"17/16", out)
        self.assertIn(b"1 overflowing", out)
        self.assertIn(b"exceeds 16 ways", err)

        _, err = self.call("--reshape", "3", "5", "1", src0, src1, dest, success=False)
        self.assertIn(b"exceeds 16 ways", err)
        self.assertEqual(list(dest.iterdir()), [])
        self.assertEqual(freeze(src0 / "ratdis.wal"), snap0)
        self.assertEqual(freeze(src1 / "ratdis.wal"), snap1)

        # Delete one key so the joined bucket lands at exactly 16/16.
        with server("--dir", src0, "--cluster", str(base), "3", port=base), Client(base) as c:
            self.assertEqual(c.command("DEL", left_keys[-1]), 1)
        out, _ = self.call("--reshape-check", "3", "5", "1", src0, src1)
        self.assertIn(b"16 live keys, max bucket 16/16", out)
        out, _ = self.call("--reshape", "3", "5", "1", src0, src1, dest)
        self.assertIn(b"16 live keys, max bucket 16/16", out)
        self.check_owner(dest, 1, 5)
        new_base = free_range(5)
        with server("--dir", dest, "--cluster", str(new_base), "5", port=new_base + 1), Client(new_base + 1) as c:
            for k in left_keys[:-1]:
                self.assertEqual(c.command("GET", k), b"L")
            for k in right_keys:
                self.assertEqual(c.command("GET", k), b"R")
            self.assertIsNone(c.command("GET", left_keys[-1]))

    def test_common_cut_uses_max_source_floor(self):
        keys = slot_keys()
        k0 = keys[edge(5, 1)]
        k0_ttl = keys[edge(5, 1) + 1]
        k1 = keys[edge(3, 1)]
        src0, src1, dest = self.fresh(3)
        base = free_range(3)
        with server("--dir", src0, "--init", "--cluster", str(base), "3", port=base), Client(base) as c:
            self.assertEqual(c.command("SET", k0, b"keep0"), b"OK")
            self.assertEqual(c.command("SET", k0_ttl, b"gone0", "PX", 300000), b"OK")
        with server("--dir", src1, "--init", "--cluster", str(base), "3", port=base + 1), Client(base + 1) as c:
            self.assertEqual(c.command("SET", k1, b"keep1"), b"OK")
        # Advance src1's committed clock floor far ahead of wall time.
        floor = 2**63 - 1
        wal1 = src1 / "ratdis.wal"
        raw = wal1.read_bytes()
        header = struct.pack("<IIQHHI", len(raw), 65536, floor, 0, 0, crc32c(b""))
        raw += header + struct.pack("<I", crc32c(header))
        wal1.write_bytes(raw)
        os.setxattr(wal1, FRONTIER, boundary(len(raw)))

        out, _ = self.call("--reshape", "3", "5", "1", src0, src1, dest)
        self.assertIn(f"at {floor} ms".encode(), out)
        self.check_owner(dest, 1, 5)
        clock, *rows = records((dest / "ratdis.wal").read_bytes())
        self.assertEqual(clock, (65536, b"", b"", floor))
        self.assertEqual({r[1]: r[2] for r in rows}, {k0: b"keep0", k1: b"keep1"})

    def test_refuses_bad_args_aliases_markers_tails_and_quorum_dirs(self):
        src0, src1, src2, dest = self.fresh(4)
        base = free_range(3)
        for i, d in enumerate((src0, src1, src2)):
            self.call("--dir", d, "--init-only", "--cluster", str(base), "3", "--port", str(base + i))
        snap0 = freeze(src0 / "ratdis.wal")
        snap1 = freeze(src1 / "ratdis.wal")

        # Invalid counts, indices, numbers and arity.
        for bad in (
            ("--reshape-check", "3", "3", "0", src0),
            ("--reshape-check", "5", "3", "0", src0),
            ("--reshape-check", "1", "1", "0", src0),
            ("--reshape-check", "0", "3", "0", src0),
            ("--reshape-check", "3", "0", "0", src0),
            ("--reshape-check", "3", "16385", "0", src0),
            ("--reshape-check", "16385", "16386", "0", src0),
            ("--reshape-check", "3", "5", "5", src0),
            ("--reshape-check", "-1", "5", "0", src0),
            ("--reshape-check", "+3", "5", "0", src0),
            ("--reshape-check", "", "5", "0", src0),
            # Wrong source count for 1-source and 2-source children.
            ("--reshape-check", "3", "5", "0", src0, src1),
            ("--reshape-check", "3", "5", "1", src0),
            ("--reshape", "3", "5", "0", src0, src1, dest),
            ("--reshape", "3", "5", "1", src0, dest),
            ("--reshape", "3", "5", "0", src0),
            ("--reshape", "3", "5", "1", src0, src1),
            ("--reshape", "3", "5", "1", src0, src1, src2, dest),
            # Swapped sources and wrong owner signature.
            ("--reshape", "3", "5", "1", src1, src0, dest),
            ("--reshape", "3", "5", "0", src1, dest),
            ("--reshape-check", "3", "5", "0", src1),
            # Duplicate / aliased source dirs and destination aliasing source.
            ("--reshape", "3", "5", "1", src0, src0, dest),
            ("--reshape", "3", "5", "0", src0, src0),
            ("--reshape", "3", "5", "1", src0, src1, src0),
            ("--reshape", "3", "5", "1", src0, src1, src1),
            ("--reshape", "3", "5", "0", src0, self.root / "missing"),
        ):
            with self.subTest(args=bad):
                self.call(*bad, success=False)
                self.assertEqual(list(dest.iterdir()), [])

        alias = self.root / "alias0"
        alias.symlink_to(src0)
        for bad in (
            ("--reshape", "3", "5", "0", src0, alias),
            ("--reshape", "3", "5", "0", src0, f"{alias}/"),
            ("--reshape", "3", "5", "0", src0, f"{alias}/../{src0.name}"),
            ("--reshape", "3", "5", "1", src0, alias, dest),
        ):
            self.call(*bad, success=False)
            self.assertEqual(list(dest.iterdir()), [])

        # Locked source dir, locked source WAL, and locked dest.
        with server("--dir", src0, "--cluster", str(base), "3", port=base):
            self.call("--reshape", "3", "5", "1", src0, src1, dest, success=False)
        snap0 = freeze(src0 / "ratdis.wal")
        with (src0 / "ratdis.wal").open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.call("--reshape", "3", "5", "1", src0, src1, dest, success=False)
        fd = os.open(dest, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.call("--reshape", "3", "5", "1", src0, src1, dest, success=False)
        finally:
            os.close(fd)

        # Markers, staging files and quorum/voter artifacts on source and dest.
        for target in (src0, src1, dest):
            for name in ("ratdis.failed", "ratdis.wal.next", "ratdis.wal.init",
                         "ratdis.mirror", "ratdis.mirror.next", "ratdis.promise",
                         "ratdis.promise.next", "ratdis.retired", "ratdis.retired.next",
                         "ratdis.seed", "ratdis.replica", "ratdis.replica.next"):
                stale = target / name
                stale.write_bytes(b"preserve")
                self.call("--reshape", "3", "5", "1", src0, src1, dest, success=False)
                self.assertEqual(stale.read_bytes(), b"preserve")
                stale.unlink()

        # Occupied dest.
        self.call("--dir", dest, "--init-only")
        dest_snap = freeze(dest / "ratdis.wal")
        self.call("--reshape", "3", "5", "1", src0, src1, dest, success=False)
        self.assertEqual(freeze(dest / "ratdis.wal"), dest_snap)
        (dest / "ratdis.wal").unlink()

        self.assertEqual(freeze(src0 / "ratdis.wal"), snap0)
        self.assertEqual(freeze(src1 / "ratdis.wal"), snap1)

        # Uncommitted tail, truncated file and corrupted byte.
        wal1 = src1 / "ratdis.wal"
        raw = wal1.read_bytes()
        for broken in (raw + b"tail", raw[:-1], b"X" + raw[1:]):
            wal1.write_bytes(broken)
            self.call("--reshape-check", "3", "5", "1", src0, src1, success=False)
            self.call("--reshape", "3", "5", "1", src0, src1, dest, success=False)
            self.assertEqual(list(dest.iterdir()), [])
        wal1.write_bytes(raw)
        os.setxattr(wal1, FRONTIER, boundary(len(raw)))
        self.assertEqual(freeze(src0 / "ratdis.wal"), snap0)

    def test_short_write_and_staging_failures_never_publish(self):
        keys = slot_keys()
        src0, src1, dest = self.fresh(3)
        base = free_range(3)
        with server("--dir", src0, "--init", "--cluster", str(base), "3", port=base), Client(base) as c:
            self.assertEqual(c.command("SET", keys[edge(5, 1)], b"held"), b"OK")
        with server("--dir", src1, "--init", "--cluster", str(base), "3", port=base + 1):
            pass
        snap0 = freeze(src0 / "ratdis.wal")
        snap1 = freeze(src1 / "ratdis.wal")

        self.call("--reshape", "3", "5", "1", src0, src1, dest,
                  success=False, inject=short_child)
        self.assertFalse((dest / "ratdis.wal").exists())
        self.assertEqual((dest / "ratdis.wal.next").stat().st_size, 44)
        self.check_owner(dest, 1, 5, False)
        self.assertEqual(freeze(src0 / "ratdis.wal"), snap0)
        self.assertEqual(freeze(src1 / "ratdis.wal"), snap1)

        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            return
        empty0, empty1 = self.fresh(2)
        for i, d in enumerate((empty0, empty1)):
            self.call("--dir", d, "--init-only", "--cluster", str(base), "3", "--port", str(base + i))
        for name, terms in [(b"write", [(2, 16)]), (b"fsetxattr", []), (b"pread64", [(3, 16)]),
                            (b"fsync", []), (b"renameat2", [(4, 1)])]:
            with self.subTest(failure=name):
                fresh_dest, = self.fresh(1)
                self.call("--reshape", "3", "5", "1", empty0, empty1, fresh_dest,
                          success=False, inject=no_space(name, *terms))
                self.assertEqual(list(fresh_dest.iterdir()), [fresh_dest / "ratdis.wal.next"])
                self.check_owner(fresh_dest, 1, 5, False)
