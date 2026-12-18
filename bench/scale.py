#!/usr/bin/env python3
"""Same checked workload, one standalone owner or two fixed Redis slot owners."""
from argparse import ArgumentParser
from contextlib import ExitStack
from hashlib import sha256
import json
import multiprocessing
import os
from pathlib import Path
import platform
from statistics import median
import time

from compare import KEYS, TRACE, connect, cpu_seconds, exchange, finish, generate
from test_cluster import free_range, slot
from wire import running

CASES = ("standalone", "colocated", "spread")
REPEATS = 10
COMMANDS = 2 * TRACE * REPEATS


def client(channel, port, affinity, bank, seed):
    os.sched_setaffinity(0, affinity)
    tag = [b"b", b"a"][bank]  # slots 3300 and 15495
    keys = [b"{%s}:%08x" % (tag, i) for i in range(KEYS // 2)]
    assert all(slot(k) // 8192 == bank for k in keys)
    preload, batches = generate("mixed", 128, 8, seed, keys=keys)
    with channel, ExitStack() as stack:
        sockets = connect(stack, port, 8, preload, batches)
        channel.send("ready")
        channel.recv()
        start = time.monotonic_ns()
        exchange(sockets, batches, REPEATS)
        end = time.monotonic_ns()
        finish(sockets)
        channel.send((start, end))


def stop(process):
    process.join(timeout=1)
    if process.is_alive():
        process.kill()
        process.join()
        raise RuntimeError("worker failed to exit")
    if process.exitcode:
        raise RuntimeError(f"client exited with {process.exitcode}")


def receive(channel):
    if not channel.poll(60):
        raise TimeoutError("no client progress")
    return channel.recv()


def trial(binary, case, cpus, seed):
    context = multiprocessing.get_context("spawn")
    base = free_range(2)
    count = 1 if case == "standalone" else 2
    with ExitStack() as stack:
        owners = []
        for i in range(count):
            cpu = cpus[i] if case == "spread" else cpus[0]
            port = base + i
            argv = [str(binary), "--port", str(port)]
            if count > 1:
                argv += ["--cluster", str(base), str(count)]
            owners.append(stack.enter_context(running(
                argv, port, preexec_fn=lambda: os.sched_setaffinity(0, {cpu}))))
        channels = []
        for i in range(2):
            affinity = {cpus[2+i]} if len(cpus) >= 4 else set(cpus)
            parent, child = context.Pipe()
            process = context.Process(target=client, args=(
                child, base + i % count, affinity, i, seed + i))
            process.start()
            child.close()
            stack.callback(stop, process)
            channels.append(stack.enter_context(parent))
        for channel in channels:
            if receive(channel) != "ready":
                raise RuntimeError("unexpected client response")
        prior = [cpu_seconds(p.pid) for p in owners]
        for channel in channels:
            channel.send("go")
        times = [receive(channel) for channel in channels]
        elapsed = (max(t[1] for t in times) - min(t[0] for t in times)) / 1e9
        cpu = [(cpu_seconds(p.pid) - old) / elapsed for p, old in zip(owners, prior)]
        return dict(ops_s=round(COMMANDS / elapsed), seconds=round(elapsed, 6),
                    owner_cpu=[round(n, 3) for n in cpu])


def core(cpu):
    base = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
    try:
        return tuple(int((base / name).read_text()) for name in
                     ("physical_package_id", "core_id"))
    except OSError:
        return (None, cpu)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("--trials", type=int, default=6)
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--cpus", nargs=4, type=int, metavar=("S0", "S1", "C0", "C1"))
    parser.add_argument("--share", action="store_true", help="smoke test on two CPUs")
    args = parser.parse_args()
    cpus = args.cpus or sorted(os.sched_getaffinity(0))[:2 if args.share else 4]
    if (len(set(cpus)) != (2 if args.share else 4) or args.trials < 1
            or not set(cpus) <= os.sched_getaffinity(0)):
        parser.error("need four available CPUs or --share, and at least one trial")
    if not args.cpus and not args.share and core(cpus[0]) == core(cpus[1]):
        # Prefer two distinct server cores on a machine with SMT.
        j = next((i for i in (2, 3) if core(cpus[i]) != core(cpus[0])), 1)
        cpus[1], cpus[j] = cpus[j], cpus[1]
    binary = args.ratdis.resolve()
    cpuinfo = Path("/proc/cpuinfo").read_text().splitlines()
    model = next((l.split(":", 1)[1].strip() for l in cpuinfo
                  if l.startswith("model name")), "unknown")
    print(json.dumps(dict(sha256=sha256(binary.read_bytes()).hexdigest(), cpus=cpus,
                          cores=[core(cpu) for cpu in cpus],
                          model=model, seed=args.seed, kernel=platform.release(),
                          python=platform.python_version())), flush=True)
    rates = {case: [] for case in CASES}
    for t in range(args.trials):
        order = CASES[t % 3:] + CASES[:t % 3]
        result = {}
        for case in order:
            row = trial(binary, case, cpus, args.seed + 2 * t)
            rates[case].append(row["ops_s"])
            result[case] = row
        print(json.dumps(dict(trial=t + 1, commands=COMMANDS, **result)), flush=True)
    m = {k: median(v) for k, v in rates.items()}
    print(json.dumps(dict(median=m, spread_over_colocated=round(m["spread"] / m["colocated"], 4),
                          spread_over_standalone=round(m["spread"] / m["standalone"], 4))))


if __name__ == "__main__":
    main()
