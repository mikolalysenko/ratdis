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
from test_cluster import free_range
from test_journal import FRONTIER, boundary
from test_release import BLOCK, churn
from votes import HEAD, INSPECT, INSTALL, OK, PREPARE, Voter, bootstrap
from wire import Client, port_number, running


def seed(binary, src, mib):
    # Each SET updates the same key and contributes one 4 KiB record.
    # Generate the WAL once and use those exact bytes in every pair.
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


def sample(binary, path, reconnect):
    with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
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
        start = time.monotonic()
        proc = stack.enter_context(running(args, port, startup_timeout=240, poll_interval=.001))
        elapsed = time.monotonic() - start
        cpu = sum(cpu_seconds(p.pid) for p in processes) - prior
        result = dict(election_s=round(elapsed, 6), owner_cpu_s=cpu_seconds(proc.pid),
                      voter_cpu_s=round(cpu, 4))
        client = stack.enter_context(Client(port))
        if client.command("GET", "k") != BLOCK or any(v.ask(INSPECT)[2] != (2, 0, size) for v in voters):
            raise AssertionError("wrong recovered value or position")
        if reconnect:
            result["repair"] = rejoin(stack, client, processes[2], voters[2], home / "ratdis.mirror", size)
        return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--mib", type=int, default=32)
    parser.add_argument("--trials", type=int, default=5)
    parser.add_argument("--rejoin", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.mib <= 1023 or args.trials < 1:
        parser.error("use 1 to 1023 MiB and at least one trial")
    binaries = {"candidate": args.candidate.resolve()}
    if args.baseline:
        binaries = {"baseline": args.baseline.resolve(), **binaries}
    samples = {name: [] for name in binaries}
    with tempfile.TemporaryDirectory() as directory:
        path = seed(next(iter(binaries.values())), Path(directory), args.mib)
        hashes = {name: sha256(binary.read_bytes()).hexdigest() for name, binary in binaries.items()}
        print(json.dumps(dict(wal_bytes=path.stat().st_size, sha256=hashes)), flush=True)
        for trial in range(args.trials):
            for name in reversed(binaries) if trial % 2 else binaries:
                result = sample(binaries[name], path, args.rejoin)
                print(json.dumps(dict(trial=trial + 1, binary=name, **result)), flush=True)
                samples[name].append(result["election_s"])
    print(json.dumps(dict(median_election_s={k: median(v) for k, v in samples.items()})))


if __name__ == "__main__":
    main()
