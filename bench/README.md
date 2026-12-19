# Comparing ratdis with Redis

Use a Linux machine with at least two cores and a verified binary. From the project root run the following commands. Put scratch builds on an appropriate volume.

```sh
tools/redis-reference.sh ../redis-8.12.2
make check
python3 bench/compare.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --suite all
```

The primary measurement was [specified before implementing the server](../docs/log.md#before-measuring). Each server gets the same CPU, the driver gets a second CPU, and only one server runs at a time. Use `--cpus SERVER CLIENT` to choose two physical cores. The default uses the first two CPUs allowed by affinity. Record CPU topology, background load and filesystem with your results. The JSON lines include binary hashes, wall time, CPU time divided by wall time, individual rates and ratios of medians. Values near 1 for the driver indicate a possible client bottleneck.

* The default runs five paired trials of the primary 90/10 workload. Order alternates. Each trial uses a new deterministic trace shared across both servers. Startup, preloading, warmup, and teardown are excluded.
* Preload 16,384 distinct 12-byte keys and 64-byte binary values. Assign each client a disjoint, equally sized part of the key space so arrival order cannot change expected replies. Within that part keys are sampled uniformly, with replacement. No timed GET should miss.
* The precomputed trace contains exactly 163,840 commands. The initial value is the final write for each key, so repeating the trace preserves expected state. SETs issue new payloads throughout the trace. Every response byte is checked in the timed section. A mismatch aborts the trial.
* At depth 128 with 16 clients, keep at most one batch outstanding per client and replenish it on receipt. A timed trial repeats the trace 20 times (3,276,800 commands). `--suite all` adds GET-only, SET-only, 16-deep and unpipelined controls. Depth 1 with one client includes the full round trip and client overhead.
* `--suite durable` tests the same mixed workload at depth 128 with ratdis's synced journal and Redis AOF `appendfsync always` on the same temporary filesystem. Set `TMPDIR` to a local disk. The two servers can group writes differently. The durable suite is outside the volatile performance target.

This measures end-to-end loopback throughput. Different item sizes, misses, clocks, numbers of connections, traffic distributions, durability policies and physical networks can change the result substantially.

## Reproducing the published controls

See the [measurements and raw trial links](../docs/performance.md). From the project root, use a local disk for `TMPDIR`. Pick two distinct available cores with `--cpus` or leave it out to use the first two.

```sh
python3 bench/compare.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --suite all --trials 7
python3 bench/compare.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --suite durable --trials 7
python3 bench/stock.py bazel-bin/ratdis ../redis-8.12.2/src --trials 5
python3 bench/scale.py bazel-bin/ratdis --trials 6
```

`stock.py` runs the upstream redis-benchmark binary, verifies preloading, warms up both commands and checks every value length afterwards. Its traffic is randomized independently by the stock client. It reports throughput for separate SET and GET runs.

The default `scale.py` run needs four available logical CPUs. Use `--cpus SERVER0 SERVER1 CLIENT0 CLIENT1` to control placement or `--share` for a two-CPU smoke test. Two independent client processes each send a checked 90/10 trace to an 8,192-key bank. The tags `{b}` and `{a}` give slots 3300 and 15495. They divide traffic equally between the two owners. Both clients start after a common warmup barrier. Throughput counts both clients' commands over the interval from the first start to the last finish. The three cases rotate in order over trials. The optional `measure_shards` input in the manual GitHub build runs this same experiment.

### Uneven maps, traffic and effective capacity

Run the same three placements at an arbitrary small size, for example three owners on six independent logical CPUs.

```sh
python3 bench/scale.py bazel-bin/ratdis --owners 3 --traffic both --capacity --trials 6
python3 bench/scale.py bazel-bin/ratdis --owners 3 --share-clients --traffic both --capacity --trials 3
python3 bench/scale.py bazel-bin/ratdis --owners 5 --traffic both --trials 1 --repeats 1 --share
```

Each worker generates a disjoint, equally sized key bank with a single tag in its owner's range. The standalone and sharded placements use identical keys, values and commands in a given trial. `--traffic balanced` divides the trace equally across workers. `--traffic skewed` directs about 80% of requests to the first range. A block contains five 128-command rounds on each of that worker's sockets. The JSON reports exact per-bank request counts, slot IDs, client CPU fractions and owner CPU fractions. Ratios compare placements within a trial series. A busy client can limit measured scaling.

Use `--cpus` followed by one CPU per server and one per worker, servers first. The default prefers physical cores over SMT siblings where topology is available. With `--share-clients`, supply only one CPU after the servers. All workers share that dedicated CPU. For example, three servers and all their clients fit on four logical CPUs, although those clients can bottleneck the servers. The first JSON line lists each server's CPU for every placement and the allowed CPUs for each client. `--share` lets servers and clients compete for CPU time on two or more CPUs and is intended for smoke tests. This harness uses at most 128 workers to keep its standalone comparison within the socket and key budgets. It reduces connections per worker when needed. A deployment can have many more owners.

`--capacity` runs an additional untimed comparison with fresh processes. It attempts 65,536 distinct keys per owner on average, following the requested distribution. It reads every key back after all writes and checks each accepted value and each refusal. The ratio compares accepted keys in a spread cluster to those on one standalone owner. It depends on key distribution and bucket occupancy. A skewed workload can exhaust one owner's buckets while others remain mostly empty.

### Core placement on hosted runners

`--independent-owners` requires the spread owners to have distinct
(package, core) pairs from [Linux CPU topology](https://www.kernel.org/doc/html/latest/admin-guide/cputopology.html).
It rejects unknown topology and SMT overlap between owners. Default runs
still work if sysfs is unavailable. The `placements` object records the
number of cores per role and lists cores where clients share an owner's
core. Unavailable topology is marked `null`.

On a runner exposing four logical CPUs from two cores, use the two-owner
command below. The owners occupy different guest cores and the clients
use sibling threads. The second command requires three cores and at least
four logical CPUs. It gives all clients a single shared CPU. A
[hosted VM's CPU count](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)
alone cannot establish core independence or exclusive use of a host.

```sh
python3 bench/scale.py bazel-bin/ratdis --owners 2 --independent-owners --traffic both --trials 6
python3 bench/scale.py bazel-bin/ratdis --owners 3 --independent-owners --share-clients --traffic both --trials 6
```

In each case the same trial seed and key banks are used for every placement.
The `paired_spread_over_*` fields give the median and range of ratios
computed inside each trial. The original `spread_over_*` fields remain ratios
of medians. When Linux schedstat is available, `owner_ns_per_op` gives the
owner's main-thread CPU time per command sent to it.

### Cluster discovery

```sh
python3 bench/discovery.py bazel-bin/ratdis --counts 2 97 512 16384 --depths 1 4
python3 bench/discovery.py bazel-bin/ratdis --baseline /path/to/previous --trials 6 --peers 64
```

This Linux loopback test starts one owner with a precomputed map for the
chosen count. It pins the owner and driver to separate logical CPUs and
checks every byte against an independently encoded `CLUSTER SLOTS` reply.
The timed connection requests one or more maps at a time. Each sample
uses between 2 and 1,024 round trips, aiming for `--mib` MiB of replies.
It reports wall time, driver CPU and owner main-thread CPU per complete
map. With a baseline the order alternates and the speedups are medians
of paired ratios. This measures discovery on one node. It does not include
connecting to the advertised peers.

On the first trial, extra connections stay open while the test samples
Linux RSS, PSS and swap before admission, after admission, after PING,
after a single map and after a PING followed by a map in one pipeline.
`first_map` gives complete response latency across those connections,
each of which has sent PING. `first_prefix` times their next request,
the prefixed map. Each phase visits the extra clients serially.
Use `--peers 0` to skip these measurements.

```sh
python3 bench/discovery.py bazel-bin/ratdis --baseline /path/to/previous --counts 3 16384 --trials 6 --depths 4 --mib 1 --peers 0 --distinct-hosts --redirect-rounds 3
```

With `--distinct-hosts` every remote row advertises a different 15-byte
loopback address. The driver still contacts only owner zero. With
`--redirect-rounds N` each trial samples its resident memory and Linux
main-thread CPU time after the first successful PING, including child
setup and startup. Then, after discovery, the driver requests one binary
key per remote slot in a fixed permutation, in batches of up to 1,024.
It verifies each complete MOVED reply including the advertised address
and port. One warmup pass precedes N timed rounds. The output separates
driver CPU, owner CPU and elapsed time per command. Paired speedups use
the median of baseline time divided by candidate time.

```sh
python3 bench/discovery.py bazel-bin/ratdis --baseline /path/to/previous --counts 16384 --readers 1 4 --probes 512
```

With `--readers` each trial also measures small GET latency on slot zero,
first alone, then alongside the requested numbers of map readers. Each
reader keeps four discovery requests outstanding. The driver checks every
received byte, including the remaining replies after timing. The `get`
field reports latency percentiles and the number of discovery bytes
received during the GET sample. The same driver schedules all reads and
prioritizes ready GETs. Its own CPU time and scheduling delays can affect
the result, especially when the driver and owner share physical resources.

A local development comparison kept the 64 KiB segment limit. A prototype
allowed 256 KiB when a single event was ready. In six paired trials at
16,384 rows it used 16–18% less owner CPU per map. During sustained
discovery by one client, the median of the small GET p95 measurements
rose from 71 to 109 µs. A 128 KiB variant raised it from 69 to 85 µs.
A single ready event does not exclude another request arriving during
the send. The two-CPU VM had variable scheduling delays. These measurements
guided the choice of cap and do not establish end-to-end speedups.
The comparison used optimized development builds, depths 1 and 4,
`--mib 32 --readers 1 4 --probes 192 --peers 0`.

### Relocating intact owners

```sh
python3 bench/relocate.py bazel-bin/ratdis --owners 7
```

This Linux exercise starts every owner on the first of two permitted
CPUs. Use `--cpus` to choose two or more distinct CPUs. All owners
use private temporary directories on a local filesystem supporting
[the journal operations](../docs/storage.md). The driver loads one
binary key per slot plus an expiring key per owner. It redistributes
owners round-robin, keeping each owner's address, port and journal.
A directory rename under an exclusive lock models a volume transfer.
The driver waits for each old process to exit and never creates a
second copy. A real transfer requires [external fencing](../docs/scaling.md#fencing-and-restart).

The driver alternates SIGTERM and SIGKILL after an incomplete request.
Every surviving connection checks its ID, a local key and a redirect
to the affected owner. It commits a change with `KEEPTTL` while the
volume is locked. The driver checks refusal of competing opens, the
missing old path and a wrong owner identity. Each restart must recover
the exact prefix, marker, value and deadline. A fresh write must extend
that prefix and preserve the deadline. After all moves the driver
kills owner zero again and appends six bytes past the committed boundary
in its stopped temporary journal. The offline check must reject that
tail and leave every byte intact. Ordinary startup must recover exactly
the committed prefix. The final pass checks all 16,384 slots and every
advertised range. Automatic compaction is disabled.

`stop_to_ready_ms` includes lock acquisition, negative probes, a survivor
write round, an offline check and startup. `slots_by_cpu` counts slots
assigned to each CPU. These observations exercise local restart and
placement. They cannot predict cross-host transfer time or throughput.

### Durable expansion and partial outages

To test many live owners with a single driver, use a local volume
supporting [the journal operations](../docs/storage.md) for `TMPDIR`.
Leave consecutive loopback ports below the ephemeral range free and allow
enough processes, file descriptors and memory for the chosen size.
The harness uses private temporary directories and stops the owners on
exit. The default launches 97 owners. Start smaller on a constrained host.

```sh
python3 bench/fleet.py bazel-bin/ratdis --owners 3 --rounds 1
python3 bench/fleet.py bazel-bin/ratdis --owners 97 --rounds 16
```

The driver enumerates every Redis slot in order. For each slot it tries
`--rounds` distinct five-byte binary keys with a common tag and 64-byte
values. It computes the exact expected assignments, bucket refusals and
values independently. The standalone process is killed after checking all
replies. An offline split must leave its file intact and produce a stamped
image of the expected length for every destination. Slot order can leave
some initial children empty. With all new owners running, the driver
compares every projected hit and miss, retries the refused keys and checks
all candidates again. The accepted count concerns this finite workload.

The driver then sends SIGKILL to every fourth owner starting with owner 0.
It changes one available value per occupied slot where the first candidate
was accepted, reads every remaining candidate and brings the lost owners
back on their original ports. It checks every WAL hash and frontier on
restart and every key after rejoining. It compares complete slot maps and
checks a neighboring redirect at each live owner before, during and after
the outage. Each owner has a single local journal. The test exercises
process loss with intact storage. Lost ranges are unavailable until restart.

The last CPU in `--cpus` is for the client. Earlier CPUs host owners in
round-robin order. The default uses the first two allowed CPUs, one for all
servers and one for the driver. This is a capacity and restart test.
The single driver visits owners sequentially. Launch samples run from
before process creation to the first successful PING with 1 ms retry
intervals. Memory samples sum the owners' [Linux smaps_rollup](https://www.kernel.org/doc/html/latest/filesystems/proc.html)
counters. RSS can count shared pages more than once. PSS apportions them
across mappings. Neither sample includes the driver or kernel socket memory
and neither is a peak bound. [Child CPU times](https://man7.org/linux/man-pages/man2/getrusage.2.html)
include all owner lifetimes and the splitter. A warm page cache and shared
CPUs or storage can affect every timing.

#### A checked 97-owner run

One [recorded run](results/fleet-2ad3fe7.jsonl) used the
[checked executable for 2ad3fe7](https://github.com/mikolalysenko/ratdis/actions/runs/50507015593)
on a shared Core i5-12600H Linux host with ext4. All owners shared
logical CPU 13 and the driver ran on 14. The processes ran at reduced
priority in a private network namespace. There were 16 candidate keys
per slot and one local journal per process.

| Phase | Observations |
| --- | --- |
| Fill one owner | 65,536 accepted and 196,608 full-bucket refusals |
| Split into 97 directories | 6,357,008 source bytes and 6,361,260 total child bytes in 1.672 s |
| Retry the refusals | 262,144 hits, 2,688 to 2,704 keys per owner, summed RSS 144,512 KiB and PSS 107,943 KiB |
| Kill 25 owners | 72 survivors accepted 12,162 changes and served all 194,592 keys assigned to them |
| Restart those 25 | Median 28.489 ms and maximum 59.417 ms from launch to PONG with a warm filesystem cache |
| Check all owners | All 262,144 values matched, including the writes during the outage |

The fourfold increase in accepted keys exhausted the candidate set.
The run does not measure maximum capacity or parallel throughput. The
full sequence took 134.719 s of wall time, 6.810 driver CPU seconds and
2.090 child CPU seconds. Check the raw samples before comparing timings
on other hosts.

## Native latency and saturation controls

The [native driver](driver.c) runs in a separate process and shares the original Python trace generator. It builds with GCC on Linux. It sends the exact request bytes over loopback, checks every response fragment against the independent expected stream during timing and verifies a final PING on every connection. A missing, mismatched or extra reply fails the run. Startup, preloading, one warm trace and quantile sorting are excluded.

```sh
python3 bench/native.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --trials 7
python3 bench/native.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --depth 1 --repeats 2
python3 bench/native.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --workload miss
python3 bench/native.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --hot-percent 90
python3 bench/native.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --size 4096 --commands 20480 --repeats 4
python3 bench/native.py bazel-bin/ratdis ../redis-8.12.2/src/redis-server --durable --repeats 32
```

* Each sample starts immediately before sending a pipeline and ends when the client has checked its last byte. Percentiles use the nearest rank. At depth 1 these are command round trips. At larger depths they describe a whole pipeline and include time spent serving other sockets on the client. Dividing by depth would give a misleading command latency.
* By default, poll for readable sockets and refill each as soon as its pipeline completes. The alternative `--order round` waits for the sockets in a fixed rotation like the original Python driver. Both are closed-loop measurements. They exclude queuing before admission, so they cannot establish service levels at a fixed offered rate.
* The CPU fractions compare process CPU seconds with wall time. The server figure uses Linux process ticks. Near 1.0 on the client, the experiment may measure the generator's limit. The process IO counters include all operations Linux accounts to that process. They are not direct counts of durable commits or physical device operations.
* With `--hot-percent 90`, 90% of choices come from a 1% subset of each client's keys, with the remainder selected uniformly from the full range. For `--workload miss`, requests use disjoint keys of the same width. The default mixed case retains the original seed, key assignment and overwrite sequence.

### Comparing two Ratdis builds

With `--baseline`, the second executable also receives Ratdis options. The
first executable is the candidate. The last line includes both the ratio of
median throughput and the range and median of the per-trial paired ratios.
Use `--ways N` to fill every bucket with exactly N keys. This changes the key
sample to measure probing at a specific occupancy, including all 65,536 cells
at N = 16. Keys are shuffled before distributing them among clients. The
default 16,384-key trace keeps its natural bucket skew and the shared
eight-byte prefix of the original labels.
`--write-percent` sets the share of SET overwrites for `--workload mixed`.

Use `--key-size N` to measure binary keys from 4 through 512 bytes, including
the inline boundary at 30 and 31 bytes. The first byte distinguishes hits
from misses, the next three encode a unique counter and the rest are seeded
random bytes. Without `--ways`, the generator takes the first 16,384 such
keys, skipping a candidate if its bucket already has 16 entries.

Use `--namespaces N` for randomly interleaved eight-byte prefixes, or
`--client-namespaces` for one prefix per connection. These modes generate
keys with an eight-byte label such as `app:0000`, a four-byte counter
and any remaining bytes chosen pseudorandomly. Their minimum and default
key size is 12 bytes. Compare equal key sizes, client counts and pipeline
depths to see how much the access order matters.

```sh
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --trials 6
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --ways 16 --workload miss --trials 6
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --ways 12 --write-percent 50 --size 32 --trials 6
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --key-size 30 --trials 6
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --key-size 31 --trials 6
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --key-size 24 --namespaces 16 --trials 6
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --key-size 24 --client-namespaces --trials 6
```

When Linux provides `/proc/PID/schedstat`, `main_thread_ns_per_op` reports
the server's main-thread CPU time divided by timed commands. This helps
spot contention on a shared machine. It excludes time descheduled or
blocked on I/O and CPU time on helper threads. Use wall-clock throughput
and latency for end-to-end comparisons.

### Leases and paired suite

Use `--ttl-ms 3600000` on `native.py` to set an hour-long TTL on every preload
and timed write. This case exercises lookup in buckets with many leased keys.
Use a lease longer than the whole trial. Unexpected expiration fails the reply
check.

```sh
python3 -B bench/suite.py ./new/ratdis ./old/ratdis ./redis-server ./results
```

[The suite](suite.py) pins the server and load generator to different physical
cores when Linux exposes them. It writes per-trial JSONL into a new directory
and prints summaries. The matrix covers reads, writes, misses, occupancy,
leases, skew, a depth-one pipeline, durability, slot queries and recovery.
Every single-owner case pairs the candidate with Redis and with the earlier
checked Ratdis executable. Slot and recovery comparisons use only the two
Ratdis builds.
Use `--smoke` to exercise the harness with short traces.

The optional `measure_server` input of the [check workflow](../.github/workflows/check.yml)
rebuilds the [5c3a836 baseline](https://github.com/mikolalysenko/ratdis/tree/5c3a836e2fdd71cedb1a3d05177516697a03a494)
with the candidate's Rattle toolchain. The job checks the candidate first,
then runs both binaries on the same runner and uploads the raw `paired-trials`
artifact. It keeps the two- and three-owner trials in `measure_shards` separate.

### Comparing replicated reads

Use `--quorum` with `--baseline` for a fresh three-voter group per executable
and trial. The owner and voters all share the selected server CPU. The
client uses the other CPU. Every directory is temporary. A final INSPECT
checks that all three voters agree on the promised term and accepted
position. The measured interval excludes election and this final check.

```sh
python3 bench/native.py bazel-bin/ratdis /path/to/old/ratdis --baseline --quorum --workload get --ways 1 --depth 1 --commands 32768 --repeats 1 --trials 6
```

The owner still needs fresh majority confirmation for each group of reads.
`voter_ns_per_op` gives one main-thread cost per voter in member order when
Linux schedstat is available. Add these to the owner's
`main_thread_ns_per_op` for the combined CPU cost per client command. Use
the latency samples for the whole round trip. These loopback trials do
not measure independent disks or network distance between machines.

## Key-slot queries and WAL recovery

```sh
python3 -B bench/paths.py ./old/ratdis bazel-bin/ratdis --trials 6
```

Use a pair of Linux binaries with compatible WAL formats. The script pins the
server and client to distinct CPUs, alternates the order, and prints JSON lines
with binary digests and paired observations. `speedup` divides baseline elapsed
time by candidate elapsed time.

* `--only slots` measures complete pipelined `CLUSTER KEYSLOT` requests with 12,
  64 and 512-byte binary keys without opening braces. Every reply must match
  Python's independent XMODEM calculation. The per-operation thread cost uses
  Linux schedstat around the timed interval where available.
* `--only wal` builds a temporary journal of 4 KiB overwrites using the baseline.
  The default is 16,384 records, about 64.5 MiB. It runs both `--check` and real
  restarts. Every restart must return the last value, and both modes must leave
  the WAL digest and committed length unchanged. The startup timer includes
  polling for a successful PING at 10 ms intervals. The CPU totals cover the
  whole child process. The wall timer excludes verification and teardown.
* `--only compact` reopens an identical, freshly synced copy of that workload
  with a 1 MiB compaction threshold. A successful PING is polled at 0.5 ms
  intervals. Each generation must retain the exact signature, cell, last
  value and deadline, with a valid single record, matching frontier and no
  leftover stage. Input preparation, GET and integrity checks are untimed.
  Runs that include this case use at least eight blocks to cross the threshold.

Choose a local, xattr-capable filesystem with `--scratch`. These are warm-cache
measurements. A memory-backed volume measures replay and copying under those
conditions. Physical storage, flush latency and cold page faults can change the
results substantially.

### Comparing replica APPEND and recovery

[The voter driver](voter.py) initializes a temporary group for each run and
starts one voter. It installs a snapshot with a fixed number of keys per
bucket. Each timed request overwrites a seeded random sample of existing
keys in their original WAL slots. One client sends one batch at a time on
a persistent connection and checks each reply byte for byte.

```sh
python3 bench/voter.py bazel-bin/ratdis /path/to/old/ratdis --trials 6
python3 bench/voter.py bazel-bin/ratdis /path/to/old/ratdis --ways 4 --finite --trials 6
```

The defaults fill all 65,536 slots and issue 16 APPENDs of 4,096 records
each. Each record holds a 12-byte key and an 8-byte value. Use `--finite`
to exercise finite deadlines. Timing includes transmission, validation,
persistence and the acknowledgement. `main_thread_ns_per_record` is the
voter CPU cost from Linux schedstat when available. These single-voter
figures exclude election, quorum fan-out and owner processing.

The driver compares the full accepted WAL with the expected bytes, kills
the voter, times offline `--check`, and reopens the voter to compare the
accepted bytes again. The offline figures include process startup on a
warm page cache. This exercises process restart with the kernel running.
