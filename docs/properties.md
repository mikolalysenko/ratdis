# Proof and test obligations

A property is a goal until it has evidence. A successful Rattle build checks precisely its contracts under the [preview's assumptions](https://github.com/anthropics/rattle/blob/main/rattle/docs/THREAT_MODEL.md). A test can falsify a claim but cannot prove it. A throughput measurement is specific to its workload and machine.

| ID | Statement to establish | Planned evidence |
| --- | --- | --- |
| P1 | A successful parse consumes one whole frame. Incomplete or rejected frames produce no mutation. Fragmentation does not change the ordered command stream. | Bounded parser arithmetic, all split points, random partitions, malformed lengths and truncated frames |
| P2 | Each live key appears at most once. A successful SET affects only its key, a failed SET preserves all live bindings, and a GET cannot return a colliding key's data. | Exact lookup and replacement contracts, collision saturation tests and a reference map |
| P3 | Equality with the deadline means expired. A replacement without TTL persists. Bad units, zero and overflowing TTLs cannot create live entries. DEL returns the prior liveness bit. | Total Rattle functions for expiry, update and delete decisions, plus boundary tests |
| P4 | A probe examines at most 16 candidates even under arbitrary collisions. Its returned position is inside the bucket or an explicit failure. | Loop invariant and decreasing measure, or a fixed bounded traversal, plus adversarial collision tests |
| P5 | No command amplifies buffering without a finite bound. The scheduler yields between bounded batches, including for pipelined readers. | Derive byte budgets from the implementation and exercise slow readers, short writes and concurrent clients |
| P6 | A flushed journal prefix includes all mutations behind released success replies. Replay equals the fold of complete records. Incomplete suffixes cannot partially apply. | Commit rule and recovery model, kill/restart tests, every cut in a small journal, corrupt bytes and I/O failures |
| P7 | Every supported slot has exactly one configured owner. Nonowners never mutate. Loss of one owner leaves all other ranges routable. | Range arithmetic, independent CRC vectors, exhaustive slot checks and multi-process fault tests |
| P8 | The deployed code passes the Rattle theorem and verdict steps with no project axioms or foreign code. | Rebuild the optimized executable from checked MIR. Introduce deliberate faults and confirm rejection. |

## Cost model

For a complete request of F bytes with key length K, value length V and W = 16 candidate positions, count inspected bytes, compared candidates, copied payload and journal bytes. The target is O(F + W·K + V) work, O(1) extra space at the fixed caps and no table-wide scans. Include the cost of re-reading bounded headers when fragmented. A slot-map reply takes O(number of owners). Replay should be linear in journal bytes with fixed working memory in addition to the cache. Keep track of what is actually machine checked.

There is no finite wall-clock bound for a stalled disk, an unscheduled thread or a peer that stops reading. The [benchmark plan](log.md) measures the in-memory target separately from synchronous persistence and routes each request to one owner.

## Milestones

1. Freeze the [interface, limits and failure assumptions](design.md).
2. Bring up the compiler and Redis reference. Exercise RESP2, exact-key lookup, expiry and saturation on one volatile process.
3. Add the journal, exclusive recovery, corruption checks and acknowledgement barrier.
4. Partition slots, redirect misrouted commands and exercise independent shard failure.
5. Close Rattle goals, challenge the claims with negative tests, then measure the same optimized executable. Publish failures and remaining gaps alongside results.
