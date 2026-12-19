# Ratdis performance

## Checked slot lookups and journal replay

[Eight paired trials](../bench/results/7124c1c-paths.jsonl) compared the
[5c3a836 binary](https://github.com/mikolalysenko/ratdis/actions/runs/50496748240)
with the [7124c1c binary](https://github.com/mikolalysenko/ratdis/actions/runs/50499856018).
Both executables came from the optimized proof build. The latter adds sliced
checksums, vector search, filtered buckets and flexible owner counts through
255. These results predate the RESP specialization and later storage work.

The server and client occupied logical CPUs 13 and 14 in a shared Linux
7.0.14-8-pve environment on an Intel Core i5-12600H. Each pair alternated
execution order. The speedups below are medians of the eight individual
baseline-to-candidate time ratios. The two times in each row are separate
medians, which can yield a different ratio.

| Operation | Baseline wall | Candidate wall | Wall speedup (range) | CPU speedup |
| --- | ---: | ---: | ---: | ---: |
| Check a 129 MiB journal | 1.893 s | 0.161 s | 13.36× (10.09–14.02) | 13.53× |
| Start through successful PING | 1.962 s | 0.323 s | 6.93× (4.92–7.23) | 7.25× |

The warm journal held 32,768 overwrites of one 4,096-byte value. Every restart
included the normal replacement and sync path. The harness checked the final
value and verified the WAL digest and committed frontier after every run.
Cold media, many distinct keys or physical flush delays may dominate elsewhere.

| KEYSLOT key | Baseline CPU ns/op | Candidate CPU ns/op | CPU speedup | Wall speedup (range) |
| --- | ---: | ---: | ---: | ---: |
| 12 bytes | 340 | 215 | 1.61× | 1.01× (0.85–1.91) |
| 64 bytes | 1,052 | 264 | 3.94× | 1.24× (0.80–4.47) |
| 512 bytes | 7,151 | 853 | 8.35× | 2.37× (0.79–8.04) |

Each timed trial queried 393,216 binary keys and checked every reply against
an independent XMODEM calculation. These keys lack opening braces, forcing a
whole-key scan. Main-thread CPU cost fell in every pair. Large wall-time
variation on the shared host included regressions in individual trials.
No ordinary GET throughput claim follows from the slot measurements.

See [CPU paths and proofs](fast-paths.md) and the [benchmark protocol](../bench/README.md#key-slot-queries-and-wal-recovery).

```sh
python3 -B bench/paths.py ./old/ratdis ./new/ratdis --trials 8 --blocks 1024 --repeats 192
```

See the [paired lookup results](lookup.md#checked-comparison) for 44 additional pairs covering hits, misses, overwrites and full buckets.

## Durable groups after readiness coalescing

The [aee4c24 checked executable](https://github.com/mikolalysenko/ratdis/actions/runs/50428816354) can add ready sockets to a group with up to three zero-timeout polls. A second readiness report for the same peer cannot grant it a second turn. Data and metadata still get separate flushes.

With the [native driver](../bench/native.py) and `--durable --repeats 16 --trials 3`, each side ran 2,621,440 commands per timed trial, 16 clients, 128 commands per pipeline. The request mix and machine are the same as the next section. The driver processes sockets as they become readable. The ratdis WAL grew by 26 MiB per trial.

| Pair | ratdis ops/s | Redis ops/s | ratdis p99, ms | Redis p99, ms |
| --- | ---: | ---: | ---: | ---: |
| 1 | 667,006 | 210,649 | 4.98 | 39.70 |
| 2 | 642,350 | 537,376 | 6.14 | 6.79 |
| 3 | 637,288 | 512,160 | 8.67 | 6.63 |

[Raw native trials](../bench/results/aee4c24-durable-native.jsonl) give a median throughput ratio of **1.25×**. Each p99 spans a full pipeline from send to verified reply. Redis had lower p99 latency in the third pair. The shared virtual disk had substantial variability. Comparing this directly with the older Python experiment would conflate the driver, duration, disk conditions and code changes.

## After the durability and command changes

The [checked artifact at bef79fb](https://github.com/mikolalysenko/ratdis/actions/runs/50426318333) ran the original comparison with both the table invariants and the two-flush commit protocol. The primary workload met the 2× target in all seven pairs. The shallow-pipeline and durable results make the scope important. These are end-to-end loopback rates, including the Python client. Ratios divide the two medians. Ranges show the slowest and fastest paired ratios.

| Workload | Clients | Pipeline | ratdis ops/s | Redis ops/s | Ratio | Paired range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **90% GET hits, 10% SET overwrites** | **16** | **128** | **5,322,842** | **1,839,169** | **2.89×** | 2.08–3.21× |
| GET hits | 16 | 128 | 5,520,175 | 2,018,824 | 2.73× | 2.07–3.04× |
| SET overwrites | 16 | 128 | 4,078,838 | 1,579,752 | 2.58× | 2.42–2.77× |
| Mixed | 16 | 16 | 1,815,996 | 1,086,821 | 1.67× | 0.60–1.69× |
| Mixed | 16 | 1 | 106,455 | 132,350 | 0.80× | 0.19–1.18× |
| Mixed | 1 | 1 | 49,481 | 31,647 | 1.56× | 1.19–1.72× |
| Mixed, synchronous durability | 16 | 128 | 70,470 | 120,761 | 0.58× | 0.50–2.69× |

The [volatile raw data](../bench/results/bef79fb-volatile.jsonl) show the driver using a median 99% of its own CPU with ratdis at depth 16 and with Redis at depth 1 across 16 connections. Those ratios cannot isolate server capacity. The [durable data](../bench/results/bef79fb-durable.jsonl) show large swings on this shared virtual disk. Each timed durable trace wrote only 3.25 MiB. The ratdis median is below Redis with AOF and appendfsync always. These short observations do not predict physical-device throughput or demonstrate crash durability.

Rattle whole-program O3, Redis 8.12.2, i5-12600H on Linux 7.0.14-8-pve, Python 3.13.5. The same pair of cores as below was used. The first line of each JSONL gives both executable digests. Use the [reproduction commands](../bench/README.md) for details and the native driver for separate latency controls.

## Original MVP, 18 December 2026

The [target fixed before implementation](https://github.com/mikolalysenko/ratdis/blob/6f4c571a88bd5d8fc27cfc5318cb3453384c1efb/docs/log.md#before-measuring) was 2× Redis throughput on a pipelined, in-memory cache workload. The checked executable achieved **5,178,332 vs 1,833,597 operations/s**, or **2.824×**, on that workload. This is a measurement on one system. [Algorithmic work bounds](properties.md#deriving-a-command-bound) answer a different question.

### Paired measurements

Rates are median successful commands per second over seven trials of each server. Ratios divide the two medians. The final column gives the range of individual paired ratios, which shows variation hidden by the median. All replies were checked against the expected bytes during timing.

| Workload | Clients | Pipeline | ratdis ops/s | Redis ops/s | Ratio | Paired range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **90% GET hits, 10% SET overwrites** | **16** | **128** | **5,178,332** | **1,833,597** | **2.82×** | 2.19–3.12× |
| GET hits | 16 | 128 | 5,325,153 | 1,997,662 | 2.67× | 1.49–2.87× |
| SET overwrites | 16 | 128 | 4,020,670 | 1,528,943 | 2.63× | 2.57–2.82× |
| Mixed | 16 | 16 | 1,799,249 | 1,064,535 | 1.69× | 1.61–2.01× |
| Mixed | 16 | 1 | 120,200 | 131,464 | 0.91× | 0.71–0.95× |
| Mixed | 1 | 1 | 54,133 | 43,007 | 1.26× | 1.17–1.49× |
| Mixed, synchronous durability | 16 | 128 | 707,386 | 497,242 | 1.42× | 0.91–1.62× |

Redis won all seven mixed, 16-client, depth-1 pairs. The driver used a median 0.97 CPU for ratdis and 0.99 for Redis there. It also used 0.99 CPU for ratdis at depth 16. These are client-inclusive results. With deep pipelines in the primary case the driver used 0.49 and 0.17 CPU respectively. A prior five-pair run on an earlier build included a primary pair below 2× under CPU contention. The target is not a guarantee for individual runs, latency, other hardware, misses or arbitrary Redis workloads.

* [Volatile trials](../bench/results/volatile.jsonl) used 16,384 distinct 12-byte keys, uniformly sampled within each client's partition, and changing 64-byte binary values. Persistence was off for both servers. Redis snapshots were disabled and it used one I/O thread. Each primary timed section issued 3,276,800 commands after preloading and warmup.
* [Durable trials](../bench/results/durable.jsonl) used the same mix with 327,680 timed commands per server per pair. Both used the same ext4 scratch filesystem. ratdis issued one fdatasync for each nonempty mutation group. Redis used AOF with `appendfsync always` and automatic rewrite disabled. Group sizes, record formats and storage latency can differ. The disk and underlying device caches were outside the experiment's control.
* The driver alternated which server ran first and regenerated the trace per pair. It used loopback TCP and checked every timed reply, then verified PING alignment on each connection. See the [driver, exact commands and test design](../bench/README.md).

## Stock Redis client cross-check

The [Redis 8.12.2 benchmark client](https://github.com/redis/redis/blob/8.12.2/src/redis-benchmark.c) gave the following medians over [five pairs](../bench/results/stock.jsonl). It used 16 clients, depth 128, 64-byte values, 16,384 preloaded keys and 3,276,800 operations per command type.

| Command | ratdis ops/s | Redis ops/s | Ratio |
| --- | ---: | ---: | ---: |
| GET | 5,048,998 | 1,882,137 | 2.68× |
| SET | 3,685,939 | 1,508,656 | 2.44× |

This independent cross-check uses the stock client's randomized 16-byte keys and payloads. It checks key presence and value lengths after each run. The stock client cannot fetch CONFIG from ratdis, which only implements the documented command subset. The paired Python tests above supply the stricter reply oracle.

## Two-owner scaling

A [separate six-trial experiment](https://github.com/mikolalysenko/ratdis/actions/runs/50407618363) used the same checked executable on a GitHub-hosted AMD EPYC 7763 machine. The runner exposed four logical CPUs on two cores. The servers used CPUs 0 and 2, with clients on sibling threads 1 and 3. The kernel was 7.0.0-1020-azure and Python was 3.12.3. Compare placements **within** this experiment. Its hardware differs from the Redis trials.

| Placement | Median ops/s |
| --- | ---: |
| Standalone owner | 4,296,055 |
| Two owners sharing one CPU | 4,292,009 |
| Two owners on separate cores | 7,432,790 |

Moving the same two owners onto separate cores gave **1.73×** the colocated rate. Each [trial](../bench/results/scale.jsonl) checked the same 3,276,800 requests across placements. Each client process drove eight connections and half the keys, with one tag per half. The order rotated. This measures balanced traffic on one host. A single hot tag, extra network hops, replicated writes or more owners could give different results.

A [repeat on aee4c24](https://github.com/mikolalysenko/ratdis/actions/runs/50428816354) used AMD EPYC 9V74 on the same CPU layout and kernel. The [six trials](../bench/results/scale-batch.jsonl) gave medians of 5,546,278 on one owner, 5,756,492 on two sharing a CPU and 10,360,891 on separate cores. Spreading the pair gave 1.80× the colocated rate and 1.87× the single-owner rate.

The [clean source-built run at a60d261](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714) repeated the same placement experiment on a Xeon Platinum 8573C with two physical cores and SMT. Across [six rotated trials](../bench/results/scale-a60d261.jsonl), the median rates were 5,458,806 commands/s for one Ratdis owner, 5,898,973 for two sharing a core and 11,773,816 for two on separate cores. The separate-core result was **1.996×** the colocated rate. The two clients shared the server cores' SMT siblings. This measures a balanced two-shard workload on one host with pre-routed requests. It provides no estimate for a hot shard or a network round trip to storage voters.

## Redis comparison environment

* [Server source](https://github.com/mikolalysenko/ratdis/tree/e221e9d1b4d382cf323534ee2289d342e478be9f), [public proof build](https://github.com/mikolalysenko/ratdis/actions/runs/50407347757), [benchmark driver](https://github.com/mikolalysenko/ratdis/blob/fa288973233259fefaa39a4b95ceee3aad391437/bench/compare.py). The Rattle build used the upstream Bazel rules with O3 and whole-program optimization. Binary SHA-256 was `d2c5ffb28d64a17121dbf6c794d1c4508db315fbe94310edf9761205bfe4f04a`.
* [Redis 8.12.2](https://github.com/redis/redis/releases/tag/8.12.2) built from the pinned source archive with jemalloc 5.3.0 and the release defaults. Binary SHA-256 was `2eb5f64d200b0e27148d8abb1533827e82f2231f2ec4d76e55a0e26e92c77db1`.
* Intel Core i5-12600H, x86-64 Linux 7.0.14-8-pve, Python 3.13.5. One server at a time on logical CPU 13 and client on 14, on separate cores. The processes ran at the same reduced scheduling priority in a private network namespace on a shared host. CPU affinity fixes placement but does not reserve the machine. Rates include network and client costs.
