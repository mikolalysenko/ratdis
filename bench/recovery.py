#!/usr/bin/env python3
"""Measure a loopback owner election with three matching live voters on Linux."""
from argparse import ArgumentParser
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
from statistics import median
import tempfile
import time

from compare import cpu_seconds
from native import main_thread_time
from test_cluster import free_range
from test_journal import FRONTIER, boundary
from test_release import BLOCK, churn
from votes import HEAD, INSPECT, INSTALL, OK, PREPARE, Voter, bootstrap
from wire import Client, port_number, running


def seed(binary, src, mib):
    # Each SET updates the same key and contributes one 4 KiB record.
    # Generate the WAL once and use those exact bytes in every trial.
    port = port_number()
    args = [binary, "--port", str(port), "--dir", src, "--init", "--compact-at-mib", "0"]
    with running(args, port), Client(port) as client:
        client.sock.settimeout(60)
        for _ in range(mib):
            if churn(client, 256) != [b"OK"] * 256:
                raise AssertionError("could not seed WAL")
    path = src / "ratdis.wal"
    if path.stat().st_size != 16 + (mib << 20):
        raise AssertionError("unexpected WAL length")
    return path


def upload(voter, path, point):
    with voter.running():
        if voter.ask(PREPARE, 1)[:2] != (OK, 1):
            raise AssertionError("voter did not grant seed term")
        with socket.create_connection(("127.0.0.1", voter.port), timeout=150) as stream:
            stream.sendall(voter.packet(INSTALL, 1, point))
            with path.open("rb") as source:
                if stream.sendfile(source) != point[-1]:
                    raise AssertionError("short seed transfer")
            if stream.recv(HEAD.size, socket.MSG_WAITALL) != voter.packet(OK, 1, point):
                raise AssertionError("seed was not installed")


def rejoin(stack, client, process, voter, mirror, size):
    process.kill()
    process.wait(timeout=10)
    if client.command("SET", "k", b"y" * len(BLOCK)) != b"OK":
        raise AssertionError("write with missing voter failed")
    end = size + 4096
    stack.enter_context(voter.running(startup_timeout=150))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if voter.ask(INSPECT)[2] == (2, 0, end):
                break
        except TimeoutError:
            continue  # A large INSTALL can keep the single voter loop busy.
        time.sleep(.02)
    else:
        raise TimeoutError("voter did not rejoin")
    replica = voter.path / "ratdis.replica"
    if os.getxattr(replica, FRONTIER) != boundary(end):
        raise AssertionError("wrong durable frontier")
    with replica.open("rb") as f, mirror.open("rb") as owner:
        base = HEAD.unpack(f.read(HEAD.size))[9]
        if base not in (size, end):
            raise AssertionError("unexpected snapshot length")
        while block := owner.read(65536):
            if f.read(len(block)) != block:
                raise AssertionError("voter and owner WAL differ")
        if f.read(1) or owner.tell() != end:
            raise AssertionError("wrong WAL length")
    return "append" if base == size else "install"


def wal_digest(path, header=b""):
    digest = sha256()
    with path.open("rb") as stream:
        if stream.read(len(header)) != header:
            raise AssertionError("wrong installed snapshot header")
        while block := stream.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def voter_time(processes):
    times = [main_thread_time(p.pid) for p in processes]
    return None if None in times else sum(times)


def sample(binary, path, digest, reconnect):
    with tempfile.TemporaryDirectory(dir=path.parent) as folder, ExitStack() as stack:
        dirs = [Path(folder) / f"v{x}" for x in range(3)]
        home = Path(folder) / "owner"
        for d in [*dirs, home]:
            d.mkdir(mode=0o700)
        group = bootstrap(dirs, binary=binary)
        port = free_range(4)
        voters = [Voter(d, port + i + 1, i, group=group, binary=str(binary))
                  for i, d in enumerate(dirs)]
        size = path.stat().st_size
        for v in voters:
            upload(v, path, (1, 0, size))
        processes = [stack.enter_context(v.running(startup_timeout=150)) for v in voters]
        args = [binary, "--port", str(port), "--dir", home, "--compact-at-mib", "0",
                "--quorum", str(group), *(v.address() for v in voters)]
        prior = sum(cpu_seconds(p.pid) for p in processes)
        before = voter_time(processes)
        start = time.monotonic()
        proc = stack.enter_context(running(args, port, startup_timeout=240, poll_interval=.001))
        elapsed = time.monotonic() - start
        after = voter_time(processes)
        owner = main_thread_time(proc.pid)
        cpu = sum(cpu_seconds(p.pid) for p in processes) - prior
        result = dict(election_s=round(elapsed, 6), owner_cpu_s=cpu_seconds(proc.pid),
                      voter_cpu_s=round(cpu, 4))
        if owner and before is not None and after is not None and after > before:
            result.update(owner_thread_ns=owner, voter_thread_ns=after - before)
        mirror = home / "ratdis.mirror"
        client = stack.enter_context(Client(port))
        if client.command("GET", "k") != BLOCK or wal_digest(mirror) != digest:
            raise AssertionError("wrong recovered value or mirror")
        point = (2, 0, size)
        for voter in voters:
            replica = voter.path / "ratdis.replica"
            header = voter.packet(9, 2, point)  # SNAPSHOT
            if (voter.ask(INSPECT)[:3] != (OK, 2, point)
                    or os.getxattr(replica, FRONTIER) != boundary(size)
                    or wal_digest(replica, header) != digest):
                raise AssertionError("wrong recovered voter position, frontier or contents")
        if reconnect:
            result["repair"] = rejoin(stack, client, processes[2], voters[2], mirror, size)
        return result


def order(names, trial):
    # Reverse adjacent pairs. Rotate triples to cover all six permutations.
    names = tuple(names)
    if len(names) == 3:
        start = trial // 2 % 3
        names = names[start:] + names[:start]
    return names[::-1] if trial % 2 else names


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--previous", type=Path, help="additional intermediate build to compare")
    parser.add_argument("--scratch", type=Path, help="directory on the filesystem being tested")
    parser.add_argument("--mib", type=int, default=32)
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--rejoin", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.mib <= 1023 or args.trials < 1:
        parser.error("use 1 to 1023 MiB and at least one trial")
    binaries = {key: path.resolve() for key, path in (
        ("baseline", args.baseline), ("previous", args.previous), ("candidate", args.candidate))
        if path is not None}
    samples = {name: [] for name in binaries}
    with tempfile.TemporaryDirectory(dir=args.scratch) as directory:
        path = seed(next(iter(binaries.values())), Path(directory), args.mib)
        hashes = {name: sha256(binary.read_bytes()).hexdigest() for name, binary in binaries.items()}
        digest = wal_digest(path)
        print(json.dumps(dict(wal_bytes=path.stat().st_size, sha256=hashes, wal_sha256=digest,
                              cpus=sorted(os.sched_getaffinity(0)))), flush=True)
        for trial in range(args.trials):
            for name in order(binaries, trial):
                result = sample(binaries[name], path, digest, args.rejoin)
                print(json.dumps(dict(trial=trial + 1, binary=name, **result)), flush=True)
                samples[name].append(result["election_s"])
    paired = {name: [old / new for old, new in zip(values, samples["candidate"])]
              for name, values in samples.items() if name != "candidate"}
    print(json.dumps(dict(median_election_s={k: median(v) for k, v in samples.items()},
                          median_paired_speedup={k: median(v) for k, v in paired.items()},
                          candidate_wins={k: sum(r > 1 for r in v) for k, v in paired.items()})))


if __name__ == "__main__":
    main()
