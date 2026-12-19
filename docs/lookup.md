# Lookup under a fixed journal address

The table has 4,096 buckets of at most 16 entries. Each bucket now carries a 16-byte array of controls. The total control storage is 64 KiB, regardless of occupancy. A query hashes its entire binary key once. It keeps the existing bucket number and takes bits 16 through 23 of that same FNV result for the control byte.

## Skipping unrelated entries

[Swiss tables](https://abseil.io/about/design/swisstables) use a group of packed fingerprints to avoid loading most keys. Ratdis uses the same comparison technique within a single journal bucket. Each allocated lane holds its key's fingerprint if its deadline equals the persistent sentinel. All other allocated lanes hold zero.

* A vector comparison accepts the requested fingerprint and zero. Zero also occurs as an ordinary fingerprint. No special value is forbidden in the key.
* Finite deadlines and cleared positions always reach the scalar checks. An expired copy of the requested key takes precedence over an unrelated vacant position. Skipping it could leave two copies of a key on replay.
* A hit needs full byte equality and a live deadline. If all 16 lanes collide, the normal bounded search still decides the result. At the maximum representable clock, even the persistent sentinel has expired and every lane is eligible.
* A SET that hits leaves the key bytes in place. Same-size values can be copied directly. Mismatched lengths still replace the entire value.

The [bitmask proof](../specs/Mask.antt) covers both a zero mask and a first set bit outside the allocated row. Counting trailing zeros and clamping to the row length yields the next position. Clearing the least significant set bit with `bits & (bits - 1)` preserves every higher bit. The loop proves the index strictly increases on each iteration.

The [bucket model](../src/filter.rt) exposes the old ordered list of entries to the rest of the proof. Its ghost invariant [relates each allocated lane](../specs/Filter.antt) to the corresponding key and deadline. A lane excluded from the scan must be live and must have a different key. No assumption about the distribution or uniqueness of fingerprints is needed.

Install and erase update the control with the entry. Compaction moves the remaining controls in the same order as the entries. The unused tail has no semantic content. Recovery and replication derive controls from the actual decoded key and deadline. The WAL contains no new fields.

## Capacity

A colliding seventeenth live key still returns the bucket-full error. Occupancy limits may be reached well before 65,536 keys. The journal, owner check and table proof agree on exactly one home bucket per key. Changing that rule requires a migration and a new recovery proof. [Blocked cuckoo designs](https://doi.org/10.1145/3828523.3857012) can move a key to another bucket. [Static k-perfect hashing](https://doi.org/10.4230/LIPIcs.ESA.2026.20) assumes the key set is known at construction. Neither property applies to the current online WAL format.

The [open-addressing bounds without reordering](https://arxiv.org/abs/2501.02305) also rely on searching a sequence of possible locations. In Ratdis, an arbitrary second location could be rejected as corruption by a reader of the current log.

## Checking the implementation

The [collision tests](../tests/test_filter.py) put 16 different keys with the same home bucket and control into one row. They also test an occupied zero control, movement during compaction, repeated restart and randomized churn. The [negative controls](../tests/challenge.py) change the extracted bits, alter SIMD lane selection, drop control writes, skip the shift on removal and corrupt equal-length overwrites. These exercise the proof obligations independently of the workload distributions.
