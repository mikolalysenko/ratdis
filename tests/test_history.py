"""Look for a legal sequential history of contended string registers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import cache
import random
import tempfile
from threading import Barrier, Event
import time
from time import monotonic_ns
import unittest

from faults import UNKNOWN, legal
from test_cache import colliders
from test_cluster import free_range, moved, slot
from wire import Client, Error, frame, reply, server

SLACK_MS = 250


def linearizable(history, final):
    return legal(history, None, final)


def exercise(client, barrier, commands):
    history = []
    for command in commands:
        barrier.wait(timeout=10)
        start = monotonic_ns()
        answer = client.command(*command)
        stop = monotonic_ns()
        history.append((start, stop, command, answer))
    return history


def _ttl_range(meta, op_index):
    px, w_start, w_stop = meta[op_index]
    return w_start + px - SLACK_MS, w_stop + px + SLACK_MS


def _ttl_reply_ok(actual, entry, op_ms_start, op_ms_stop, meta, millis):
    if type(actual) is not int:
        return False
    if entry is None:
        return actual == -2
    _, ttl_id = entry
    if ttl_id is None:
        return actual == -1
    lo_dead, hi_dead = _ttl_range(meta, ttl_id)
    lo_ms = lo_dead - op_ms_stop
    hi_ms = hi_dead - op_ms_start
    if actual < 0:
        return False
    if millis:
        return lo_ms <= actual <= hi_ms
    lo_s = max(0, (lo_ms + 500) // 1000)
    hi_s = max(0, (hi_ms + 500) // 1000)
    return lo_s <= actual <= hi_s


def _parse_px(options):
    for idx in range(len(options) - 1):
        if options[idx] == "PX":
            return int(options[idx + 1])
    return None


def _step_state(state, command, actual, op_idx, w_start, w_stop, meta,
                capacity=None, owner_port=None, node_port=None):
    """Return list of (expected_reply, next_state) legal transitions.

    Each key maps to None or (value_bytes, ttl_id) where ttl_id is None for
    persistent keys or the op_idx of the SET ... PX that created the lease.
    """
    cmd = command[0]
    key = command[1] if len(command) > 1 else None
    key_b = key if isinstance(key, bytes) else str(key).encode()
    if owner_port is not None and node_port is not None:
        expected_port = owner_port(key_b)
        if expected_port != node_port:
            return [(Error(moved(slot(key_b), expected_port)), state)]

    entry = state.get(key_b)
    value = None if entry is None else entry[0]
    old_ttl = None if entry is None else entry[1]

    if cmd == "GET":
        return [(value, state)]
    if cmd == "EXISTS":
        return [(int(entry is not None), state)]
    if cmd == "STRLEN":
        return [(0 if value is None else len(value), state)]
    if cmd in ("TTL", "PTTL"):
        if _ttl_reply_ok(actual, entry, w_start, w_stop, meta, cmd == "PTTL"):
            return [(actual, state)]
        return []
    if cmd == "GETDEL":
        if entry is None:
            return [(None, state)]
        nxt = dict(state)
        del nxt[key_b]
        return [(value, nxt)]
    if cmd in ("DEL", "UNLINK"):
        if entry is None:
            return [(0, state)]
        nxt = dict(state)
        del nxt[key_b]
        return [(1, nxt)]
    if cmd == "SET":
        new_val = command[2]
        options = command[3:]
        applies = not (("NX" in options and entry is not None) or
                       ("XX" in options and entry is None))
        if not applies:
            expected = value if "GET" in options else None
            return [(expected, state)]
        if entry is None and capacity is not None and len(state) >= capacity:
            return [(Error(b"OOM bucket full"), state)]
        px = _parse_px(options)
        if px is not None:
            new_ttl = op_idx
        elif "KEEPTTL" in options:
            new_ttl = old_ttl
        else:
            new_ttl = None
        nxt = dict(state)
        nxt[key_b] = (new_val, new_ttl)
        expected = value if "GET" in options else b"OK"
        return [(expected, nxt)]
    raise AssertionError(f"unsupported command {command!r}")


def _same_reply(actual, expected):
    return type(actual) is type(expected) and actual == expected


def linearizable_exact(events, initial, final, *, capacity=None, owner_port=None):
    """Exact memoized linearizability checker with program order, TTL, OOM, and MOVED.

    Each event is a dict with keys:
      start, stop (monotonic_ns; stop may be float('inf') for UNKNOWN)
      w_start, w_stop (wall ms via time.time_ns() // 1_000_000)
      command (tuple)
      actual (reply or UNKNOWN)
      pred (tuple of predecessor indices in program/pipeline order)
      port (optional port for cluster MOVED checks)
    """
    n = len(events)
    if n == 0:
        return initial == final
    meta = {}
    for idx, ev in enumerate(events):
        cmd = ev["command"]
        if cmd[0] == "SET":
            px = _parse_px(cmd[3:])
            if px is not None:
                meta[idx] = (px, ev["w_start"], ev["w_stop"])

    # Normalize initial/final maps: key bytes -> None or (val, ttl_id).
    init_state = {k: v for k, v in initial.items() if v is not None}

    def state_key(st):
        return tuple(sorted(st.items()))

    def final_ok(st):
        # final maps key bytes -> (expected_val_or_None, expected_ttl_kind, q_start, q_stop)
        # where expected_ttl_kind is None (skip TTL check) or ("TTL"/"PTTL", actual_int).
        for k, spec in final.items():
            entry = st.get(k)
            val = None if entry is None else entry[0]
            if isinstance(spec, tuple) and len(spec) == 4:
                want_val, ttl_mode, q_start, q_stop = spec
                if val != want_val:
                    return False
                if ttl_mode is not None:
                    kind, actual_ttl = ttl_mode
                    if not _ttl_reply_ok(actual_ttl, entry, q_start, q_stop, meta, kind == "PTTL"):
                        return False
            else:
                if val != spec:
                    return False
        return True

    @cache
    def visit(remaining, frozen):
        if not remaining:
            return final_ok(dict(frozen))
        cutoff = min(events[i]["stop"] for i in remaining)
        st = dict(frozen)
        for i in remaining:
            ev = events[i]
            if ev["start"] > cutoff:
                continue
            if any(p in remaining for p in ev["pred"]):
                continue
            rest = remaining - {i}
            actual = ev["actual"]
            if actual is UNKNOWN and visit(rest, frozen):
                return True
            transitions = _step_state(
                st, ev["command"], actual, i, ev["w_start"], ev["w_stop"], meta,
                capacity=capacity, owner_port=owner_port, node_port=ev.get("port"),
            )
            for expected, nxt in transitions:
                if actual is UNKNOWN or _same_reply(actual, expected):
                    if visit(rest, state_key(nxt)):
                        return True
        return False

    return visit(frozenset(range(n)), state_key(init_state))


def _project_key(events, key):
    kept = [idx for idx, ev in enumerate(events) if ev["command"][1] == key]
    remap = {old: new for new, old in enumerate(kept)}
    out = []
    for old in kept:
        ev = events[old]
        out.append({
            **ev,
            "pred": tuple(remap[p] for p in ev["pred"] if p in remap),
        })
    return out


def _make_event(command, actual, start, stop, w_start, w_stop, pred=(), port=None):
    ev = {
        "start": start,
        "stop": stop,
        "w_start": w_start,
        "w_stop": w_stop,
        "command": command,
        "actual": actual,
        "pred": tuple(pred),
    }
    if port is not None:
        ev["port"] = port
    return ev


def _run_waves(client, barrier, waves, offset, port=None):
    """Run a list of waves, where each wave is either a single command tuple or a list of pipelined commands."""
    events = []
    prev_last = None
    for wave in waves:
        barrier.wait(timeout=10)
        start = monotonic_ns()
        w_start = time.time_ns() // 1_000_000
        if isinstance(wave, list):
            try:
                answers = client.pipeline(wave)
            except (OSError, EOFError):
                for idx, cmd in enumerate(wave):
                    pred = () if idx == 0 else (offset + len(events) - 1,)
                    if idx == 0 and prev_last is not None:
                        pred = (prev_last,)
                    events.append(_make_event(cmd, UNKNOWN, start, float("inf"),
                                              w_start, w_start, pred=pred, port=port))
                break
            stop = monotonic_ns()
            w_stop = time.time_ns() // 1_000_000
            for idx, (cmd, ans) in enumerate(zip(wave, answers)):
                pred = (prev_last,) if (idx == 0 and prev_last is not None) else (
                    (offset + len(events) - 1,) if idx > 0 else ()
                )
                events.append(_make_event(cmd, ans, start, stop, w_start, w_stop,
                                          pred=pred, port=port))
                prev_last = offset + len(events) - 1
        else:
            try:
                ans = client.command(*wave)
            except (OSError, EOFError):
                pred = (prev_last,) if prev_last is not None else ()
                events.append(_make_event(wave, UNKNOWN, start, float("inf"),
                                          w_start, w_start, pred=pred, port=port))
                break
            stop = monotonic_ns()
            w_stop = time.time_ns() // 1_000_000
            pred = (prev_last,) if prev_last is not None else ()
            events.append(_make_event(wave, ans, start, stop, w_start, w_stop,
                                      pred=pred, port=port))
            prev_last = offset + len(events) - 1
    return events


def _collect_waves(pool, clients, per_client_waves, ports=None):
    barrier = Barrier(len(clients))
    events = []
    offsets = []
    base = 0
    for waves in per_client_waves:
        offsets.append(base)
        base += sum(len(w) if isinstance(w, list) else 1 for w in waves)
    futures = [
        pool.submit(
            _run_waves, c, barrier, waves, off,
            None if ports is None else ports[idx],
        )
        for idx, (c, waves, off) in enumerate(zip(clients, per_client_waves, offsets))
    ]
    raw_lists = [f.result(timeout=15) for f in futures]
    # Re-index preds cleanly after flattening (clients may break early on UNKNOWN).
    idx_map = {}
    for orig_off, chunk in zip(offsets, raw_lists):
        for local_i, ev in enumerate(chunk):
            new_i = len(events)
            idx_map[orig_off + local_i] = new_i
            events.append({**ev, "pred": tuple(idx_map[p] for p in ev["pred"] if p in idx_map)})
    return events


def _snapshot(client, keys):
    w_start = time.time_ns() // 1_000_000
    cmds = []
    for k in keys:
        cmds.extend([("GET", k), ("PTTL", k)])
    replies = client.pipeline(cmds)
    w_stop = time.time_ns() // 1_000_000
    final = {}
    for i, k in enumerate(keys):
        final[k] = (replies[2 * i], ("PTTL", replies[2 * i + 1]), w_start, w_stop)
    return final


def _random_op(rng, key, *, allow_px=True, allow_meta=True):
    v = rng.randbytes(rng.choice([0, 3, 8]))
    choices = [
        ("GET", key),
        ("DEL", key),
        ("GETDEL", key),
        ("UNLINK", key),
        ("SET", key, v),
        ("SET", key, v, "NX"),
        ("SET", key, v, "XX"),
        ("SET", key, v, "GET"),
        ("SET", key, v, "NX", "GET"),
        ("SET", key, v, "XX", "GET"),
        ("SET", key, v, "KEEPTTL"),
        ("SET", key, v, "XX", "GET", "KEEPTTL"),
    ]
    if allow_px:
        px = rng.choice([60000, 120000, 300000])
        choices.extend([
            ("SET", key, v, "PX", px),
            ("SET", key, v, "NX", "PX", px),
            ("SET", key, v, "XX", "GET", "PX", px),
        ])
    if allow_meta:
        choices.extend([
            ("EXISTS", key),
            ("STRLEN", key),
            ("TTL", key),
            ("PTTL", key),
        ])
    return rng.choice(choices)


class History(unittest.TestCase):
    def test_oracle(self):
        put = (1, 4, ("SET", "k", b"v"), b"OK")
        self.assertTrue(linearizable([put, (2, 6, ("GET", "k"), None)], b"v"))
        self.assertFalse(linearizable([put, (5, 6, ("GET", "k"), None)], b"v"))
        self.assertFalse(linearizable([put, (6, 7, ("DEL", "k"), 1),
                                      (6, 8, ("DEL", "k"), 1)], None))

        wins = [(1, 4, ("SET", "k", b"a", "NX"), b"OK"),
                (2, 5, ("SET", "k", b"b", "NX"), b"OK")]
        self.assertFalse(linearizable(wins, b"b"))
        self.assertTrue(linearizable([wins[0], (5, 6, ("SET", "k", b"b", "NX", "GET"), b"a")], b"a"))
        self.assertFalse(linearizable([wins[0], (5, 6, ("SET", "k", b"b", "XX", "GET"), b"b")], b"b"))

    def test_extended_oracle(self):
        k1, k2 = b"k1", b"k2"
        # Pipeline program order must be respected across keys.
        e0 = _make_event(("SET", k1, b"a"), b"OK", 1, 10, 1000, 1000)
        e1 = _make_event(("SET", k2, b"b"), b"OK", 1, 10, 1000, 1000, pred=(0,))
        e2 = _make_event(("GET", k2), b"b", 2, 9, 1000, 1000)
        e3 = _make_event(("GET", k1), None, 2, 9, 1000, 1000, pred=(2,))
        self.assertFalse(linearizable_exact([e0, e1, e2, e3], {}, {}))
        e3_ok = _make_event(("GET", k1), b"a", 2, 9, 1000, 1000, pred=(2,))
        self.assertTrue(linearizable_exact([e0, e1, e2, e3_ok], {}, {}))

        # EXISTS / STRLEN / UNLINK / TTL / PTTL / KEEPTTL / PX checks.
        t0 = _make_event(("SET", k1, b"hello", "PX", 60000), b"OK", 1, 2, 10000, 10010)
        t1 = _make_event(("EXISTS", k1), 1, 3, 4, 10020, 10030)
        t2 = _make_event(("STRLEN", k1), 5, 5, 6, 10040, 10050)
        t3 = _make_event(("PTTL", k1), 59960, 7, 8, 10050, 10060)
        t4 = _make_event(("SET", k1, b"hi", "KEEPTTL"), b"OK", 9, 10, 10070, 10080)
        t5 = _make_event(("TTL", k1), 60, 11, 12, 10090, 10100)
        t6 = _make_event(("UNLINK", k1), 1, 13, 14, 10110, 10120)
        t7 = _make_event(("PTTL", k1), -2, 15, 16, 10130, 10140)
        self.assertTrue(linearizable_exact([t0, t1, t2, t3, t4, t5, t6, t7], {}, {k1: None}))
        # Returning -1 after KEEPTTL on a leased key is illegal.
        t5_bad = _make_event(("TTL", k1), -1, 11, 12, 10090, 10100)
        self.assertFalse(linearizable_exact([t0, t1, t2, t3, t4, t5_bad], {}, {}))
        # Overwriting without KEEPTTL must clear the lease (-1 required).
        t4_clear = _make_event(("SET", k1, b"hi"), b"OK", 9, 10, 10070, 10080)
        t5_still_ttl = _make_event(("PTTL", k1), 59900, 11, 12, 10090, 10100)
        self.assertFalse(linearizable_exact([t0, t4_clear, t5_still_ttl], {}, {}))
        self.assertTrue(linearizable_exact(
            [t0, t4_clear, _make_event(("PTTL", k1), -1, 11, 12, 10090, 10100)], {}, {}))

        # OOM capacity model: capacity 1 allows one key at a time.
        o0 = _make_event(("SET", k1, b"1"), b"OK", 1, 4, 1000, 1000)
        o1 = _make_event(("SET", k2, b"2"), Error(b"OOM bucket full"), 2, 5, 1000, 1000)
        self.assertTrue(linearizable_exact([o0, o1], {}, {k1: b"1", k2: None}, capacity=1))
        o1_bad = _make_event(("SET", k2, b"2"), b"OK", 2, 5, 1000, 1000)
        self.assertFalse(linearizable_exact([o0, o1_bad], {}, {}, capacity=1))
        o2 = _make_event(("DEL", k1), 1, 6, 7, 1000, 1000)
        o3 = _make_event(("SET", k2, b"2"), b"OK", 8, 9, 1000, 1000)
        self.assertTrue(linearizable_exact([o0, o1, o2, o3], {}, {k1: None, k2: b"2"}, capacity=1))

        # MOVED redirect model on a 2-owner cluster.
        owner_fn = lambda k: 5000 if slot(k) < 8192 else 5001
        wrong_key = b"a" if owner_fn(b"a") == 5001 else b"b"
        if owner_fn(wrong_key) == 5000:
            for candidate in range(256):
                kb = bytes([candidate])
                if owner_fn(kb) == 5001:
                    wrong_key = kb
                    break
        m_ok = _make_event(("GET", wrong_key), Error(moved(slot(wrong_key), 5001)),
                           1, 2, 1000, 1000, port=5000)
        m_bad = _make_event(("GET", wrong_key), None, 1, 2, 1000, 1000, port=5000)
        self.assertTrue(linearizable_exact([m_ok], {}, {}, owner_port=owner_fn))
        self.assertFalse(linearizable_exact([m_bad], {}, {}, owner_port=owner_fn))

    def test_contended_key(self):
        with tempfile.TemporaryDirectory() as directory:
            for args in [(), ("--dir", directory, "--init")]:
                with self.subTest(durable=bool(args)), ExitStack() as stack:
                    port, _ = stack.enter_context(server(*args))
                    clients = [stack.enter_context(Client(port)) for _ in range(3)]
                    pool = stack.enter_context(ThreadPoolExecutor(max_workers=3))
                    rng = random.Random(37)
                    for sample in range(80):
                        clients[0].command("DEL", "k")
                        barrier = Barrier(3)
                        work = []
                        for c in clients:
                            commands = []
                            for _ in range(3):
                                v = rng.randbytes(4)
                                choices = [("GET", "k"), ("DEL", "k"), ("SET", "k", v)]
                                if sample >= 40:
                                    choices.extend([("GETDEL", "k"), ("SET", "k", v, "NX"),
                                                    ("SET", "k", v, "XX"), ("SET", "k", v, "GET"),
                                                    ("SET", "k", v, "NX", "GET"),
                                                    ("SET", "k", v, "XX", "GET")])
                                commands.append(rng.choice(choices))
                            work.append(pool.submit(exercise, c, barrier, commands))
                        history = [op for task in work for op in task.result()]
                        final = clients[0].command("GET", "k")
                        self.assertTrue(linearizable(history, final), (history, final))

    def test_multi_key_concurrent_and_pipelined(self):
        keys = [b"hk:0", b"hk\x001", b"hk\r\n2", b""]
        rng = random.Random(20261219)
        with tempfile.TemporaryDirectory() as directory:
            for args in [(), ("--dir", directory, "--init")]:
                with self.subTest(durable=bool(args)), ExitStack() as stack:
                    port, _ = stack.enter_context(server(*args))
                    clients = [stack.enter_context(Client(port)) for _ in range(4)]
                    pool = stack.enter_context(ThreadPoolExecutor(max_workers=4))
                    for sample in range(12):
                        clients[0].pipeline([("DEL", k) for k in keys])
                        # 4 clients, 6-8 ops/client across 4 keys, mixing single ops and 2-op pipelines.
                        per_client = []
                        for _ in clients:
                            waves = []
                            total_ops = 0
                            target = 6 if sample % 2 == 0 else 8
                            while total_ops < target:
                                rem = target - total_ops
                                if rem >= 2 and rng.random() < 0.45:
                                    pair = [_random_op(rng, rng.choice(keys)) for _ in range(2)]
                                    waves.append(pair)
                                    total_ops += 2
                                else:
                                    waves.append(_random_op(rng, rng.choice(keys)))
                                    total_ops += 1
                            per_client.append(waves)
                        # Pad waves so every client waits on the same barrier count.
                        max_waves = max(len(w) for w in per_client)
                        for waves in per_client:
                            while len(waves) < max_waves:
                                waves.append(_random_op(rng, rng.choice(keys)))
                        events = _collect_waves(pool, clients, per_client)
                        final = _snapshot(clients[0], keys)
                        for k in keys:
                            projected = _project_key(events, k)
                            self.assertTrue(
                                linearizable_exact(projected, {}, {k: final[k]}),
                                (args, sample, k, projected, final[k]),
                            )

                    # Joint cross-key pipeline ordering check (4 clients, 2 keys, 4 ops/client via 2-op pipelines).
                    for sample in range(10):
                        pair_keys = keys[:2]
                        clients[0].pipeline([("DEL", k) for k in pair_keys])
                        per_client = []
                        for _ in clients:
                            waves = [
                                [_random_op(rng, pair_keys[0], allow_px=False),
                                 _random_op(rng, pair_keys[1], allow_px=False)],
                                [_random_op(rng, pair_keys[1], allow_px=False),
                                 _random_op(rng, pair_keys[0], allow_px=False)],
                            ]
                            per_client.append(waves)
                        events = _collect_waves(pool, clients, per_client)
                        final = _snapshot(clients[0], pair_keys)
                        # Keep waves small: run per-wave? No, 4 clients x 2 waves x 2 ops = 16 ops with
                        # barrier between wave 0 and wave 1 -> at most 4*4 = 16 states per wave!
                        self.assertTrue(
                            linearizable_exact(events, {}, final),
                            (args, sample, events, final),
                        )

    def test_bucket_full_oom_history(self):
        all_keys = colliders(18)
        pinned = all_keys[:14]
        hot = all_keys[14:17]  # 3 keys contending for 2 remaining slots in bucket 0.
        rng = random.Random(901)
        oom_seen = 0
        with ExitStack() as stack:
            d = stack.enter_context(tempfile.TemporaryDirectory())
            port, _ = stack.enter_context(server("--dir", d, "--init"))
            clients = [stack.enter_context(Client(port)) for _ in range(4)]
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=4))
            clients[0].pipeline([("SET", k, b"pin") for k in pinned])
            for sample in range(12):
                clients[0].pipeline([("DEL", k) for k in hot])
                per_client = []
                for _ in clients:
                    waves = []
                    for _ in range(6):
                        k = rng.choice(hot)
                        waves.append(_random_op(rng, k, allow_px=False))
                    per_client.append(waves)
                events = _collect_waves(pool, clients, per_client)
                oom_seen += sum(1 for ev in events if ev["actual"] == Error(b"OOM bucket full"))
                final = _snapshot(clients[0], hot)
                self.assertTrue(
                    linearizable_exact(events, {}, final, capacity=2),
                    (sample, events, final),
                )
            # Pinned keys must remain untouched and never evicted.
            self.assertEqual(clients[0].pipeline([("GET", k) for k in pinned]), [b"pin"] * len(pinned))
        self.assertGreater(oom_seen, 0, "expected at least one -OOM bucket full rejection")

    def test_cluster_moved_history(self):
        base = free_range(2)
        owner_fn = lambda k: base if slot(k) < 8192 else base + 1
        keys0, keys1 = [], []
        for i in range(1000):
            kb = f"ck:{i}".encode()
            if owner_fn(kb) == base and len(keys0) < 2:
                keys0.append(kb)
            elif owner_fn(kb) == base + 1 and len(keys1) < 2:
                keys1.append(kb)
            if len(keys0) == 2 and len(keys1) == 2:
                break
        keys = keys0 + keys1
        self.assertEqual(len(keys), 4)
        rng = random.Random(77)
        moved_seen = 0
        with ExitStack() as stack:
            args = ("--cluster", str(base), "2")
            stack.enter_context(server(*args, port=base))
            stack.enter_context(server(*args, port=base + 1))
            # Two clients talk to owner 0, two clients talk to owner 1.
            ports = [base, base, base + 1, base + 1]
            clients = [stack.enter_context(Client(p)) for p in ports]
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=4))
            for sample in range(8):
                for k in keys:
                    owner_client = clients[0] if owner_fn(k) == base else clients[2]
                    owner_client.command("DEL", k)
                per_client = []
                for idx in range(4):
                    waves = []
                    for _ in range(6):
                        k = rng.choice(keys)
                        waves.append(_random_op(rng, k))
                    per_client.append(waves)
                events = _collect_waves(pool, clients, per_client, ports=ports)
                moved_seen += sum(
                    1 for ev in events
                    if type(ev["actual"]) is Error and ev["actual"].startswith(b"MOVED ")
                )
                final = {}
                for k in keys:
                    owner_client = clients[0] if owner_fn(k) == base else clients[2]
                    final.update(_snapshot(owner_client, [k]))
                for k in keys:
                    projected = _project_key(events, k)
                    self.assertTrue(
                        linearizable_exact(projected, {}, {k: final[k]}, owner_port=owner_fn),
                        (sample, k, projected, final[k]),
                    )
        self.assertGreater(moved_seen, 0, "expected at least one -MOVED redirect")

    def test_mid_history_restart_recovery(self):
        keys = [b"rk:0", b"rk\x001", b"rk\r\n2", b"rk:3"]
        rng = random.Random(31415)
        for sample in range(4):
            with self.subTest(sample=sample), tempfile.TemporaryDirectory() as directory, \
                    ThreadPoolExecutor(max_workers=4) as pool:
                args = ("--dir", directory)
                # Phase 1: acknowledged concurrent multi-key ops including PX/KEEPTTL/pipelines.
                with ExitStack() as stack:
                    port, proc = stack.enter_context(server(*args, "--init"))
                    clients = [stack.enter_context(Client(port)) for _ in range(4)]
                    phase1_waves = []
                    for _ in clients:
                        waves = [
                            [_random_op(rng, rng.choice(keys)), _random_op(rng, rng.choice(keys))],
                            _random_op(rng, rng.choice(keys)),
                            _random_op(rng, rng.choice(keys)),
                        ]
                        phase1_waves.append(waves)
                    phase1 = _collect_waves(pool, clients, phase1_waves)

                    # Phase 2: unacknowledged wave killed mid-flight with SIGKILL (UNKNOWN outcomes).
                    barrier = Barrier(5, timeout=10)
                    phase2_cmds = [
                        ("SET", keys[i], rng.randbytes(8), "PX", 120000)
                        if i % 2 == 0 else ("GETDEL", keys[i - 1])
                        for i in range(4)
                    ]

                    def send_phase2(c, cmd):
                        barrier.wait(timeout=10)
                        start = monotonic_ns()
                        w_start = time.time_ns() // 1_000_000
                        try:
                            ans = c.command(*cmd)
                        except (OSError, EOFError):
                            return _make_event(cmd, UNKNOWN, start, float("inf"), w_start, w_start)
                        stop = monotonic_ns()
                        w_stop = time.time_ns() // 1_000_000
                        return _make_event(cmd, ans, start, stop, w_start, w_stop)

                    futs = [pool.submit(send_phase2, c, cmd) for c, cmd in zip(clients, phase2_cmds)]
                    barrier.wait(timeout=10)
                    time.sleep(rng.random() * 0.002)
                    proc.kill()
                    proc.wait(timeout=4)
                    phase2 = [f.result(timeout=10) for f in futs]

                # Restart from the same directory and run Phase 3 + final snapshot.
                with ExitStack() as stack:
                    port, _ = stack.enter_context(server(*args))
                    clients = [stack.enter_context(Client(port)) for _ in range(4)]
                    phase3_waves = [
                        [_random_op(rng, rng.choice(keys)) for _ in range(1)]
                        + [[_random_op(rng, rng.choice(keys)), _random_op(rng, rng.choice(keys))]]
                        + [_random_op(rng, rng.choice(keys))]
                        for _ in clients
                    ]
                    phase3_raw = []
                    # Normalize single-op items out of 1-element lists.
                    for waves in phase3_waves:
                        phase3_raw.append([w[0] if isinstance(w, list) and len(w) == 1 else w for w in waves])
                    phase3 = _collect_waves(pool, clients, phase3_raw)
                    final = _snapshot(clients[0], keys)

                # Shift predecessor indices for phase1 + phase2 + phase3.
                combined = list(phase1)
                off2 = len(combined)
                combined.extend(phase2)
                off3 = len(combined)
                for ev in phase3:
                    combined.append({**ev, "pred": tuple(off3 + p for p in ev["pred"])})
                self.assertEqual(len(combined), off3 + len(phase3))
                self.assertEqual(off2, len(phase1))
                for k in keys:
                    projected = _project_key(combined, k)
                    self.assertTrue(
                        linearizable_exact(projected, {}, {k: final[k]}),
                        (sample, k, projected, final[k]),
                    )
