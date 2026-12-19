"""Run replayable concurrent register histories through faults on real TCP links.

The harness touches only temporary directories and loopback processes. No
privileges, packet-filter changes or access to an existing cluster are needed.
"""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import cache
import json
import os
from pathlib import Path
import random
import select
import signal
import socket
import tempfile
import threading
import time

from test_cluster import free_range
from votes import HEAD, Voter, bootstrap
from wire import Client, Error, server

HOST = "127.0.0.1"
UNKNOWN = object()
MODES = ("kill", "partition", "lose_ack", "torn_append", "slow", "minority", "pause", "race")
KEYS = (b"\0hot", b"k\r\n", b"")


def legal(history, first, last):
    """Linearizability by exhaustive search for each independent register.

    A completed return fixes both result and interval. A client that lost
    contact can have one outstanding call, allowed to take effect anywhere
    after invocation or have no effect. The recovered observation is last.
    """
    @cache
    def visit(left, value):
        if not left:
            return value == last
        cutoff = min(history[i][1] for i in left)
        for i in left:
            start, _, command, actual = history[i]
            if start > cutoff:
                continue
            if command[0] == "GET":
                expected, after = value, value
            elif command[0] == "GETDEL":
                expected, after = value, None
            elif command[0] in ("DEL", "UNLINK"):
                expected, after = int(value is not None), None
            elif command[0] == "SET":
                options = command[3:]
                applies = not (("NX" in options and value is not None) or
                               ("XX" in options and value is None))
                expected = value if "GET" in options else (b"OK" if applies else None)
                after = command[2] if applies else value
            else:
                raise AssertionError(command)
            rest = left - {i}
            if actual is UNKNOWN and visit(rest, value):
                return True
            if (actual is UNKNOWN or actual == expected) and visit(rest, after):
                return True
        return False

    return visit(frozenset(range(len(history))), first)


