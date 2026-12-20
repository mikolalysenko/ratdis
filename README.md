![ratdis — we have redis at home](docs/logo.jpg)

# ratdis

A minimal Redis-compatible data store in [Rattle](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle). Each owner serves a bounded 4,096 × 16 table (65,536 cells) over binary RESP2 or negotiated RESP3 with **92 commands** in `COMMAND`. Use a single process or divide the 16,384 Redis hash slots among up to 16,384 owners. Each owner can run in memory (with per-process SipHash-2-4 hashing, opt-in `--evict` per-bucket clock eviction, plaintext RAM scrubbing, and volatile Hash/List/Set/ZSet/keyspace commands), journal to one local volume, or require a durable majority of three voters (with optional `--auth-file` BLAKE2s-256 RPC authentication).

**Release work in progress.** Linux x86-64-v3 only. Client-facing connections support optional `--requirepass-file` (`AUTH` / `HELLO ... AUTH`, single `default` user, constant-time BLAKE2s-256 digest comparison), but have no built-in TLS or multi-user ACLs and default to loopback; keep Ratdis behind an authenticated/encrypted network boundary. Durable storage is plaintext. Streams, Pub/Sub, Lua scripting, transactions, live resharding, and durable/replicated collections are not implemented. See the [release criteria](docs/release-plan.md) and [proof ledger](docs/properties.md).

## Measured throughput

