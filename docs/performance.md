# ratdis performance, 18 December 2026

The [target fixed before implementation](https://github.com/mikolalysenko/ratdis/blob/6f4c571a88bd5d8fc27cfc5318cb3453384c1efb/docs/log.md#before-measuring) was 2× Redis throughput on a pipelined, in-memory cache workload. The checked executable achieved **5,178,332 vs 1,833,597 operations/s**, or **2.824×**, on that workload. This is a measurement on one system. [Algorithmic work bounds](properties.md#deriving-a-command-bound) answer a different question.

## Paired measurements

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

## Redis comparison environment

* [Server source](https://github.com/mikolalysenko/ratdis/tree/e221e9d1b4d382cf323534ee2289d342e478be9f), [public proof build](https://github.com/mikolalysenko/ratdis/actions/runs/50407347757), [benchmark driver](https://github.com/mikolalysenko/ratdis/blob/fa288973233259fefaa39a4b95ceee3aad391437/bench/compare.py). The Rattle build used the upstream Bazel rules with O3 and whole-program optimization. Binary SHA-256 was `d2c5ffb28d64a17121dbf6c794d1c4508db315fbe94310edf9761205bfe4f04a`.
* [Redis 8.12.2](https://github.com/redis/redis/releases/tag/8.12.2) built from the pinned source archive with jemalloc 5.3.0 and the release defaults. Binary SHA-256 was `2eb5f64d200b0e27148d8abb1533827e82f2231f2ec4d76e55a0e26e92c77db1`.
* Intel Core i5-12600H, x86-64 Linux 7.0.14-8-pve, Python 3.13.5. One server at a time on logical CPU 13 and client on 14, on separate cores. The processes ran at the same reduced scheduling priority in a private network namespace on a shared host. CPU affinity fixes placement but does not reserve the machine. Rates include network and client costs.
