# Lookup under a fixed journal address

The table has 4,096 buckets of at most 16 entries. Each bucket carries 16 control bytes and one eight-byte deadline bound. Together these occupy 96 KiB across the table. A query hashes its entire binary key once. Both the bucket and the control byte use FNV-1a with the upper 32 bits folded into the lower half. The low 12 bits select the same home bucket as before. Bits 16 through 23 give the fingerprint, with zero mapped to one.

## Reusing a common key prefix

[RFC 9923 §4](https://www.rfc-editor.org/rfc/rfc9923.html#section-4) describes how to continue an FNV hash from an intermediate state. At command execution, each table remembers eight prefix bytes and the 64-bit state reached after those bytes. A key at least eight bytes long can skip the first eight dependent multiplications when all eight bytes match. A miss computes and saves the state before hashing the suffix. Shorter keys use the original recurrence.

The [representation invariant](../src/prefix.rt) ties the stored state to the actual eight bytes at initialization and after every write. An [induction over the prefix](../specs/Hash.antt) proves that continuing from this state yields exactly the whole-key hash. The private 16 bytes have no logical table content. The command lookup contract preserves the whole table model, including row order. Replay and validation always hash from the initial basis. No prefix state is logged or required on restart.

The benefit depends on key order. A [paired benchmark](../bench/README.md#comparing-two-ratdis-builds) can compare one namespace per client against the same namespaces shuffled across connections. A pipeline of related keys gets more reuse than requests with independent random prefixes.

## Skipping unrelated entries

[Swiss tables](https://abseil.io/about/design/swisstables) use a group of packed fingerprints to avoid loading most keys. Ratdis uses the same comparison technique within a single journal bucket. A nonzero control stores the exact fingerprint of a key. Zero means that the scalar probe must inspect this position.

* The vector compares all 16 controls with the requested fingerprint and with zero. Every byte string remains a valid key, including an empty string.
* Cleared and expired positions always reach the scalar checks. An expired copy of the requested key takes precedence over an unrelated vacant position. Skipping it could leave two copies of a key on replay.
* A hit needs full byte equality and a live deadline. If all 16 lanes collide, the normal bounded search still decides the result. At the maximum representable clock, even the persistent sentinel has expired and every lane is eligible.
* A SET that hits leaves the key bytes in place. Same-size values can be copied directly. Mismatched lengths still replace the entire value.

### Keeping short keys in the entry

[Umbra](https://www.vldb.org/cidrdb/papers/2020/p29-neumann-cidr20.pdf#page=5) and [DuckDB](https://www.duckdb.org/2026/10/02/dimension-tables) put short strings directly in a fixed-size header. Ratdis uses the same idea for binary keys. A [key](../src/cache.rt) of at most 30 bytes lives beside the value vector and deadline. A candidate hit can check all those bytes without following a separate key pointer. Longer keys still use a vector, which can be reused when an expired position takes another long key.

On the current x86-64 target an entry occupies 64 bytes, up from 56. This costs eight extra bytes per allocated position, including unused vector capacity. It avoids a heap allocation for each nonempty short key. Actual memory use depends on key lengths, bucket occupancy and allocator rounding.

Both representations have the same [logical type](../specs/Key.antt). The inline model takes exactly the recorded prefix, so zero padding is invisible and trailing zero bytes within the prefix remain significant. Construction and replacement must produce the supplied byte list. Reading the key must return that full list. Bucket choice, comparisons, compaction and journal encoding all use those same bytes. The [boundary tests](../tests/test_filter.py) also exercise an expired position that changes from a long key to a short one and back before replay.

### Avoiding a scan of live leases

Redis's [field expiration design](https://redis.io/blog/hash-field-expiration-architecture-and-benchmarks/) collects expiration times into intervals. Ratdis has a different constraint. A journal position fixes the home bucket and its 16-entry limit. A single lower bound per bucket is enough to reject unexpired, unrelated keys during lookup.

Installing a key lowers the bound if necessary. A stale bound can trigger a scan too early. It cannot allow a probe to skip an expired key. When the sampled clock reaches the bound, [refresh](../src/filter.rt) checks at most 16 deadlines, marks expired lanes zero and computes the earliest remaining deadline. It changes no logical entry. A validator using the old index at or after the bound falls back to every lane. No timer, background thread or journal edit is required to maintain these hints.

The [bitmask proof](../specs/Mask.antt) covers both a zero mask and a first set bit outside the allocated row. Counting trailing zeros and clamping to the row length yields the next position. Clearing the least significant set bit with `bits & (bits - 1)` preserves every higher bit. The loop proves the index strictly increases on each iteration.

The [bucket model](../src/filter.rt) exposes the old ordered list of entries to the rest of the proof. Its ghost invariant [relates each allocated lane](../specs/Filter.antt) to the corresponding key and deadline. A lane excluded from the scan must be live and must have a different key. No assumption about the distribution or uniqueness of fingerprints is needed.

Install and erase update the control with the entry. Compaction moves the remaining controls in the same order as the entries. The unused tail has no semantic content. Recovery and replication derive controls from the actual decoded key and deadline. The WAL contains no new fields.

## Checking a replica update

Startup validates the complete reconstructed table. Each positive-deadline entry must have the right home bucket and a unique key, even if the deadline has passed. Checking a key against earlier positions in the same bucket is sufficient. Before the deadline bound, a nonzero control narrows the comparisons to matching or zero controls. A zero control requires checking the whole prefix.

Once the table is valid, a voter can validate an APPEND one record at a time. The [slot check](../src/journal.rt) verifies that a different key cannot overwrite a live key. Updating an occupied slot with the same key preserves uniqueness. Reusing a vacant or expired slot for a different key requires probing at time zero. This catches any other positive-deadline copy, including one that expired before the persisted clock. Cleared slots have empty key bytes, so an empty key must also pass this check.

Each accepted change preserves the table invariant. Conversely, the [replacement proof](../specs/Increment.antt) shows that an enabled write which protects the existing occupant and produces a valid table satisfies the local checks. A later DELETE cannot mask an invalid intermediate APPEND. A voter rejecting a batch discards its tentative changes by reloading the accepted prefix.

The [batch proof](../specs/Append.antt) starts with a sequence of legal mutations encoded independently of the reader. Given a valid owner and an in-range offset, the validator must accept the whole sequence if every record belongs to the shard, can be applied to its predecessor, protects live keys and leaves a valid table. The loop proves the next record can be decoded and the remainder still meets the same conditions. This covers empty batches too. The contract concerns validation in memory. A storage or network failure can still prevent acknowledgement.

## Capacity

A colliding seventeenth live key still returns the bucket-full error. Occupancy limits may be reached well before 65,536 keys. The journal, owner check and table proof agree on exactly one home bucket per key. Changing that rule requires a migration and a new recovery proof. [Blocked cuckoo designs](https://doi.org/10.1145/3828523.3857012) can move a key to another bucket. [Static k-perfect hashing](https://doi.org/10.4230/LIPIcs.ESA.2026.20) assumes the key set is known at construction. Neither property applies to the current online WAL format.

The [open-addressing bounds without reordering](https://arxiv.org/abs/2501.02305) also rely on searching a sequence of possible locations. In Ratdis, an arbitrary second location could be rejected as corruption by a reader of the current log.

## Checking the implementation

The [collision tests](../tests/test_filter.py) put 16 different keys with the same home bucket and control into one row. They also test raw zero normalization, expired identities amid several holes, minimum changes, movement during compaction, repeated restart and randomized churn. The [negative controls](../tests/challenge.py) change the extracted bits, alter SIMD lane selection, drop control writes, skip the shift on removal and corrupt equal-length overwrites. These exercise the proof obligations independently of the workload distributions.

For two builds using the same WAL format, run `python3 -B tests/upgrade.py CANDIDATE BASELINE` on Linux. The [upgrade test](../tests/upgrade.py) writes in both directions, kills each process after acknowledged replies and checks both builds against every resulting journal. It compares deterministic logs byte for byte, checks timed writes against their own persisted clocks and verifies long and expired leases after compaction. Use `--scratch DIR` to choose a parent for the two temporary data directories on a local filesystem supporting user extended attributes.

## Checked builds with inline keys

In the first series, the [de72d7d build](https://github.com/mikolalysenko/ratdis/actions/runs/50514503551) used less server CPU time than [7316459](https://github.com/mikolalysenko/ratdis/actions/runs/50513520718) in every GET hit, SET overwrite and mixed-traffic pair with 12-byte keys and 64-byte values. This includes the full table. At the storage boundary, all six pairs improved for 30-byte keys. For 31-byte and 512-byte keys, the median CPU ratios were within 1% of parity. This compares integrated binaries. The newer build also changed the initial reply buffer, space reservation for large replies and voter handling.

The middle columns show median main-thread CPU nanoseconds per command from Linux `schedstat`. The last two columns show medians and ranges of within-pair ratios. For both ratios, a number greater than 1 favors de72d7d. Each workload links to the complete raw trials with executable digests, CPU utilization and latency percentiles.

| Workload | Pairs | 7316459 ns | de72d7d ns | CPU time, old/new | Throughput, new/old |
| --- | ---: | ---: | ---: | ---: | ---: |
| [90/10](../bench/results/lookup-de72d7d/mixed.jsonl) | 8 | 155.2 | 141.3 | 1.106× (1.066–1.135) | 1.027× (0.917–1.163) |
| [GET hits](../bench/results/lookup-de72d7d/get.jsonl) | 8 | 154.5 | 139.8 | 1.114× (1.085–1.168) | 1.028× (0.916–1.202) |
| [GET misses](../bench/results/lookup-de72d7d/miss.jsonl) | 8 | 82.6 | 81.2 | 1.012× (0.959–1.085) | 1.036× (0.912–1.810) |
| [SET overwrites](../bench/results/lookup-de72d7d/set.jsonl) | 8 | 189.0 | 172.7 | 1.099× (1.075–1.184) | 1.047× (0.880–1.187) |
| [90/10, full table](../bench/results/lookup-de72d7d/full.jsonl) | 6 | 193.1 | 169.0 | 1.148× (1.028–1.256) | 0.958× (0.862–1.074) |
| [90/10, 30-byte keys](../bench/results/lookup-de72d7d/key30.jsonl) | 6 | 193.9 | 181.8 | 1.073× (1.040–1.125) | 1.009× (0.922–1.062) |
| [90/10, 31-byte keys](../bench/results/lookup-de72d7d/key31.jsonl) | 6 | 196.3 | 197.3 | 1.000× (0.974–1.013) | 0.967× (0.885–1.041) |
| [90/10, 512-byte keys](../bench/results/lookup-de72d7d/key512.jsonl) | 6 | 1499.8 | 1481.6 | 1.003× (0.993–1.020) | 1.025× (0.990–1.145) |
| [90/10, 4096-byte values](../bench/results/lookup-de72d7d/large.jsonl) | 6 | 1851.7 | 1839.5 | 1.011× (0.974–1.067) | 1.029× (0.667–1.877) |
| [90/10, 512-byte keys and 4096-byte values](../bench/results/lookup-de72d7d/max.jsonl) | 6 | 3042.5 | 3034.8 | 1.002× (0.979–1.038) | 0.998× (0.753–1.160) |

The Linux host was a shared Core i5-12600H. The server was pinned to logical CPU 13 and the client to 14, on different physical cores. The visible cgroup reported `cpu.max` as `max 100000`. Higher-level quotas and competing tasks may still limit CPU access. During the 12-byte mixed case the median server CPU fractions were 0.30 and 0.27. Across the 68 pairs above, de72d7d used less CPU in 58 and delivered higher throughput in 41.

We repeated two mixed workloads later, retaining all six pairs from each. The [16,384-key repeat](../bench/results/lookup-de72d7d/repeat-mixed.jsonl) gave a median paired CPU ratio of 1.112× and throughput of 1.038×. The [full-table repeat](../bench/results/lookup-de72d7d/repeat-full.jsonl) gave 1.130× and 1.108×. The full-table throughput comparison changed direction between runs. These measurements cannot predict the throughput of an exclusively allocated core.

The [driver](../bench/native.py) alternated process order, used 16 loopback connections with one 128-command pipeline pending per client, and verified every response. Persistence was off. Mixed traffic consisted of 90% GET hits and 10% SET overwrites. The default sample used 16,384 keys with 12-byte labels and 64-byte values. The full table used 65,536 such keys. Rows with other key lengths used binary keys generated by `--key-size`.

```sh
python3 bench/native.py /path/to/de72d7d /path/to/7316459 --baseline --commands 163840 --repeats 16 --trials 8
```

For the next three rows select `--workload get`, `--workload miss` or `--workload set`. Subsequent rows use six trials. The full table adds `--ways 16`. The boundary rows add `--key-size 30` or `--key-size 31`. Use `--key-size 512` for both maximum-length key runs. With 64-byte values, set `--commands 16384 --repeats 32`. Both 4096-byte value runs use `--size 4096 --commands 8192 --repeats 8`.

## Checked comparison

The [checked build at 7124c1c](https://github.com/mikolalysenko/ratdis/actions/runs/50499856018) used fewer server CPU nanoseconds per command than [a60d261](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714) in all 44 pairs. Wall-clock throughput improved in 32 of them. This compares two integrated builds. The newer build also includes routing and checksum changes. Both builds predate the folded fingerprint and per-bucket deadline bound.

Each row links to the raw observations with executable digests. The first two columns of numbers give median main-thread CPU nanoseconds per command from Linux schedstat. The last two give median paired ratios and the range of the individual ratios. A ratio above 1 favors the newer build.

| Workload | a60d261 ns | 7124c1c ns | CPU time, old/new | Throughput, new/old |
| --- | ---: | ---: | ---: | ---: |
| [90/10, natural](../bench/results/lookup-7124c1c/mixed.jsonl) | 189.4 | 167.5 | 1.12× (1.06–1.17) | 1.02× (0.98–1.05) |
| [GET hits, natural](../bench/results/lookup-7124c1c/get.jsonl) | 183.3 | 165.9 | 1.09× (1.05–1.17) | 1.02× (0.35–1.06) |
| [GET misses, natural](../bench/results/lookup-7124c1c/miss.jsonl) | 127.6 | 88.0 | 1.44× (1.41–1.60) | 1.44× (1.42–4.09) |
| [SET, natural](../bench/results/lookup-7124c1c/set.jsonl) | 248.1 | 199.4 | 1.22× (1.14–1.29) | 1.18× (0.78–1.40) |
| [90/10, four per bucket](../bench/results/lookup-7124c1c/four.jsonl) | 188.2 | 168.2 | 1.09× (1.03–1.21) | 1.14× (0.85–1.80) |
| [90/10, 16 per bucket](../bench/results/lookup-7124c1c/full.jsonl) | 268.7 | 213.4 | 1.28× (1.15–1.30) | 1.01× (0.97–1.52) |
| [GET misses, 16 per bucket](../bench/results/lookup-7124c1c/full-miss.jsonl) | 205.6 | 98.3 | 2.06× (1.97–2.18) | 2.00× (0.93–8.02) |

External load varied during the run on a shared Core i5-12600H. The server used a median of about 18% of a CPU in the first row for the newer build and about 100% in the third. Some pairs reversed the throughput ranking even when the server used less CPU per command. The data do not establish an isolated speedup for SIMD or a steady-state throughput target.

The [native driver](../bench/native.py) ran on logical CPU 14 and each server on CPU 13, on different physical cores. Sixteen connections each issued pipelines of 128 commands over loopback. Persistence was off. Each run checked 2,621,440 responses after warmup, with 12-byte keys and 64-byte values. Natural occupancy used 16,384 keys with ordinary hash distribution. For the other rows the driver filled every bucket to the stated occupancy. The 90/10 mix uses GET hits and SET overwrites. The server order alternated within each workload.

```sh
python3 bench/native.py /path/to/7124c1c /path/to/a60d261 --baseline --commands 163840 --repeats 16 --trials 8
```

For the other six rows use `--trials 6` and select the corresponding `--workload get`, `--workload miss`, `--workload set`, `--ways 4`, `--ways 16`, or `--ways 16 --workload miss`.
