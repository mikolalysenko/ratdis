# Lookup under a fixed journal address

The table has 4,096 buckets of at most 16 entries. Each bucket carries 16 control bytes and one eight-byte deadline bound. Together these occupy 96 KiB across the table. A query hashes its entire binary key once. Both the bucket and the control byte use FNV-1a with the upper 32 bits folded into the lower half. The low 12 bits select the same home bucket as before. Bits 16 through 23 give the fingerprint, with zero mapped to one.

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
