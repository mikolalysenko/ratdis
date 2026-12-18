# ratdis

A minimal Redis-compatible cache in [Rattle](https://github.com/anthropics/rattle), for x86-64 Linux with AVX2. Research experiment for trusted local clients.

The server speaks binary RESP2 over loopback TCP. It handles pipelines, `GET`, `SET` with optional `EX` or `PX`, single-key `DEL` and `PING`. It rejects writes to a full bucket instead of evicting a live key.

Volatile by default. For a durable owner, create a private directory and use `--init` **once**. Restart without it. Creation fails if the journal exists, and recovery fails if it is missing.

```sh
mkdir -m 700 state
bazel-bin/ratdis --dir state --init    # first start
# after stopping the server
bazel-bin/ratdis --dir state           # every restart
```

Each process needs its own directory. The owner syncs the journal before replying. The log holds plaintext, has a 1 GiB cap and has no compaction. See the [restart contract](docs/design.md#restart-and-acknowledgement).

## Static shards

Start one process per port in the same range. For example, run these commands in separate terminals using a verified build.

```sh
bazel-bin/ratdis --port 7000 --cluster 7000 2
bazel-bin/ratdis --port 7001 --cluster 7000 2
redis-cli -c -p 7000 SET foo bar
redis-cli -c -p 7000 GET foo
```

Clients can read `CLUSTER SLOTS` or follow `MOVED`. The supported shard counts are 2, 4, 8 and 16. This is static partitioning on loopback. An unreachable owner makes its slots unavailable. There is no automatic failover. To recover each owner independently, give it its own `--dir`.

## Development

Put a [bootstrapped Rattle checkout](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle#building-from-source) at `../rattle` beside this repo. Its compiler should be `../rattle/rattle/build/rattle`. See the [build log](docs/log.md) for the third-party compiler used in isolated development.

```sh
make dev                          # unproved iteration build
build/ratdis-dev --port 6380
# in another terminal
redis-cli -p 6380 SET greeting hello EX 60
redis-cli -p 6380 GET greeting
```

`make fast` uses whole-program optimization and still skips proofs. `make check` uses the upstream Bazel rules to request a verified, optimized executable at `bazel-bin/ratdis`. Rattle is a research preview with [known limitations](https://github.com/anthropics/rattle/blob/main/rattle/docs/THREAT_MODEL.md). Use an isolated environment.

## Goals and progress

* [Interface and fault model](docs/design.md) defines the limits, journal design and sharding behavior.
* [Proof plan](docs/properties.md) separates properties to check in Rattle from experiments and measurements.
* [Build log](docs/log.md) records the work, including the 2× Redis throughput target chosen before tuning. No speed claim yet.

Run `make test RATDIS=build/ratdis-dev` with Python 3.11 or newer. The tests start and stop private loopback subprocesses. Set `REDIS_SERVER` and `REDIS_CLI` to executable paths if they are outside PATH. The reference and CLI tests skip when those tools are absent.
