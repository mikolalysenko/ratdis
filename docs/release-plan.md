# Ratdis release plan

The [first prototype](https://github.com/mikolalysenko/ratdis/tree/50f455f) established a baseline. Its durable mode stops at 1 GiB and its cluster has one copy per slot. The following are release criteria. Each needs evidence before it can become a guarantee.

## Compatibility boundary

Keep one database of byte strings (plus volatile-only Hash, List, Set, integer-scored ZSet, and keyspace commands; **92 commands** in `COMMAND`). Support string/TTL commands, bounded single-slot multi-key commands (`MGET`, `MSET`, `MSETNX`, `DEL`, `UNLINK`, `EXISTS`, `TOUCH`, `SUNION`, `SINTER`, `SDIFF`, `RENAME`, `RENAMENX`), ordered pipelines, `DBSIZE`/`TIME`/`ROLE`/`RESET`/`INFO` stats, and static `CLUSTER SLOTS` / `MYID` / `NODES` / `SHARDS` / `MOVED` routing. Exercise ordinary client connection handshakes. Preserve the published limits and explicit capacity errors (volatile mode supports SipHash-2-4, opt-in `--evict`, and table-level plaintext RAM scrubbing). Client connections support optional `--requirepass-file` (`default` user, constant-time BLAKE2s-256 digest verification) and default to loopback; voter RPCs support optional `--auth-file` BLAKE2s-256 authentication. TLS, multi-user ACLs, Streams, Pub/Sub, Lua, transactions, live resharding, and durable/replicated collections remain out of scope for v1.

<!-- REVIEW(claude): Status at 9153360. Items 1, 3 and 4 under "Work and evidence" have evidence (source
rebuild matching the compiler digest, client matrix and fault histories in CI, the proof ledger and
negative controls). My objection is to what the plan leaves out: for a cache the missing pieces are
eviction, a memory budget, a keyed hash and a configurable table, and none is on this plan. The
three-voter profile was first committed on 2026-12-18. Release it as experimental.
docs/review-claude.md, "Getting to production". -->

## Operating profiles

| Profile | What successful mutation replies require | Failure budget |
| --- | --- | --- |
| Volatile | In-memory application | Cold start after process loss |
| Durable | Append and data sync on one private volume | Process restart with the same intact volume |
| Replicated | Two durable acknowledgements from three distinct configured voters per shard | One voter unavailable, while a majority and a serving owner can communicate |

Use stable slot ranges and an explicit endpoint per owner to place owners on different hosts. Independent shards compose only for single-key commands. Reconfiguration is offline. A shared host, volume or tunnel can remove several members at once.

### Choosing a new owner

Treat loss of connectivity and slow messages as ambiguous. A process that has lost its majority must stop publishing replies, even reads. Safety must hold through delays, duplicate elections, lost replies and restart with intact durable state. Progress needs a sufficiently long period of connectivity to two voters, healthy storage, a working route to the active owner and clocks suitable for expiration. No finite latency or failover time follows from these assumptions.

1. Each voter is provisioned with a stable group, membership position and shard identity. It retains its highest promised term and accepted state across restarts. It refuses mismatched membership. No voter may be reset under its old identity while the group is live.
2. Obtain strictly increasing, persistent promises from two different voters. A promise fences lower terms. Reject two grants for the same term at the same voter, including after a crash. Intersecting majorities give at most one successful candidate per term.
3. Read the most recent accepted state in the promised quorum, ordered by term, snapshot generation and complete journal offset. If the newest state cannot be recovered, the attempt must fail. Never substitute a shorter or older copy.
4. Install that state in the new term on a majority before serving. The owner runs one ordered group at a time. Appends name the predecessor offset and generation. Block all replies until a majority has persisted the mutations, or confirmed the current term and position for a read-only group. A lost response can leave a successful mutation behind.
5. Transfer validated snapshots to repair a lagging voter. A new snapshot generation may replace an old one only with equivalent live state. A voter must never acknowledge a torn replacement. Use an atomic file switch and directory sync before granting any operation in the new state.

A timeout can trigger a takeover attempt. It never authorizes a read or write. Keep quorum traffic inside a trusted, authenticated network. The protocol assumes crash faults, correctly identified voters, honest clients of the internal protocol and storage that honors sync, atomic replacement and durable append prefixes. Byzantine faults, loss of two volumes and clock rollback require separate controls or recovery from an authoritative source.

## Work and evidence

1. **Build chain.** [Rebuild the compiler](../.github/workflows/bootstrap.yml) from pinned source using AnTT. Compare the final two bootstrap stages and the development compiler digest. Check the standard library, program theorem and executable verdict. Publish a versioned archive with build metadata, notices, checksum and provenance.
2. **Single owner.** Add exclusive lifecycle locks, private storage checks, bounded automatic compaction, failure diagnostics, signal handling, idle reclamation and health counters. Reopen old journals. Test interrupted writes, sync and replacement, cold start, sustained churn and full capacity.
3. **Routing and failure.** Test every slot, remote endpoint announcements, minority refusal, returns from isolation, simultaneous failures, recovery of a stopped owner and follower catch-up. Include application-visible results during faults.
4. **Proofs.** State the model, initial conditions, transitions, claimed conclusions and missing refinements for every theorem. Check the parser, successful command effects, quota preservation, encoding and replay, snapshot equivalence, partitioning, quorum intersection, fencing and preservation of acknowledged history. Include negative controls targeting the intended conclusions. Distinguish checked source contracts, abstract results, bounded exploration and tests.
5. **Performance.** Retain the [preregistered comparison](log.md#before-measuring) with Redis, including unpipelined, read-only, write-only and durable controls. Require the original 2× throughput target on the primary workload. Publish regressions, timeouts, saturation, scaling, recovery and tail latency. A wall-clock comparison must name the hardware, offered load, durability policy and clients. Bounds on work do not imply a speedup on arbitrary hardware.
6. **Operations.** Ship an installation path, service supervision, monitoring, explicit initialization, capacity planning, fencing, backup, upgrade, rollback and incident drills. Test the exact packaged executable. A release candidate stays a candidate while critical guarantees are missing.
