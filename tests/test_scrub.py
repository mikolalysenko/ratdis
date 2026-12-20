"""Verify deleted, overwritten, and evicted secrets are scrubbed from heap RAM.

This specifically verifies the cache table (`Key`, `Entry`, `Bucket`,
`KeyedBucket`, and `policy`/`filter` install/erase/remove paths) via Linux
`/proc/<pid>/mem`.  Wire buffers (`peer.input`/`peer.output`, 8 KiB) are
overwritten with benign `PING` padding frames before scanning; in durable
mode `Journal.pending` (outside the cache table) is overwritten with a benign
4096-byte `SET`/`DEL`, and `Prefix.bytes` caches only up to the first 8 bytes
of the most recently hashed >= 8-byte key (tested keys are >= 24 bytes).
Kernel socket buffers, allocator metadata, stack frames, swap, core dumps,
and the durable WAL file on disk remain outside this check.
"""
from pathlib import Path
import secrets
import tempfile
import time
import unittest

from wire import Client, Error, frame, server


def fnv_bucket(key):
    h = 14695981039346656037
    for c in key:
        h = ((h ^ c) * 1099511628211) % (1 << 64)
    return (h ^ (h >> 32)) & 4095


def fnv_colliders(n, prefix=b""):
    keys = []
    i = 0
    while len(keys) < n:
        key = prefix + f"{i:08x}".encode()
        if fnv_bucket(key) == 0:
            keys.append(key)
        i += 1
    return keys


def make_secret(tag, length):
    raw = (f"RTDSCRUB:{tag}:" + secrets.token_hex(length)).encode()
    return raw[:length]


def flush_wire_buffers(client):
    pad = b"Z" * 8000
    for _ in range(3):
        rep = client.command("PING", pad)
        if rep != pad:
            raise AssertionError("unexpected PING padding reply")


def flush_journal_pending(client):
    dummy_key = b"DUMMY_SCRUB_PAD_KEY_0000"
    dummy_val = b"W" * 4096
    if client.command("SET", dummy_key, dummy_val) != b"OK":
        raise AssertionError("failed to write journal flush record")
    if client.command("DEL", dummy_key) != 1:
        raise AssertionError("failed to delete journal flush record")
    flush_wire_buffers(client)


def scan_heap_mem(testcase, pid, needles):
    maps_path = Path(f"/proc/{pid}/maps")
    mem_path = Path(f"/proc/{pid}/mem")
    if not maps_path.is_file() or not mem_path.exists():
        testcase.skipTest("requires Linux /proc/<pid>/mem")

    ranges = []
    for line in maps_path.read_text().splitlines():
        parts = line.split(None, 5)
        if len(parts) < 5:
            continue
        bounds, perms = parts[0], parts[1]
        pathname = parts[5] if len(parts) == 6 else ""
        if "r" not in perms or "w" not in perms or "p" not in perms:
            continue
        if pathname not in ("", "[heap]"):
            continue
        start_s, end_s = bounds.split("-")
        ranges.append((int(start_s, 16), int(end_s, 16)))

    counts = {n: 0 for n in needles}
    if not needles:
        return counts
    overlap = max(len(n) for n in needles) - 1
    chunk_size = 1 << 20

    try:
        mem_file = open(mem_path, "rb", buffering=0)
    except PermissionError as exc:
        testcase.skipTest(f"cannot open {mem_path}: {exc}")

    with mem_file:
        for start, end in ranges:
            pos = start
            tail = b""
            while pos < end:
                take = min(chunk_size, end - pos)
                try:
                    mem_file.seek(pos)
                    data = mem_file.read(take)
                except OSError:
                    tail = b""
                    pos += take
                    continue
                if not data:
                    break
                buf = tail + data
                for n in needles:
                    # Count occurrences starting outside the previous tail.
                    at = 0
                    while True:
                        idx = buf.find(n, at)
                        if idx == -1:
                            break
                        if idx >= len(tail) or pos == start:
                            counts[n] += 1
                        at = idx + 1
                tail = buf[-overlap:] if overlap > 0 else b""
                pos += len(data)
    return counts


