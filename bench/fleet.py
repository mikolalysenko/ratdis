#!/usr/bin/env python3
"""Fill one durable owner, split, refill, lose owners and reopen them."""
from argparse import ArgumentParser
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import resource
import signal
from statistics import median
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_cache import bucket
from test_cluster import free_range, moved, slot
from test_journal import FRONTIER, boundary
from wire import Client, Error, running

SLOTS = 16384
DEPTH = 64
VALUE = 64


def emit(phase, **row):
    print(json.dumps(dict(phase=phase, **row)), flush=True)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def prefixes():
    """One deterministic two-byte tag per slot, including binary data."""
    keys = [None] * SLOTS
    for i in range(65536):
        tag = i.to_bytes(2, "big")
        if b"}" not in tag:
            keys[slot(tag)] = b"{" + tag + b"}"
    require(all(key and slot(key) == i for i, key in enumerate(keys)), "missing slot")
    return keys


def sample(procs):
    # RSS includes shared text once per process. Also report proportional
    # resident memory and flag any swapped-out pages at each sample.
    rss, pss, swap = [], [], []
    for p in procs:
        lines = Path(f"/proc/{p.pid}/smaps_rollup").read_text().splitlines()[1:]
        fields = {name: int(kib.split()[0]) for name, kib in (l.split(":") for l in lines)}
        rss.append(fields["Rss"])
        pss.append(fields["Pss"])
        swap.append(fields["Swap"])
    return dict(owners=len(procs), rss_kib=sum(rss), max_rss_kib=max(rss),
                pss_kib=sum(pss), swap_kib=sum(swap))


def image(path):
    wal = path / "ratdis.wal"
    size = wal.stat().st_size
    require(os.getxattr(wal, FRONTIER) == boundary(size), "frontier mismatch")
    return size, sha256(wal.read_bytes()).hexdigest()


def snapshot(source):
    return image(source), (source / "ratdis.wal").stat().st_ctime_ns


def split(args, source, children, expected):
    before = snapshot(source)
    start = time.monotonic_ns()
    result = subprocess.run([args.ratdis, "--split", source, "0", "1", *children],
                            timeout=120, check=True, capture_output=True)
    elapsed = (time.monotonic_ns() - start) / 1e6
    require(snapshot(source) == before, "split changed source")
    images = [image(path) for path in children]
    require([size for size, _ in images] == expected, "split WAL width mismatch")
    emit("split", elapsed_ms=round(elapsed, 3), source_bytes=before[0][0],
         child_bytes=sum(expected), smallest_bytes=min(expected), largest_bytes=max(expected),
         children=len(children), cut_ms=int(result.stdout.split()[-2]))
    return images


class Fleet:
    def __init__(self, stack, args, paths, initial=None):
        self.stack = stack
        self.paths = paths
        self.binary = args.ratdis
        self.cpus = args.cpus[:-1]
        self.n = len(paths)
        self.base = free_range(self.n)
        self.peers = {}
        self.procs = {}
        self.cleanup = {}
        self.open(range(self.n), initial, "initialize" if initial is None else "start")

    def open(self, owners, images, phase):
        times = []
        for i in owners:
            argv = [self.binary, "--dir", self.paths[i], "--port", str(self.base + i)]
            if self.n > 1:
                argv += ["--cluster", str(self.base), str(self.n)]
            if images is None:
                argv += ["--init"]
            scope = self.cleanup[i] = self.stack.enter_context(ExitStack())
            cpu = self.cpus[i % len(self.cpus)]
            start = time.monotonic_ns()
            p = scope.enter_context(running(argv, self.base + i, poll_interval=.001,
                                           preexec_fn=lambda cpu=cpu: os.sched_setaffinity(0, {cpu})))
            times.append(round((time.monotonic_ns() - start) / 1e6, 3))
            self.procs[i] = p
            if images is not None:
                require(image(self.paths[i]) == images[i], "startup changed WAL bytes")
            self.peers[i] = scope.enter_context(Client(self.base + i))
        emit(phase, owner_ids=list(owners), launch_to_pong_ms=times,
             launch_median_ms=median(times), launch_max_ms=max(times), **sample(self.procs.values()))

    def kill(self, owners):
        for i in owners:
            self.procs[i].kill()
        for i in owners:
            require(self.procs.pop(i).wait(timeout=10) == -signal.SIGKILL, "unexpected owner exit")
            self.cleanup.pop(i).close()
            del self.peers[i]

    def first(self, i):
        return (SLOTS * i + self.n - 1) // self.n

    def discover(self, tags):
        # Check every owner's complete map, including unavailable owners.
        rows = [[self.first(i), self.first(i + 1) - 1, [b"127.0.0.1", self.base + i,
                 f"{self.base + i:040x}".encode()]] for i in range(self.n)]
        for i, peer in self.peers.items():
            require(peer.command("CLUSTER", "SLOTS") == rows, f"incorrect slot map at {i}")
            j = (i + 1) % self.n
            s = self.first(j)
            reply = peer.command("GET", tags[s])
            require(isinstance(reply, Error) and reply == moved(s, self.base + j), "bad MOVED")