class Bridge:
    """One persistent owner-voter link, plus independent fault injection."""
    def __init__(self, port, target):
        self.port = port
        self.target = target
        self.fault = ""
        self.fired = threading.Event()
        self.stop = threading.Event()
        self.failed = None
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((HOST, port))
        self.sock.listen()
        self.thread = threading.Thread(target=self.forward, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(3)
        self.sock.close()
        if self.thread.is_alive() or self.failed:
            raise AssertionError(self.failed or "bridge did not stop")

    def forward(self):
        try:
            while not self.stop.is_set():
                if not select.select([self.sock], [], [], .03)[0]:
                    continue
                client, _ = self.sock.accept()
                with client:
                    if self.fired.is_set() and self.fault != "slow":
                        continue
                    try:
                        with socket.create_connection((HOST, self.target), timeout=1) as voter:
                            self.relay(client, voter)
                    except OSError:
                        continue
        except Exception as error:
            self.failed = error

    def relay(self, client, voter):
        for sock in (client, voter):
            sock.settimeout(1)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cutting = bytearray()
        while not self.stop.is_set():
            for src in select.select([client, voter], [], [], .03)[0]:
                block = src.recv(65536)
                if not block:
                    return
                dst = voter if src is client else client
                mode = self.fault
                if mode == "slow" and not self.fired.is_set():
                    self.fired.set()
                    time.sleep(.075)
                if mode == "torn_append" and src is client:
                    # Forward a whole header and only half a write group.
                    # Arming happens after the first two client calls finish.
                    cutting.extend(block)
                    if len(cutting) < HEAD.size:
                        continue
                    amount = HEAD.unpack_from(cutting)[10]
                    if amount == 0:
                        dst.sendall(cutting)
                        cutting.clear()
                        continue
                    cut = HEAD.size + amount // 2
                    if len(cutting) < cut:
                        continue
                    dst.sendall(cutting[:cut])
                    self.fired.set()
                    return
                if mode == "lose_first_write_ack" and src is voter:
                    # Arm only after installation of an empty WAL. Idle
                    # barriers can interleave before the first mutation.
                    cutting.extend(block)
                    if len(cutting) < HEAD.size:
                        continue
                    if HEAD.unpack_from(cutting)[9] > 16:
                        self.fired.set()
                        return
                    dst.sendall(cutting)
                    cutting.clear()
                    continue
                if mode == "partition" or (mode == "lose_ack" and src is voter):
                    self.fired.set()
                    return
                dst.sendall(block)


def worker(c, planned, ready, go):
    history = []
    for pos, op in enumerate(planned):
        if pos == 2:
            ready.wait(10)
            if not go.wait(10):
                raise RuntimeError("fault injection did not start")
        start = time.monotonic_ns()
        try:
            answer = c.command(*op)
        except (OSError, EOFError):
            history.append((start, float("inf"), op, UNKNOWN))
            break
        if type(answer) is Error:
            raise AssertionError((op, answer))
        history.append((start, time.monotonic_ns(), op, answer))
    return history


def stop(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=4)


class Drill:
    def __init__(self, root, pool):
        self.pool = pool
        self.root = root
        paths = [root / str(i) for i in range(3)]
        for p in [*paths, root / "active", root / "takeover"]:
            p.mkdir(mode=0o700)
        self.group = bootstrap(paths)
        self.paths = paths
        self.canary = None

    def owner(self, ports, port, role):
        return server("--quorum", str(self.group), *(f"{HOST}:{p}" for p in ports),
                      "--dir", self.root / role, "--compact-at-mib", "1", port=port)

    def run(self, iteration, rng, mode, counts):
        base = free_range(10)
        voters = [Voter(p, base+i+1, i, group=self.group) for i, p in enumerate(self.paths)]
        ports = [v.port for v in voters]
        with ExitStack() as stack:
            processes = [stack.enter_context(v.running()) for v in voters]
            bridges = [Bridge(base+i+4, v.port) for i, v in enumerate(voters)]
            for bridge in bridges:
                stack.callback(bridge.close)
            _, old = stack.enter_context(self.owner([b.port for b in bridges], base, "active"))
            clients = [stack.enter_context(Client(base)) for _ in range(4)]
            c = clients[0]
            assert c.command("GET", "checkpoint") == self.canary, "previous epoch lost"
            before = [rng.randbytes(16) for _ in KEYS]
            assert c.pipeline([("SET", k, v) for k, v in zip(KEYS, before)]) == [b"OK"] * len(KEYS)
            if iteration % 7 == 0:
                # Repeated replacements force a new generation close to a fault.
                batch = [("SET", b"pad", b"P"*4040)] * 250
                assert c.pipeline(batch) == [b"OK"] * len(batch)
                counts["padding_sets"] += len(batch)
            planned = []
            for _ in clients:
                commands = []
                for j in range(8):
                    k = rng.choice(KEYS)
                    # Alternate complete cycles of the original workload
                    # with conditional changes, empty strings and swaps.
                    # The first call after the barrier always writes so
                    # even a torn-append drill must encounter a record.
                    if iteration // len(MODES) % 2:
                        op = rng.choice(["SET", "SET", "GET", "GETDEL", "UNLINK"])
                        if j == 2:
                            commands.append(("SET", k, rng.randbytes(20), "GET"))
                        elif op == "SET":
                            flags = rng.choice([("NX",), ("XX",), ("GET",), ("NX", "GET"),
                                                ("XX", "GET", "KEEPTTL")])
                            commands.append((op, k, rng.randbytes(rng.choice([0, 20, 20])), *flags))
                        else:
                            commands.append((op, k))
                    else:
                        op = rng.choice(["SET", "GET", "DEL", "GET"])
                        if j == 2:
                            op = "SET"
                        commands.append((op, k, rng.randbytes(20)) if op == "SET" else (op, k))
                planned.append(commands)
            ready = threading.Barrier(len(clients) + 1)
            go = threading.Event()
            futures = [self.pool.submit(worker, c, seq, ready, go) for c, seq in zip(clients, planned)]
            ready.wait(10)
            victims = rng.sample(range(3), 2)
            if mode in ("partition", "lose_ack", "torn_append", "slow"):
                for i in victims:
                    bridges[i].fault = mode
            elif mode == "minority":
                stop(processes[victims[0]])
            elif mode == "pause":
                old.send_signal(signal.SIGSTOP)
                _, status = os.waitpid(old.pid, os.WUNTRACED)
                assert os.WIFSTOPPED(status)
            go.set()
            if mode in ("kill", "race"):
                time.sleep(rng.random()*.002)
                if mode == "race":
                    stop(processes[victims[0]])
                stop(old)
            if mode != "pause":
                history = [event for f in futures for event in f.result(timeout=12)]
                if mode in ("partition", "lose_ack", "torn_append", "slow"):
                    for i in victims:
                        assert bridges[i].fired.wait(1), (mode, "no traffic")
                if mode in ("partition", "lose_ack", "torn_append"):
                    assert old.wait(timeout=4) > 0, "served without a majority"
                if mode in ("slow", "minority"):
                    assert old.poll() is None and not any(x[3] is UNKNOWN for x in history)
                stop(old)
            for p in processes:
                stop(p)

            # Discard the owner completely. Recover from a random majority
            # with at least one original voter of every possible pair.
            recovered = rng.sample(range(3), 2)
            for i in recovered:
                stack.enter_context(voters[i].running())
            port, _ = stack.enter_context(self.owner(ports, base+7, "takeover"))
            with Client(port) as new:
                if mode == "pause":
                    old.send_signal(signal.SIGCONT)
                    history = [event for f in futures for event in f.result(timeout=12)]
                    assert old.wait(timeout=4) > 0
                    assert all(f.result()[-1][3] is UNKNOWN for f in futures)
                for k, first in zip(KEYS, before):
                    events = [e for e in history if e[2][1] == k]
                    last = new.command("GET", k)
                    assert legal(events, first, last), (mode, victims, recovered, k, first, events, last)
                self.canary = rng.randbytes(20)
                assert new.command("SET", "checkpoint", self.canary) == b"OK"
                counts["histories"] += len(KEYS)
                counts["calls"] += len(history)
                counts["set_options"] += sum(op[0] == "SET" and len(op) > 3 for _, _, op, _ in history)
                counts["getdel"] += sum(op[0] == "GETDEL" for _, _, op, _ in history)
                counts["uncertain"] += sum(e[3] is UNKNOWN for e in history)
                counts[mode] += 1
                counts["rounds"] += 1


def run(rounds, seed):
    if not __debug__:
        raise SystemExit("run without -O, assertions are required")
    start = time.monotonic()
    counts = Counter()
    with tempfile.TemporaryDirectory() as td, ThreadPoolExecutor(4) as pool:
        drill = Drill(Path(td), pool)
        rng = random.Random(seed)
        for i in range(rounds):
            mode = MODES[i % len(MODES)]
            try:
                drill.run(i, rng, mode, counts)
            except Exception:
                print(f"failed seed={seed} round={i} mode={mode}", flush=True)
                raise
            if i+1 == rounds or (i+1) % 50 == 0:
                print(json.dumps(dict(seed=seed, elapsed=round(time.monotonic()-start, 3),
                                      **counts), sort_keys=True), flush=True)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=16)
    parser.add_argument("--seed", type=int, default=20261219)
    args = parser.parse_args()
    if args.rounds <= 0:
        parser.error("rounds must be positive")
    run(args.rounds, args.seed)