The [checked v3 build at `bce6f33`](https://github.com/mikolalysenko/ratdis/actions/runs/50655022321) (92 commands, `--requirepass-file`, RAM scrub `#13`, volatile SipHash-2-4, `AMD EPYC 7763`, `7.0.0-1020-azure`) won **60/60 paired trials** against Redis 8.12.2: **6.67M commands/s** on the in-memory mix (**3.53× Redis**, `1.24×` vs `5c3a836`), **2.68M/s** durable (`2.22×` vs Redis `appendfsync always`), **9.85M/s** misses (`4.31×`), and **145k/s** depth-1 (`1.16×`, p99 `161.1` vs `197.7 µs`). Replicated three-voter elections (16 MiB) completed in `0.126 s` (`4.90×` faster than `5c3a836`, 5/5 wins). Full CI (incl. 4 parallel `challenge` shards) passed in ~70 minutes.

Earlier on an Intel Xeon 6975P-C (FNV-1a volatile mode, 21 commands), the [checked build at `de72d7d`](https://github.com/mikolalysenko/ratdis/actions/runs/50514503551) served **10.64 million commands/s** on the in-memory mix, **4.14× Redis 8.12.2**. Six alternating loopback pairs used one server core and one driver core, 16 clients, 16,384 keys and 64-byte values. Clients issued 90% GET hits and 10% SET overwrites. The driver checked every reply.

| Mode | Commands per pipeline | Ratdis ops/s | Redis ops/s | Speedup vs Redis | Speedup vs Ratdis `5c3a836` |
| --- | ---: | ---: | ---: | ---: | ---: |
| In memory | 128 | 10,644,855 | 2,572,164 | 4.14× | 1.43× |
| Durable local journal | 128 | 4,656,241 | 1,776,162 | 2.66× | 1.64× |
| In memory | 1 | 267,019 | 256,422 | 1.04× | 0.98× |

Throughput is the median in the Redis comparison, rounded to whole commands/s. Speedups are medians of six [paired ratios](docs/performance.md#inline-keys), measured separately against each reference. The durable comparison used two barriers per modified group and Redis AOF with `appendfsync always`. Storage latency varies. At depth one the new build was about 2% slower than the earlier Ratdis in paired throughput and its median p99 latency was 106 µs against Redis’s 100 µs. The pipelined results depend on batching.

Two balanced owners served 11.77M commands/s on separate cores and 5.90M when sharing a core in the [source-build rehearsal](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714). The [load model](docs/scaling.md) shows how a hot key limits the benefit of sharding. [All results, trial data and limitations](docs/performance.md) are public.

## Try it

Use a disposable Linux environment. The [source bootstrap](https://github.com/mikolalysenko/ratdis/actions/runs/50413072999) produced identical stage 4 and 5 compilers and matched the pinned development digest. The [release build](docs/build.md) uses the compiler from that workflow and compares two independent builds of the full package. The ordinary [manual check](.github/workflows/check.yml) uses Bazelisk with the pinned Bazel version, a pinned Rattle source tree and an [unofficial bootstrap compiler](https://github.com/aarondcarr/rattle-automata/releases/tag/build-3237c1496). To build the compiler yourself, follow [upstream's source bootstrap](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle#building-from-source) in the sibling checkout and skip the download script. After a source bootstrap run `tools/signal-effects.sh ../rattle` before `make check`. This adds [six effect limits](tools/signal-effects.sh) to the library specification for Rattle to prove. It changes no implementation or compiler. The download script includes this step and checks hashes. You still have to trust the builder. See [Rattle's threat model](https://github.com/anthropics/rattle/blob/main/rattle/docs/THREAT_MODEL.md) and the [build log](docs/log.md).

```sh
# From the ratdis checkout, with a free sibling path ../rattle
tools/preview-toolchain.sh ../rattle
make check
bazel-bin/ratdis --port 6380
```

In another terminal use a Redis client.

```sh
redis-cli -2 -p 6380 SET greeting hello EX 60
redis-cli -2 -p 6380 GET greeting
redis-cli -2 -p 6380 DEL greeting
```

Connections start in RESP2. Use `HELLO 3` or `redis-cli -3` to negotiate RESP3. Nontransactional pipelines are supported. A rejected `MULTI` or `WATCH` closes the connection before any queued writes can run.

Use `PING [message]` for readiness. Server/cluster inspection covers `COMMAND`, `INFO` (live connected clients, commands processed, hits, misses, and `-OOM` rejected writes), `DBSIZE`, `TIME`, `ROLE`, `RESET`, `CLIENT`, `HELLO`, `CLUSTER SLOTS`, `CLUSTER MYID`, `CLUSTER NODES`, `CLUSTER SHARDS`, and `CLUSTER KEYSLOT`.

* **Strings & TTL (volatile, durable, replicated):** `GET`, `SET` (`NX | XX | GET | EX | PX | EXAT | PXAT | KEEPTTL`), `SETEX`, `PSETEX`, `SETNX`, `GETSET`, `GETDEL`, `GETEX`, `GETRANGE`, `SUBSTR`, `SETRANGE`, `APPEND`, `STRLEN`, `INCR`, `DECR`, `INCRBY`, `DECRBY`, `DEL`, `UNLINK`, `EXISTS`, `TOUCH`, `TYPE`, `TTL`, `PTTL`, `EXPIRE`, `PEXPIRE`, `EXPIREAT`, `PEXPIREAT`, `EXPIRETIME`, `PEXPIRETIME`, `PERSIST`, plus slot-checked multi-key `MGET`, `DEL`, `UNLINK`, `EXISTS`, `TOUCH` (1–6 keys) and `MSET`/`MSETNX` (1–3 pairs; cross-slot requests return `-CROSSSLOT`).
* **Collections & keyspace (volatile mode only):** `HSET`, `HSETNX`, `HGET`, `HDEL`, `HEXISTS`, `HLEN`, `HSTRLEN`, `HKEYS`, `HVALS`, `HGETALL`, `HMGET`, `HINCRBY`, `LPUSH`, `RPUSH`, `LPOP`, `RPOP`, `LLEN`, `LRANGE`, `LINDEX`, `LSET`, `LTRIM`, `LREM`, `SADD`, `SREM`, `SISMEMBER`, `SMISMEMBER`, `SMEMBERS`, `SCARD`, `SUNION`, `SINTER`, `SDIFF`, `ZADD`, `ZREM`, `ZINCRBY`, `ZSCORE`, `ZRANK`, `ZREVRANK`, `ZRANGE`, `ZREVRANGE`, `ZCOUNT`, `ZCARD`, `RENAME`, `RENAMENX`, `FLUSHDB`, `FLUSHALL` (separate `KeyedBucket::kinds` side-table, exact signed `i64` sorted-set scores, `-CROSSSLOT` slot checks, `TYPE` and `-WRONGTYPE` isolation, 4,096-byte encoded value cap). Durable standalone and three-voter modes refuse collection and keyspace commands explicitly to preserve the v1 WAL format unchanged.
* **Client authentication:** Pass `--requirepass-file PATH` (mode `0700`/`0600`/`0400`, single-link regular file owned by `geteuid()`, `O_NOFOLLOW | O_NONBLOCK`, 16–512 printable ASCII bytes after optional single LF/CRLF). Ratdis stores only the BLAKE2s-256 digest in memory, gates all commands except `AUTH`, `HELLO`, and `QUIT` behind `-NOAUTH Authentication required.`, compares `AUTH password` / `AUTH default password` / `HELLO ... AUTH default password` in constant time, and re-locks sessions on `RESET`.

Keys can be empty or binary. Deleted/overwritten/evicted keys and values are scrubbed to zero in table memory and empty/oversized `Vec` buffers are released (standard OS/allocator/WAL caveats apply; see `#13`). The limits are 512 bytes per key, 4,096 per value, 8,192 per frame, 7 arguments per command, and 128 clients per owner by default. Set `--max-clients` from 1 to 16,384 within the [file and memory budget](docs/operations.md#connection-capacity). Volatile mode seeds SipHash-2-4 from `getrandom(16)` (failing closed if fewer than 16 bytes are returned) and supports opt-in `--evict` per-bucket clock eviction; without `--evict` (and in durable/replicated modes, which keep FNV-1a for v1 WAL compatibility), a full 16-way bucket returns `-OOM` without evicting any live key. Self-check flags `--hash-check` and `--collections-check` validate SipHash-2-4 and collection codecs. See the [protocol and error contract](docs/design.md).

## Durability and scale

By default a restart starts cold. Use a private directory per durable owner. Initialize it **once**, then restart without `--init`.

```sh
mkdir -m 700 state
bazel-bin/ratdis --dir state --init
# After stopping the process
bazel-bin/ratdis --dir state
```

The owner persists the pending records and then the committed length before releasing dependent replies. Use a local filesystem that supports user extended attributes and durable syncs. Missing or corrupt committed data stops recovery. A crash can preserve changes whose replies never arrived. The 1 GiB log compacts at 512 MiB by default. Budget for an extra copy on restart and during compaction. Read the [storage and recovery instructions](docs/storage.md) before enabling this mode.

For two volatile owners run one command per terminal, then use a cluster-aware client.

```sh
bazel-bin/ratdis --port 7000 --cluster 7000 2
bazel-bin/ratdis --port 7001 --cluster 7000 2
redis-cli -2 -c -p 7000 SET foo bar
redis-cli -2 -c -p 7000 GET foo
```

[Client checks](tests/clients/) cover redis-py, node-redis, ioredis and go-redis. Clients use `CLUSTER SLOTS` and `MOVED`. Use any count from 2 through 16,384 on consecutive ports. The limit gives one owner per Redis slot. [Choose a size](docs/operations.md#choosing-a-map) with client connection and discovery costs in mind. Ranges differ by at most one slot. A failed shard leaves its own slots unavailable. Use `--bind` and the same ordered `--advertise` list on each owner for multiple hosts. To expand a stopped deployment with local journals, use the [offline split procedure](docs/operations.md#splitting-a-durable-owner).

The [user service guide](deploy/README.md) covers a durable loopback owner, readiness, monitoring and a reversible upgrade. The release archive includes the unit and a standard-library Python probe.

For failover, follow [three-voter setup](docs/replication.md#starting-a-three-voter-shard). Every group of requests, including reads, needs a majority. Pass `--auth-file PATH` (mode `0700`/`0600`/`0400`, exact 32-byte key, `O_NOFOLLOW | O_NONBLOCK`) to authenticate voter RPCs with mutual nonce handshakes, directional non-wrapping sequence counters, and RFC 7693 BLAKE2s-256 MAC tags. Voters drop unhandshaked connections after 2 s and evict idle connections after 5 s when all 16 voter slots are occupied. A standby can campaign after loss of the active owner. Provide a stable client endpoint or reroute clients to the winner. Keep voter storage independent and preserve identities. The [runbook](docs/operations.md) covers durable clusters, partition behavior, media loss, retries and offline changes to membership (`--reshape` supports arbitrary offline `N -> M` resharding).

<!-- REVIEW(claude): An independent review is in docs/review-claude.md, with its status at 9153360.
Read the Evidence list below with one fact in mind. The theorem about the whole executable is memory
safety plus a system-call allow-list. Service behaviour is proved function by function, and the
negative controls in tests/challenge.py show which wrong orders and wrong descriptors are rejected. -->

## Evidence

* The executable contract covers memory safety and [permitted system calls](specs/Allows.antt) under Rattle's threat model. A [separate witness](proofs/Guarantee.antt) checks the entry-point guarantee. The contract still allows panics, blocking and allocation failure.
* [Checked functions and theorems](docs/properties.md) cover request completeness, bounded lookup, single-key operations, expiry, exact journal staging, replay from positional reads, publication barriers and routing. The quorum theorem assumes legal voter transitions and state-preserving transfers. End-to-end service correctness is still open.
* [4,096 fault rounds](https://github.com/mikolalysenko/ratdis/actions/runs/50419600124) at `21d385f` checked 12,288 register histories with process loss, delayed votes, partitions and uncertain writes.
* The [build diary](docs/log.md) records the design, benchmark target set before implementation, failures and fixes.
* [CPU paths and proofs](docs/fast-paths.md) explain vector search, bucket filters, checksum slicing and common RESP frames.
* [Benchmark instructions](bench/README.md) describe the one-core Redis comparison and its controls.

Run the integration tests with Python 3.11 or newer. The Redis CLI and reference tests skip if the executables are missing. The injected sync error test uses libseccomp.so.2 and skips if the library is missing. To run them all, use the pinned reference.

```sh
tools/redis-reference.sh ../redis-8.12.2
make test REDIS_SERVER="$PWD/../redis-8.12.2/src/redis-server" REDIS_CLI="$PWD/../redis-8.12.2/src/redis-cli"
make challenge
```

For an optional full-capacity recovery test, run `python3 tests/full_journal.py /path/to/scratch` with at least 2 GiB free plus filesystem overhead on the scratch volume. It creates a temporary journal, fills it using the client protocol, checks refusal at capacity, restarts and tests a file one byte over the limit. The temporary directory is removed on completion.

Run `python3 -B tests/full_table.py /path/to/scratch` with 1 GiB free and 1 GiB RAM to fill all 65,536 cells with maximum-size keys and values. It checks the exact snapshot ceiling, deadline preservation and every value after compaction and another restart. `python3 -B tests/full_group.py /path/to/scratch` installs the same table on two voters, elects an owner that also fills an empty third, then elects again after a write that only one of the two remaining voters holds. Allow 3 GiB of scratch space and 2 GiB of RAM. These capacity tests run on the checked executable when the extended CI checks are selected.

`make challenge` checks that deliberately broken implementations fail the intended proofs. `make dev` and `make fast` skip proof checking for local iteration. Only use `make check` for proof evidence.
