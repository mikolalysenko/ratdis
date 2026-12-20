#!/usr/bin/env python3
"""Run paired benchmarks of two checked builds and a Redis reference on the same CPUs."""
import argparse
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys

from scale import core


def pair():
    available = sorted(os.sched_getaffinity(0))
    if len(available) < 2:
        raise SystemExit("two logical CPUs required")
    first = available[0]
    second = next((cpu for cpu in available if core(cpu) != core(first)), available[1])
    return [first, second]


def measure(output, label, script, *args):
    argv = [sys.executable, "-B", Path(__file__).with_name(script), *map(str, args)]
    with (output / f"{label}.jsonl").open("x") as out:
        subprocess.run(argv, check=True, stdout=out)
    return [json.loads(line) for line in (output / f"{label}.jsonl").read_text().splitlines()]


def summarize(rows, reference):
    summary = dict(rows[-1])
    pairs = rows[1:-1]
    for key in (reference, "ratdis"):
        trials = [row[key] for row in pairs]
        cpu = [t["main_thread_ns_per_op"] for t in trials]
        summary[key] = dict(thread_ns_op=median(cpu) if None not in cpu else None,
                            p99_pipeline_us=median(t["pipeline_us"]["p99"] for t in trials))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("redis", type=Path)
    parser.add_argument("output", type=Path, help="new directory for raw results")
    parser.add_argument("--smoke", action="store_true", help="short run to exercise all measurement oracles")
    opts = parser.parse_args()
    cpus = pair()
    os.sched_setaffinity(0, cpus)
    opts.output.mkdir()
    model = next((s.split(":", 1)[1].strip() for s in Path("/proc/cpuinfo").read_text().splitlines()
                  if s.startswith("model name")), "unknown")
    env = dict(model=model, logical=cpus, physical=list(map(core, cpus)), kernel=platform.release(),
               smoke=opts.smoke, python=platform.python_version())
    print(json.dumps(env), flush=True)
    (opts.output / "environment.json").write_text(json.dumps(env) + "\n")
    # Volatile mode uses per-process random SipHash-2-4, so precomputed
    # 65,536-key placements overflow 16-way buckets without eviction.
    # Run the 16-way full-table probes in durable GET mode (FNV-1a, zero fsyncs
    # during timed reads) so all replies stay strictly exact.
    cases = {
        "mixed": [],
        "get": ["--workload", "get"],
        "set": ["--workload", "set"],
        "miss": ["--workload", "miss"],
        "full": ["--ways", 16, "--workload", "get", "--durable"],
        "leased": ["--ttl-ms", 3600000],
        "leased-full": ["--ttl-ms", 3600000, "--ways", 16, "--workload", "get", "--durable"],
        "skew": ["--hot-percent", 90],
        "depth1": ["--depth", 1],
        "durable": ["--durable"],
    }
    for label, switches in cases.items():
        # Run the same trace and reply checks against both references.
        for name in ("baseline", "redis"):
            reference = [opts.baseline, "--baseline"] if name == "baseline" else [opts.redis]
            repeats = {"durable": 8, "depth1": 1}.get(label, 16)
            args = ["--trials", 6, "--repeats", repeats]
            if opts.smoke:
                args = ["--trials", 1, "--commands", 2048, "--repeats", 1]
            result = measure(opts.output, name + "-" + label, "native.py", opts.candidate, *reference,
                             *args, *switches)
            print(json.dumps(dict(label=label, reference=name, **summarize(result, name))), flush=True)
    settings = (1, 2, 1) if opts.smoke else (8, 1024, 192)
    trials, blocks, repeats = settings
    results = measure(opts.output, "paths", "paths.py", opts.baseline, opts.candidate,
                      "--trials", trials, "--blocks", blocks, "--repeats", repeats)
    for case in [12, 64, 512, "check", "restart", "compact"]:
        rows = [r for r in results[1:] if r["case"] == case]
        print(json.dumps(dict(case=case, paired_wall=median(r["speedup"] for r in rows),
                              paired_cpu=median(r["baseline"]["cpu_seconds"] /
                                                r["candidate"]["cpu_seconds"] for r in rows))))


if __name__ == "__main__":
    main()
