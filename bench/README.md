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

`scale.py` needs four available logical CPUs. Use `--cpus SERVER0 SERVER1 CLIENT0 CLIENT1` to control placement or `--share` for a two-CPU smoke test. Two independent client processes each send a checked 90/10 trace to an 8,192-key bank. The tags `{b}` and `{a}` give slots 3300 and 15495. They divide traffic equally between the two owners. Both clients start after a common warmup barrier. Throughput counts both clients' commands over the interval from the first start to the last finish. The three cases rotate in order over trials. The optional `measure_shards` input in the manual GitHub build runs this same experiment.
