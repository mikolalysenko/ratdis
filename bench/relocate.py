#!/usr/bin/env python3
"""Move fixed owner identities to new CPUs while querying all surviving ranges."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import signal
import subprocess
import tempfile
from threading import Event
import time

from fleet import SLOTS, emit, image, prefixes, require
from test_cluster import free_range, moved
from test_journal import FRONTIER, boundary
from test_wide import slot_map
from wire import Client, Error, frame, running


def verify(bank, client, populate=False):
    for i in range(0, len(bank), 64):
        keys = bank[i:i + 64]
        if populate:
            got = client.pipeline([("SET", key, b"\xff" + key) for key in keys])
            require(got == [b"OK"] * len(keys), "population failure")
        values = client.pipeline([("GET", key) for key in keys])
        require(values == [b"\xff" + key for key in keys], "missing or changed slot value")


def reject(args):
    result = subprocess.run([*args, "--check"], capture_output=True, timeout=10)
    require(result.returncode > 0, "an invalid or competing open succeeded")


class Owners:
    def __init__(self, stack, options, directory):
        self.stack = stack
        self.binary = options.ratdis.resolve()
        self.cpus = options.cpus
        self.n = options.owners
        self.base = free_range(self.n)
        self.mapping = slot_map(self.base, ["127.0.0.1"] * self.n)
        self.paths = [directory / f"original-{i}" for i in range(self.n)]
        self.bank = [[] for _ in self.paths]
        for slot, key in enumerate(prefixes()):
            self.bank[slot * self.n // SLOTS].append(key)
        self.watch = [bank[0] + b":lease" for bank in self.bank]
        self.values = [b"old"] * self.n
        self.deadline = {}
        self.cleanup, self.process, self.client, self.identity = {}, {}, {}, {}
        for i, path in enumerate(self.paths):
            path.mkdir(mode=0o700)
            self.launch(i, self.cpus[0], True)
            c = self.client[i]
            verify(self.bank[i], c, populate=True)
            require(c.command("SET", self.watch[i], self.values[i], "PX", 3_600_000) == b"OK", "SET PX")
            self.deadline[i] = c.command("PEXPIRETIME", self.watch[i])
            require(isinstance(self.deadline[i], int) and self.deadline[i] > 0, "invalid lease")
            self.check(i)

    def args(self, i, owner=None):
        port = self.base + (i if owner is None else owner)
        return [self.binary, "--dir", self.paths[i], "--port", str(port),
                "--cluster", str(self.base), str(self.n), "--compact-at-mib", "0"]

    def launch(self, i, cpu, init):
        port = self.base + i
        args = self.args(i)
        if init:
            args.append("--init")
        scope = self.cleanup[i] = self.stack.enter_context(ExitStack())
        # The child inherits this thread's affinity. No pre-exec hook can
        # deadlock on a lock held by the survivor traffic thread.
        prior = os.sched_getaffinity(0)
        os.sched_setaffinity(0, {cpu})
        try:
            p = scope.enter_context(running(args, port, poll_interval=.001))
        finally:
            os.sched_setaffinity(0, prior)
        require(os.sched_getaffinity(p.pid) == {cpu}, "wrong owner CPU")
        self.process[i] = p
        c = self.client[i] = scope.enter_context(Client(port))
        self.identity[i] = c.command("CLIENT", "ID")
        require(isinstance(self.identity[i], int) and self.identity[i] > 0, "invalid client ID")

    def check(self, i):
        c = self.client[i]
        c.sock.sendall(frame("CLUSTER", "SLOTS"))
        require(c.file.read(len(self.mapping)) == self.mapping, "advertised endpoint changed")
        require(c.pipeline([("GET", self.watch[i]), ("PEXPIRETIME", self.watch[i])]) ==
                [self.values[i], self.deadline[i]], "lease or value changed")

    def traffic(self, moving, stop_probes, held, progress):
        rounds = 0
        target = (moving * SLOTS + self.n - 1) // self.n
        redirect = moved(target, self.base + moving)
        peers = [(i, c) for i, c in self.client.items() if i != moving]
        while not stop_probes.is_set():
            write = held.is_set() and not progress.is_set()
            for i, c in peers:
                key = self.bank[i][0]
                commands = [("CLIENT", "ID"), ("GET", key), ("GET", self.bank[moving][0])]
                expected = [self.identity[i], b"\xff" + key, redirect]
                if write:
                    value = b"moved-" + str(moving).encode()
                    commands += [("SET", self.watch[i], value, "KEEPTTL"),
                                 ("GET", self.watch[i]), ("PEXPIRETIME", self.watch[i])]
                    expected += [b"OK", value, self.deadline[i]]
                result = c.pipeline(commands)
                require(isinstance(result[2], Error) and result == expected,
                        f"survivor {i} changed during handoff")
                if write:
                    self.values[i] = value
            rounds += 1
            if write:
                progress.set()
        return rounds

    def relocate(self, i, cpu, sig):
        stop_probes, held, progress = Event(), Event(), Event()
        source = self.paths[i]
        destination = source.with_name(f"cpu-{cpu}-{i}")
        require(not destination.exists(), "destination already exists")
        # The running owner must prevent another opener of its volume.
        reject(self.args(i))
        with ThreadPoolExecutor(max_workers=1) as worker:
            probes = worker.submit(self.traffic, i, stop_probes, held, progress)
            try:
                self.client[i].sock.sendall(frame("SET", self.watch[i], b"incomplete")[:-1])
                start = time.monotonic_ns()
                proc = self.process[i]
                proc.send_signal(sig)
                expected = 0 if sig == signal.SIGTERM else -sig
                require(proc.wait(timeout=10) == expected, "source process did not exit as expected")
                self.cleanup[i].close()
                # Simulate exclusive detach and reattach by renaming the
                # same directory. Never make a second copy of the data.
                with ExitStack() as stack:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    fd = os.open(source, flags)
                    stack.callback(os.close, fd)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.set()
                    before = image(source)
                    old = os.fstat(fd)
                    source.rename(destination)
                    parent = os.open(destination.parent, flags)
                    stack.callback(os.close, parent)
                    os.fsync(parent)
                    require(os.path.samestat(old, destination.stat()), "directory identity changed")
                    reject(self.args(i))
                    require(not source.exists(), "missing source directory recreated")
                    self.paths[i] = destination
                    reject(self.args(i))
                    if not progress.wait(timeout=10):
                        if probes.done():
                            probes.result()
                        raise TimeoutError("survivors failed to commit while volume was fenced")
                reject(self.args(i, owner=(i + 1) % self.n))
                subprocess.run([*self.args(i), "--check"], capture_output=True, check=True, timeout=10)
                require(image(destination) == before, "failed or offline open changed the durable prefix")
                self.launch(i, cpu, False)
                elapsed = (time.monotonic_ns() - start) / 1e6
                require(image(destination) == before, "reopen changed the durable prefix")
                self.check(i)
                fresh = b"resumed-" + str(i).encode()
                require(self.client[i].command("SET", self.watch[i], fresh, "KEEPTTL") == b"OK",
                        "replacement owner failed to commit")
                self.values[i] = fresh
                self.check(i)
                after = image(destination)
                require(after[0] > before[0], "replacement failed to extend WAL")
                with (destination / "ratdis.wal").open("rb") as log:
                    require(sha256(log.read(before[0])).hexdigest() == before[1],
                            "replacement overwrote the committed prefix")
            finally:
                stop_probes.set()
            rounds = probes.result()
        emit("relocation", owner=i, slots=len(self.bank[i]), old_cpu=self.cpus[0], new_cpu=cpu,
             stop=sig.name, survivor_rounds=rounds, persistent_updates=self.n - 1,
             stop_to_ready_ms=round(elapsed, 3), preexisting_bytes=before[0],
             appended_bytes=after[0] - before[0])

    def restart_again(self, i, cpu):
        proc = self.process[i]
        proc.kill()
        require(proc.wait(timeout=10) == -signal.SIGKILL, "replacement owner failed to exit")
        self.cleanup[i].close()
        path = self.paths[i]
        wal = path / "ratdis.wal"
        # Model an incomplete next append after all survivor commits.
        # Restrict fault injection to this stopped owner's temporary WAL.
        with ExitStack() as stack:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = image(path)
            tail = b"\0\xfftorn"
            with wal.open("ab") as file:
                file.write(tail)
                file.flush()
                os.fsync(file.fileno())
        reject(self.args(i))
        raw = wal.read_bytes()
        require(sha256(raw[:before[0]]).hexdigest() == before[1] and raw[before[0]:] == tail
                and os.getxattr(wal, FRONTIER) == boundary(before[0]), "offline check altered the WAL")
        self.launch(i, cpu, False)
        require(image(path) == before, "restart did not isolate the committed prefix")
        self.check(i)
        emit("restart", owner=i, stop="SIGKILL", committed_bytes=before[0], discarded_bytes=len(tail))

    def report(self):
        cpus = [next(iter(os.sched_getaffinity(self.process[i].pid))) for i in range(self.n)]
        for i in range(self.n):
            self.check(i)
            verify(self.bank[i], self.client[i])
        loads = [sum(len(self.bank[i]) for i, cpu in enumerate(cpus) if cpu == c) for c in self.cpus]
        emit("verified", clients=len(self.client), owner_cpus=cpus, slots_by_cpu=loads,
             checked_slots=sum(loads), largest_assignment=max(loads))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("--owners", type=int, default=7)
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--directory", type=Path, help="parent for a temporary local filesystem directory")
    options = parser.parse_args()
    available = sorted(os.sched_getaffinity(0))
    options.cpus = options.cpus or available[:2]
    if not 3 <= options.owners <= 128:
        parser.error("use 3 through 128 owners")
    if (not 2 <= len(options.cpus) <= options.owners or len(set(options.cpus)) != len(options.cpus)
            or not set(options.cpus) <= set(available)):
        parser.error("choose distinct available CPUs, from two through the owner count")
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=options.directory)))
        owners = Owners(stack, options, root)
        emit("initial", sha256=sha256(owners.binary.read_bytes()).hexdigest(), owners=owners.n,
             owner_cpus=[options.cpus[0]] * owners.n, cpus=options.cpus, checked_slots=SLOTS)
        changes = 0
        for i in range(owners.n):
            cpu = options.cpus[(i + 1) % len(options.cpus)]
            if cpu != options.cpus[0]:
                sig = signal.SIGTERM if changes % 2 == 0 else signal.SIGKILL
                owners.relocate(i, cpu, sig)
                changes += 1
        owners.restart_again(0, options.cpus[1])
        owners.report()


if __name__ == "__main__":
    main()