class ScrubTest(unittest.TestCase):
    def test_volatile_delete_and_overwrite_scrub(self):
        short_key = make_secret("VSK", 24)      # <= 30 inline key
        long_key = make_secret("VLK", 128)      # > 30 heap key
        long_val1 = make_secret("VLV1", 2048)   # > 64 oversized shrink path
        long_val2 = make_secret("VLV2", 1500)   # > 64 oversized shrink path
        med_val = make_secret("VMV", 60)        # <= 64 non-oversized scrub path
        tiny_val1 = make_secret("VTV1", 20)
        tiny_val2 = make_secret("VTV2", 24)

        with server() as (port, proc), Client(port) as c:
            # 1) Short inline key + long value -> shrink overwrite -> empty -> DEL.
            self.assertEqual(c.command("SET", short_key, long_val1), b"OK")
            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [short_key, long_val1])
            self.assertGreater(hits[short_key], 0)
            self.assertGreater(hits[long_val1], 0)

            self.assertEqual(c.command("SET", short_key, tiny_val1), b"OK")
            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [short_key, long_val1, tiny_val1])
            self.assertGreater(hits[short_key], 0)
            self.assertEqual(hits[long_val1], 0)
            self.assertGreater(hits[tiny_val1], 0)

            self.assertEqual(c.command("SET", short_key, b""), b"OK")
            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [short_key, tiny_val1])
            self.assertGreater(hits[short_key], 0)
            self.assertEqual(hits[tiny_val1], 0)

            self.assertEqual(c.command("DEL", short_key), 1)
            flush_wire_buffers(c)
            self.assertEqual(scan_heap_mem(self, proc.pid, [short_key])[short_key], 0)

            # 2) Long heap key + long value -> med (<= 64) -> shorter (<= 64) -> DEL.
            self.assertEqual(c.command("SET", long_key, long_val2), b"OK")
            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [long_key, long_val2])
            self.assertGreater(hits[long_key], 0)
            self.assertGreater(hits[long_val2], 0)

            self.assertEqual(c.command("SET", long_key, med_val), b"OK")
            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [long_val2, med_val])
            self.assertEqual(hits[long_val2], 0)
            self.assertGreater(hits[med_val], 0)

            self.assertEqual(c.command("SET", long_key, tiny_val2), b"OK")
            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [med_val, tiny_val2])
            self.assertEqual(hits[med_val], 0)
            self.assertGreater(hits[tiny_val2], 0)

            self.assertEqual(c.command("DEL", long_key), 1)
            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [long_key, tiny_val2])
            self.assertEqual(hits[long_key], 0)
            self.assertEqual(hits[tiny_val2], 0)

    def test_volatile_evict_scrub(self):
        # Insert unique long keys and > 64-byte values until --evict replaces at
        # least one entry in a saturated 16-way bucket (guaranteed by pigeonhole
        # at or before 4096 * 16 + 1 keys).
        prefix = secrets.token_hex(8).encode()
        inserted = []
        batch = 256
        limit = 4096 * 16 + 1

        def key_for(i):
            return f"RTDEVK:{prefix.decode()}:{i:06d}:".encode() + (b"k" * 20)

        def val_for(i):
            return f"RTDEVV:{prefix.decode()}:{i:06d}:".encode() + (b"v" * 80)

        with server("--evict") as (port, proc), Client(port) as c:
            evicted = None
            for start in range(0, limit, batch):
                end = min(limit, start + batch)
                cmds = [("SET", key_for(i), val_for(i)) for i in range(start, end)]
                replies = c.pipeline(cmds)
                self.assertEqual(replies, [b"OK"] * len(cmds))
                inserted.extend(range(start, end))
                live = c.command("DBSIZE")
                if live < len(inserted):
                    break
            else:
                self.fail("expected at least one eviction by pigeonhole bound")

            # Locate an evicted index and a surviving index via pipelined GET.
            surviving = None
            for start in range(0, len(inserted), batch):
                chunk = inserted[start:start + batch]
                reps = c.pipeline([("GET", key_for(i)) for i in chunk])
                for i, rep in zip(chunk, reps):
                    if rep is None and evicted is None:
                        evicted = i
                    elif rep is not None and surviving is None:
                        surviving = i
                if evicted is not None and surviving is not None:
                    break

            self.assertIsNotNone(evicted)
            self.assertIsNotNone(surviving)
            ek, ev = key_for(evicted), val_for(evicted)
            sk, sv = key_for(surviving), val_for(surviving)

            flush_wire_buffers(c)
            hits = scan_heap_mem(self, proc.pid, [ek, ev, sk, sv])
            self.assertEqual(hits[ek], 0)
            self.assertEqual(hits[ev], 0)
            self.assertGreater(hits[sk], 0)
            self.assertGreater(hits[sv], 0)

    def test_durable_delete_overwrite_replace_and_remove_scrub(self):
        # Deterministic FNV-1a bucket-0 colliders exercise Key::replace (both
        # Long -> Inline and Inline -> Long), policy::install, policy::erase,
        # and Bucket::remove (via compaction trim of expired entries).
        inline_prefix = make_secret("DI", 16)   # + 8 hex = 24 bytes (<= 30)
        long_prefix = make_secret("DL", 64)     # + 8 hex = 72 bytes (> 30)
        inline_keys = fnv_colliders(16, inline_prefix)
        long_keys = fnv_colliders(16, long_prefix)

        val_long = make_secret("DLV", 2048)
        val_med = make_secret("DMV", 56)
        val_short = make_secret("DSV", 18)

        with tempfile.TemporaryDirectory() as d:
            with server("--dir", d, "--init", "--compact-at-mib", "1") as (port, proc), Client(port) as c:
                # Pre-grow Journal.pending (outside the cache table) before writing
                # any secret so flush_journal_pending overwrites it in place instead
                # of reallocating and leaving a freed copy on the heap freelist.
                flush_journal_pending(c)

                # 1) Overwrite (shrink > 64, <= 64, empty) and DEL for inline & long keys.
                for k in (inline_keys[0], long_keys[0]):
                    self.assertEqual(c.command("SET", k, val_long), b"OK")
                    flush_journal_pending(c)
                    hits = scan_heap_mem(self, proc.pid, [k, val_long])
                    self.assertGreater(hits[k], 0)
                    self.assertGreater(hits[val_long], 0)

                    self.assertEqual(c.command("SET", k, val_med), b"OK")
                    flush_journal_pending(c)
                    hits = scan_heap_mem(self, proc.pid, [val_long, val_med])
                    self.assertEqual(hits[val_long], 0)
                    self.assertGreater(hits[val_med], 0)

                    self.assertEqual(c.command("SET", k, val_short), b"OK")
                    flush_journal_pending(c)
                    hits = scan_heap_mem(self, proc.pid, [val_med, val_short])
                    self.assertEqual(hits[val_med], 0)
                    self.assertGreater(hits[val_short], 0)

                    self.assertEqual(c.command("SET", k, b""), b"OK")
                    flush_journal_pending(c)
                    self.assertEqual(scan_heap_mem(self, proc.pid, [val_short])[val_short], 0)

                    self.assertEqual(c.command("DEL", k), 1)
                    flush_journal_pending(c)
                    self.assertEqual(scan_heap_mem(self, proc.pid, [k])[k], 0)

                # 2) Key::replace across Long -> Inline and Inline -> Long in bucket 0.
                lk1, ik1, lk2 = long_keys[1], inline_keys[1], long_keys[2]
                v_lk1 = make_secret("DRVL1", 1200)
                v_ik1 = make_secret("DRVI1", 50)
                v_lk2 = make_secret("DRVL2", 1100)

                self.assertEqual(c.command("SET", lk1, v_lk1, "PX", 80), b"OK")
                flush_journal_pending(c)
                self.assertGreater(scan_heap_mem(self, proc.pid, [lk1])[lk1], 0)
                time.sleep(0.15)
                self.assertEqual(c.command("SET", ik1, v_ik1, "PX", 80), b"OK")
                flush_journal_pending(c)
                hits = scan_heap_mem(self, proc.pid, [lk1, v_lk1, ik1, v_ik1])
                self.assertEqual(hits[lk1], 0)
                self.assertEqual(hits[v_lk1], 0)
                self.assertGreater(hits[ik1], 0)
                self.assertGreater(hits[v_ik1], 0)

                time.sleep(0.15)
                self.assertEqual(c.command("SET", lk2, v_lk2), b"OK")
                flush_journal_pending(c)
                hits = scan_heap_mem(self, proc.pid, [ik1, v_ik1, lk2, v_lk2])
                self.assertEqual(hits[ik1], 0)
                self.assertEqual(hits[v_ik1], 0)
                self.assertGreater(hits[lk2], 0)
                self.assertGreater(hits[v_lk2], 0)

                self.assertEqual(c.command("DEL", lk2), 1)
                flush_journal_pending(c)
                hits = scan_heap_mem(self, proc.pid, [lk2, v_lk2])
                self.assertEqual(hits[lk2], 0)
                self.assertEqual(hits[v_lk2], 0)

                # 3) Bucket::remove during compaction vacuum of expired middle/outer entries.
                r_inline = inline_keys[3]
                r_long = long_keys[3]
                r_keep = inline_keys[4]
                vr_i = make_secret("DRMI", 48)
                vr_l = make_secret("DRML", 900)
                vr_k = make_secret("DRMK", 32)
                self.assertEqual(c.command("SET", r_inline, vr_i, "PX", 80), b"OK")
                self.assertEqual(c.command("SET", r_long, vr_l, "PX", 80), b"OK")
                self.assertEqual(c.command("SET", r_keep, vr_k), b"OK")
                flush_journal_pending(c)
                hits = scan_heap_mem(self, proc.pid, [r_inline, vr_i, r_long, vr_l, r_keep])
                self.assertGreater(hits[r_inline], 0)
                self.assertGreater(hits[r_long], 0)
                self.assertGreater(hits[r_keep], 0)

                time.sleep(0.15)
                # Exceed --compact-at-mib 1 so vacuum runs trim -> Bucket::remove.
                pad_key = b"PADCOMPACTKEY_0000000000"
                pad_val = b"C" * 4000
                self.assertEqual(c.pipeline([("SET", pad_key, pad_val)] * 270), [b"OK"] * 270)
                self.assertEqual(c.command("DEL", pad_key), 1)
                flush_journal_pending(c)
                hits = scan_heap_mem(self, proc.pid, [r_inline, vr_i, r_long, vr_l, r_keep, vr_k])
                self.assertEqual(hits[r_inline], 0)
                self.assertEqual(hits[vr_i], 0)
                self.assertEqual(hits[r_long], 0)
                self.assertEqual(hits[vr_l], 0)
                self.assertGreater(hits[r_keep], 0)
                self.assertGreater(hits[vr_k], 0)


if __name__ == "__main__":
    unittest.main()
