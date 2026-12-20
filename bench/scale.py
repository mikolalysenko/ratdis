#!/usr/bin/env python3
"""Same checked workload on one owner or a fixed map, colocated and spread."""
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
from native import main_thread_time, thread_cost
from test_cluster import free_range, slot
from wire import Client, running

CASES = ("standalone", "colocated", "spread")
REPEATS = 10
DEPTH = 128


def tags(owners):
    if owners == 2:
        return [b"b", b"a"]  # Preserve the original trace at slots 3300 and 15495.
    banks = [None] * owners
    # Deterministic disjoint tags exercise all ranges, even at uneven sizes.
    for i in range(65536):
        tag = b"%04x" % i
        bank = slot(tag) * owners // 16384
        if banks[bank] is None:
            banks[bank] = tag
            if all(banks):
                return banks
    raise RuntimeError("could not find a key for every owner")


def distribute(total, owners, hot):
    """Integer counts with an exact total. Keep all workers active."""
    first = (total * hot + 50) // 100
    count = owners - int(bool(hot))
    each, extra = divmod(total - first, count)
    if each < 1:
        raise ValueError("too few units for every owner")
    return ([first] if hot else []) + [each + (i < extra) for i in range(count)]


def workload(owners, hot):
    # Divide fixed work in complete rounds per connection. Five rounds
    # ensure 10% of each worker's commands are writes, with no rounding.
    sockets = 8
    while sockets * owners > 128:
        sockets //= 2
    block = DEPTH * sockets * 5
    # For wide smoke tests, keep at least one block for every cold
    # worker even with 80% of traffic on one owner.
    target = max(2 * TRACE // block, 5 * (owners - 1))
    total = (target + owners - 1) // owners * owners
    blocks = distribute(total, owners, hot)
    return sockets, [n * block for n in blocks]


def client(channel, port, affinity, bank, tag, owners, trace, clients, repeats, seed):
    os.sched_setaffinity(0, affinity)
    keys = [b"{%s}:%08x" % (tag, i) for i in range(KEYS // owners // DEPTH * DEPTH)]
    if not all(slot(k) * owners // 16384 == bank for k in keys):
        raise RuntimeError("key routed to wrong bank")
    preload, batches = generate("mixed", DEPTH, clients, seed, keys=keys, trace=trace)
    with channel, ExitStack() as stack:
        try:
            sockets = connect(stack, port, clients, preload, batches)
        except ValueError as exc:
            if "-OOM bucket full" in str(exc):
                channel.send("oom")
                return
            raise
        channel.send("ready")
        if channel.recv() != "go":
            return
        cpu = time.process_time()
        start = time.monotonic_ns()
        exchange(sockets, batches, repeats)
        end = time.monotonic_ns()
        cpu = time.process_time() - cpu
        finish(sockets)
        channel.send((start, end, cpu))


def stop(process):
    process.join(timeout=5)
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


def server_cpu(cpus, case, i):
    return cpus[i % len(cpus)] if case == "spread" else cpus[0]


def client_affinity(cpus, n, i):
    reserved = cpus[n:]
    return {reserved[i % len(reserved)]} if reserved else set(cpus)


def servers(stack, binary, case, cpus, banks):
    count = 1 if case == "standalone" else banks
    base = free_range(count)
    owners = []
    for i in range(count):
        cpu = server_cpu(cpus, case, i)
        port = base + i
        argv = [str(binary), "--port", str(port)]
        if count > 1:
            argv += ["--cluster", str(base), str(count)]
        owners.append(stack.enter_context(running(
            argv, port, preexec_fn=lambda cpu=cpu: os.sched_setaffinity(0, {cpu}))))
    return base, owners


def trial(binary, case, cpus, seed, banks, traces, clients, repeats):
    for attempt in range(4):
        result = _trial_once(binary, case, cpus, seed, banks, traces, clients, repeats)
        if result is not None:
            if attempt:
                result["oom_restarts"] = attempt
            return result
    raise RuntimeError("repeated -OOM bucket full during scale.py preload")


def _trial_once(binary, case, cpus, seed, banks, traces, clients, repeats):
    context = multiprocessing.get_context("spawn")
    n = len(banks)
    with ExitStack() as stack:
        base, owners = servers(stack, binary, case, cpus, n)
        channels = []
        for i, tag in enumerate(banks):
            affinity = client_affinity(cpus, n, i)
            parent, child = context.Pipe()
            process = context.Process(target=client, args=(
                child, base + i % len(owners), affinity, i, tag, n, traces[i], clients, repeats, seed + i))
            process.start()
            child.close()
            stack.callback(stop, process)
            channels.append(stack.enter_context(parent))
        statuses = [receive(channel) for channel in channels]
        if any(s == "oom" for s in statuses):
            for channel, s in zip(channels, statuses):
                if s == "ready":
                    channel.send("abort")
            return None
        for s in statuses:
            if s != "ready":
                raise RuntimeError(f"unexpected client response: {s!r}")
        prior = [cpu_seconds(p.pid) for p in owners]
        thread_start = [main_thread_time(p.pid) for p in owners]
        for channel in channels:
            channel.send("go")
        times = [receive(channel) for channel in channels]
        commands = traces if len(owners) == n else [sum(traces)]
        costs = [thread_cost(start, main_thread_time(p.pid), count * repeats)
                 for p, start, count in zip(owners, thread_start, commands, strict=True)]
        elapsed = (max(t[1] for t in times) - min(t[0] for t in times)) / 1e9
        cpu = [(cpu_seconds(p.pid) - old) / elapsed for p, old in zip(owners, prior)]
        return dict(ops_s=round(sum(traces) * repeats / elapsed), seconds=round(elapsed, 6),
                    owner_cpu=[round(n, 3) for n in cpu], owner_ns_per_op=costs,
                    client_cpu=[round(t[2] / elapsed, 3) for t in times])


def capacity(binary, case, cpus, banks, attempts):
    """Count accepted distinct keys, then verify all hits and refusals."""
    saved = [bytearray() for _ in banks]
    with ExitStack() as stack:
        base, owners = servers(stack, binary, case, cpus, len(banks))
        peers = [stack.enter_context(Client(base + i)) for i in range(len(owners))]
        for write in (True, False):
            for i, (tag, count) in enumerate(zip(banks, attempts)):
                peer = peers[i % len(peers)]
                for start in range(0, count, DEPTH):
                    keys = [b"{%s}:%08x" % (tag, j) for j in range(start, min(start + DEPTH, count))]
                    if write:
                        for answer in peer.pipeline([("SET", k, k) for k in keys]):
                            if answer not in (b"OK", b"OOM bucket full"):
                                raise ValueError(f"unexpected capacity reply {answer!r}")
                            saved[i].append(answer == b"OK")
                    else:
                        expected = [k if saved[i][j] else None for j, k in enumerate(keys, start)]
                        if peer.pipeline([("GET", k) for k in keys]) != expected:
                            raise ValueError("capacity check lost or invented a key")
        counts = list(map(sum, saved))
        return dict(accepted=sum(counts), by_bank=counts, rejected=sum(attempts) - sum(counts))


def core(cpu):
    base = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
    try:
        pair = tuple(int((base / name).read_text()) for name in
                     ("physical_package_id", "core_id"))
        if min(pair) >= 0:
            return pair
    except (OSError, ValueError):
        pass
    return None, cpu


def placement(servers, workers, topology):
    """Report what this guest can actually establish about core sharing."""
    cores = [topology[cpu] for cpu in servers]
    clients = {topology[cpu] for worker in workers for cpu in worker}
    visible = all(package is not None for package, _ in cores)
    known = visible and all(package is not None for package, _ in clients)
    return dict(owner_cores=len(set(cores)) if visible else None,
                independent_owners=len(set(cores)) == len(cores) if visible else None,
                client_cores=len(clients) if known else None,
                shared_cores=sorted(set(cores) & clients) if known else None)


def paired(rows, control):
    ratios = [a / b for a, b in zip(rows["spread"], rows[control], strict=True)]
    return dict(median=round(median(ratios), 4), low=round(min(ratios), 4), high=round(max(ratios), 4))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("ratdis", type=Path)
    parser.add_argument("--trials", type=int, default=6)
    parser.add_argument("--repeats", type=int, default=REPEATS)
    parser.add_argument("--seed", type=int, default=20261218)
    parser.add_argument("--owners", type=int, default=2)
    parser.add_argument("--traffic", choices=("balanced", "skewed", "both"), default="balanced")
    parser.add_argument("--capacity", action="store_true", help="also verify 65,536 candidate keys per owner on average")
    parser.add_argument("--cpus", nargs="+", type=int, metavar="CPU")
    parser.add_argument("--independent-owners", action="store_true",
                        help="require a distinct visible Linux core per spread owner")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--share", action="store_true", help="smoke test sharing server CPUs with clients")
    mode.add_argument("--share-clients", action="store_true",
                      help="reserve one separate CPU shared by all client workers")
    args = parser.parse_args()
    if not 2 <= args.owners <= 128 or min(args.trials, args.repeats) < 1:
        parser.error("need 2 to 128 owners for the standalone comparison, positive trials and repeats")
    available = sorted(os.sched_getaffinity(0))
    # Use different physical cores before adding SMT siblings.
    topology = {cpu: core(cpu) for cpu in available}
    physical = {}
    for cpu in available:
        physical.setdefault(topology[cpu], cpu)
    order = list(physical.values()) + [cpu for cpu in available if cpu not in physical.values()]
    required = args.owners + (1 if args.share_clients else args.owners)
    cpus = args.cpus or order[:args.owners if args.share else required]
    if (len(set(cpus)) != len(cpus) or not set(cpus) <= set(available)
            or (not args.share and len(cpus) != required) or (args.share and not 2 <= len(cpus) <= args.owners)):
        parser.error(f"need {required} distinct available CPUs, or --share with 2 to {args.owners}")
    binary = args.ratdis.resolve()
    cpuinfo = Path("/proc/cpuinfo").read_text().splitlines()
    model = next((l.split(":", 1)[1].strip() for l in cpuinfo
                  if l.startswith("model name")), "unknown")
    servers_by_case = {case: [server_cpu(cpus, case, i)
                              for i in range(1 if case == "standalone" else args.owners)]
                       for case in CASES}
    workers = [sorted(client_affinity(cpus, args.owners, i)) for i in range(args.owners)]
    placements = {name: placement(servers, workers, topology) for name, servers in servers_by_case.items()}
    if args.independent_owners and not placements["spread"]["independent_owners"]:
        parser.error("need distinct visible cores for all spread owners. Check CPU placement and Linux sysfs")
    print(json.dumps(dict(sha256=sha256(binary.read_bytes()).hexdigest(), cpus=cpus,
                          cores=[topology[cpu] for cpu in cpus], server_cpus=servers_by_case,
                          placements=placements,
                          client_cpus=workers, share=args.share, share_clients=args.share_clients,
                          depth=DEPTH, repeats=args.repeats, keys_per_bank=KEYS // args.owners // DEPTH * DEPTH,
                          model=model, seed=args.seed, kernel=platform.release(),
                          python=platform.python_version())), flush=True)
    banks = tags(args.owners)
    for traffic in (("balanced", "skewed") if args.traffic == "both" else (args.traffic,)):
        hot = 80 if traffic == "skewed" else 0
        clients, traces = workload(args.owners, hot)
        details = dict(traffic=traffic, owners=args.owners)
        print(json.dumps(dict(**details, clients_per_bank=clients, commands_per_bank=[
            size * args.repeats for size in traces], slots=[slot(tag) for tag in banks])), flush=True)
        rates = {case: [] for case in CASES}
        for t in range(args.trials):
            order = CASES[t % 3:] + CASES[:t % 3]
            result = {}
            for case in order:
                row = trial(binary, case, cpus, args.seed + args.owners * t,
                            banks, traces, clients, args.repeats)
                rates[case].append(row["ops_s"])
                result[case] = row
            print(json.dumps(dict(**details, trial=t + 1, commands=sum(traces) * args.repeats, **result)), flush=True)
        m = {k: median(v) for k, v in rates.items()}
        print(json.dumps(dict(**details, median=m, spread_over_colocated=round(m["spread"] / m["colocated"], 4),
                              spread_over_standalone=round(m["spread"] / m["standalone"], 4),
                              paired_spread_over_colocated=paired(rates, "colocated"),
                              paired_spread_over_standalone=paired(rates, "standalone"))), flush=True)
        if args.capacity:
            attempts = distribute(args.owners * 65536, args.owners, hot)
            sizes = {case: capacity(binary, case, cpus, banks, attempts) for case in ("standalone", "spread")}
            print(json.dumps(dict(**details, attempted=attempts, capacity=sizes,
                                  capacity_ratio=round(sizes["spread"]["accepted"] /
                                                       sizes["standalone"]["accepted"], 4))), flush=True)


if __name__ == "__main__":
    main()