class Model:
    """An independent slot, FNV bucket and per-key version model."""
    def __init__(self, rounds):
        self.tags = prefixes()
        self.rounds = rounds
        self.state = bytearray(SLOTS * rounds)
        self.counts = [bytearray(4096)]

    def key(self, index):
        s, offset = divmod(index, self.rounds)
        return self.tags[s] + bytes([offset])

    @staticmethod
    def value(key, version):
        return (bytes([version]) + key).ljust(VALUE, b"\xff")

    def expand(self, n):
        self.counts = [bytearray(4096) for _ in range(n)]
        expected = [44] * n  # 16-byte signature and 28-byte clock
        for index, version in enumerate(self.state):
            if version:
                owner = index // self.rounds * n // SLOTS
                key = self.key(index)
                expected[owner] += 28 + len(key) + VALUE
                self.counts[owner][bucket(key)] += 1
        return expected

    def requests(self, i, indexes, action):
        for j in indexes:
            version = self.state[j]
            key = self.key(j)
            if action == "fill" and not version:
                b = bucket(key)
                if self.counts[i][b] == 16:
                    expected = Error(b"OOM bucket full")
                else:
                    self.counts[i][b] += 1
                    self.state[j] = 1
                    expected = b"OK"
                yield ("SET", key, self.value(key, 1)), expected
            elif action == "update" and j % self.rounds == 0 and version:
                self.state[j] = 2
                yield ("SET", key, self.value(key, 2)), b"OK"
            elif action == "read":
                yield ("GET", key), self.value(key, version) if version else None

    def check(self, fleet, action, phase):
        total = errors = misses = 0
        for i, peer in fleet.peers.items():
            first = fleet.first(i) * self.rounds
            last = fleet.first(i + 1) * self.rounds
            for start in range(first, last, DEPTH):
                indexes = range(start, min(start + DEPTH, last))
                batch = list(self.requests(i, indexes, action))
                if not batch:
                    continue
                requests, expected = zip(*batch)
                actual = peer.pipeline(requests)
                for request, answer, want in zip(requests, actual, expected, strict=True):
                    if answer != want or type(answer) is not type(want):
                        raise ValueError(f"{phase} owner {i} {request!r}: {answer!r} != {want!r}")
                    total += 1
                    errors += isinstance(answer, Error)
                    misses += answer is None
            require(peer.command("PING") == b"PONG", f"unexpected trailing reply at {i}")
        counts = [sum(row) for row in self.counts]
        emit(phase, action=action, owners=len(fleet.peers), commands=total, rejected=errors,
             misses=misses, live=sum(counts), available=sum(counts[i] for i in fleet.peers),
             min_live=min(counts), max_live=max(counts),
             state_sha256=sha256(self.state).hexdigest())
        return sum(counts)


def run(args, root):
    model = Model(args.rounds)
    source = root / "source"
    source.mkdir(mode=0o700)
    with ExitStack() as stack:
        initial = Fleet(stack, args, [source])
        single = model.check(initial, "fill", "standalone")
        model.check(initial, "read", "standalone_check")
        emit("standalone_full", **sample(initial.procs.values()))
        initial.kill([0])

    children = [root / str(i) for i in range(args.owners)]
    for child in children:
        child.mkdir(mode=0o700)
    initial = split(args, source, children, model.expand(args.owners))
    with ExitStack() as stack:
        fleet = Fleet(stack, args, children, initial)
        fleet.discover(model.tags)
        model.check(fleet, "read", "projected")
        accepted = model.check(fleet, "fill", "retry_refused")
        model.check(fleet, "read", "refilled")
        images = [image(path) for path in children]
        emit("capacity", standalone=single, cluster=accepted, ratio=round(accepted / single, 6),
             wal_bytes=sum(size for size, _ in images), **sample(fleet.procs.values()))

        lost = list(range(0, args.owners, 4))
        fleet.kill(lost)
        fleet.discover(model.tags)
        model.check(fleet, "update", "outage")
        model.check(fleet, "read", "survivors")
        require(all(image(children[i]) == images[i] for i in lost), "offline WAL changed")
        fleet.open(lost, images, "restart")
        fleet.discover(model.tags)
        model.check(fleet, "read", "rejoined")
        emit("final", wal_bytes=sum(image(p)[0] for p in children), **sample(fleet.procs.values()))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("--owners", type=int, default=97)
    parser.add_argument("--rounds", type=int, default=16, help="distinct candidates per slot")
    parser.add_argument("--cpus", type=int, nargs="+", help="owner CPUs followed by one driver CPU")
    args = parser.parse_args()
    args.ratdis = args.ratdis.resolve()
    available = sorted(os.sched_getaffinity(0))
    args.cpus = args.cpus or available[:2]
    if len(args.cpus) < 2 or not set(args.cpus) <= set(available) or len(set(args.cpus)) != len(args.cpus):
        parser.error("choose at least two distinct available CPUs")
    if not 2 <= args.owners <= 97 or not 1 <= args.rounds <= 32:
        parser.error("use 2 to 97 owners and 1 to 32 keys per slot for this bounded experiment")
    os.sched_setaffinity(0, {args.cpus[-1]})
    model = next((l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                  if l.startswith("model name")), "unknown")
    with tempfile.TemporaryDirectory() as tmp:
        mount = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", tmp], text=True).strip()
        emit("environment", sha256=sha256(args.ratdis.read_bytes()).hexdigest(), model=model,
             kernel=platform.release(), filesystem=mount, python=platform.python_version(),
             owners=args.owners, server_cpus=args.cpus[:-1], driver_cpu=args.cpus[-1],
             keys_per_slot=args.rounds, value_bytes=VALUE, candidates=args.rounds * SLOTS, depth=DEPTH)
        start = time.monotonic_ns()
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        driver = time.process_time()
        run(args, Path(tmp))
        elapsed = (time.monotonic_ns() - start) / 1e9
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        emit("complete", wall_s=round(elapsed, 3), driver_cpu_s=round(time.process_time() - driver, 3),
             children_user_s=round(after.ru_utime - before.ru_utime, 3),
             children_system_s=round(after.ru_stime - before.ru_stime, 3))


if __name__ == "__main__":
    main()
