# Building ratdis

## 2026-12-18 · Starting from an empty directory

[Anthropic's Rattle preview](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle) targets x86-64 Linux with AVX2. Its Rust dialect can call modules in the contract language. That lets us prove specific decisions in the running program while using familiar Rust syntax for network I/O. The preview is unaudited and its [threat model](https://github.com/anthropics/rattle/blob/main/rattle/docs/THREAT_MODEL.md) matters even when a proof succeeds.

The initial development machine is ARM macOS. Use an isolated x86-64 Linux workspace for compilation and measurement. The first compiler is an [unofficial bootstrap](https://github.com/aarondcarr/rattle-automata/releases/tag/build-3237c1496) for the above revision. Its binary SHA-256 is `f33002fbf311d44a0c1d4df229dbcbed5bdb06e401a992fb12f615fdc35747e0`. Checking this detects a damaged download. It leaves trust in the builder. Keep the compiler and the programs it builds inside a sandbox.

### Before measuring

Use [Redis 8.12.2](https://github.com/redis/redis/releases/tag/8.12.2) built from source with snapshots and AOF disabled. Run each server on the same CPU, serve the same RESP2 bytes on loopback, and check replies. Measure the median across at least five trials after warmup. Alternate server order. Include shallow pipelines to show what happens when round trips dominate.

The primary workload will be 90% GET hits and 10% SET overwrites, 16,384 preloaded keys, 64-byte values, 16 connections, depth 128. The target is at least twice Redis's operations per second on this workload. Also measure reads and writes separately. A pipelined throughput result says little about single-request latency.

### First design

Use Rattle's socket support, a single owner for the cache, and a bounded table with exact key comparison. Keep validation ahead of mutation. Relative TTLs should use elapsed time, so setting the system clock back cannot extend a lease. Record the proof boundary separately from differential and randomized tests.

## 2026-12-18 · Interface before server code

The scope now includes durability and scale-out. Keep the key commands unchanged. Put durability behind an explicit directory option and split the keyspace between static owners. This preserves the original volatile baseline. The [design](design.md) lists the failure assumptions, including when a shard must stop. The [proof plan](properties.md) gives each claim a name and a way to challenge it.

A sandboxed Rattle compiler built and ran the upstream hello program. The logic step checked the library of AnTT definitions. Neither result verifies a cache. Redis 8.12.2 built with jemalloc from its source release. Building all three tools in one `make -C src` invocation avoided racing dependency builds in separate top-level make targets.

## 2026-12-18 · Bootstrapping proof checks

The small x86 development environment stopped the first standard-library contracts job at its memory limit. Use a manually dispatched public Linux build for the full proof path. It uses the upstream Bazel rules, checksums the preview inputs and caches the library build. The first executable only exercises the strict deadline predicate. Keeping it tiny isolates toolchain errors from protocol errors.

## 2026-12-18 · First TCP round trip

The initial Rattle server now answers Redis 8.12.2's `redis-cli` on loopback. PING, SET, GET, DEL, a missing key, and a short PX expiry behaved as expected. The implementation uses level-triggered epoll, one clock sample per batch, byte-slice parsing, exact byte equality and a single owner for the bounded table. It has no foreign calls in the application.

The isolated development build used `make dev`, which explicitly skips proofs. Separately, the compiler's `theorem` step accepted the server against the library contracts, including the strict deadline predicate. A complete executable verdict still needs the library proofs. Persistence and sharding are still pending at this point.

## 2026-12-18 · Differential and pressure tests

Nine tests passed on the first volatile build. The reference test issued 10,000 deterministic mixed commands against ratdis and a clean Redis 8.12.2. Other tests covered byte splits, rejected TTLs, empty and binary strings, maximum payloads, 16 deliberate bucket collisions, and a client that pauses while receiving about 8 MiB of replies. A passing trace does not establish linearizability. The build still needs explicit contracts on lookup, mutation and bounds.

Running the compiler's library contracts a second time with a larger, capped memory allowance succeeded. The application theorem takes seconds against those contracts. The full library theorem still exceeds this small builder's budget.

## 2026-12-18 · Acknowledgement and crash recovery

Added the optional position-based journal. The owner queues mutations while working on a single input batch. It calls `write_all` and `sync_data` before writing any dependent replies or handling another peer. A sync failure propagates out of the event loop.

All 15 tests passed, including a process kill, downtime expiry, each cut of a final overwrite, a flipped bit at every byte offset of a short log, record reordering and exclusive locking. A 32-byte file-size limit forced a partial append. The first test found that printing the error to another limited file could abort the runtime. Diagnostics are now best-effort. The server exits with a failure code, sends no reply for the affected batch and repairs the prefix on reopen. These are process and filesystem tests. No device power-loss behavior was measured.

## 2026-12-18 · Static shard owners

Two servers exercised `MOVED` with Redis 8.12.2's cluster-aware CLI. The suite now checks all 16,384 slots for each supported shard count against Python's CRC16 implementation. It checks tag edge cases, wrong-owner reads and writes, journal identity and loss of a node. With the second node killed, the first still read its own keys and refused keys for the unavailable owner. Restarting the second owner recovered its value.

All 19 tests passed. The Rattle application theorem also checked the slot-to-owner arithmetic for each width. The CRC implementation, extraction of tags and delivery over TCP still rely on tests for their functional behavior.

## 2026-12-18 · Separating theorem checks from executable checks

The [initial public build](https://github.com/mikolalysenko/ratdis/actions/runs/50400653493) verified the tiny deadline scaffold and filled the standard-library cache. The manual check now also runs the integration suite against a pinned Redis source build and retains the optimized executable for one day for comparison on another Linux host. Its SHA-256 identifies which executable was measured.

## 2026-12-18 · First measurement harness

The benchmark driver precomputes a trace and its exact expected replies, including changing values. Clients update disjoint keys to avoid a nondeterministic oracle. The first one-pair smoke run on the unproved optimizer build measured 5.22M vs 1.65M ops/s on the primary mix. This is a development observation only. The comparison to publish is the repeated run on the checked executable, with the depth-1 controls alongside it.

## 2026-12-18 · Checked cache operations

The [first complete server verdict](https://github.com/mikolalysenko/ratdis/actions/runs/50402290155) passed all 19 integration tests. Its five paired primary trials measured 5,221,196 vs 1,835,752 operations/s (2.84×). Further proof changes will be measured again.

Moved probing, deadline conversion, replacement and deletion into total Rattle functions. The decreasing measure starts at 16 and drops once per unsuccessful comparison. The loop invariant remembers the absence of a matching live key before the cursor, and whether every earlier entry was live or a reusable position was found. It proves that a hit is exact and live, a miss cannot hide a match within the bucket, and the full sentinel entails 16 live positions. The update postconditions specify the new bytes, deadline, length and preservation of other positions.

The application theorem passed and seven deliberately broken versions were rejected at their intended goals. These include comparing only lengths, permitting a seventeenth probe, storing key bytes as the value, accepting equality at expiry and routing four shards like two. The controls use temporary copies. Run `make challenge` to reproduce them.

## 2026-12-18 · Proving the journal barrier

Replaced the high-level write and sync pair with one small function whose IO contract observes the Linux calls directly. A successful result entails a write of the exact bytes, the full byte count returned and a successful fdatasync on the same descriptor, in that order. Any short write now stops the owner immediately. Removing the sync or accepting a short write fails the IO proof.

Both append and replay now call the same checked record-length function. It rejects invalid metadata or over-limit lengths before classifying a short body as incomplete. A complete record advances 28–4,636 bytes without passing the end. Accepting one byte too few or ignoring the validity flag failed the proofs. The checks of the header bytes themselves, the publication point in the event loop, and the storage device's persistence behavior are separate obligations.

## 2026-12-18 · From a buffer to a valid request

The parser now has totality proofs and a specification of successful parses. A length starts with the requested marker, contains one to four canonical ASCII digits and ends in CRLF. Its value agrees with a separate recursive decimal definition. A successful request consumes 10–8,192 bytes, with a positive array count of at most five and exactly that many consecutive bulk strings. The proof relates each borrowed slice to its declared payload and each boundary to the end of the previous field.

Changing the decimal multiplier to 11, returning zero bytes consumed, and including the wire header in an argument all failed their respective proofs. The success implication leaves completeness and the distinction between partial and malformed input to further work. All 19 integration tests passed with these checks in place.

## 2026-12-18 · Separating initialization from recovery

An open-or-create policy can hide a missing volume. Durable first boot now requires `--dir DIRECTORY --init`, using exclusive creation. Ordinary restarts refuse missing or empty journals, and a second initialization cannot overwrite a journal. Test 20 covers loss of the file, partial signatures and successful restoration. A correctly formed but stale backup still requires the operator to know which volume and generation are current.

## 2026-12-18 · Group commit

A one-pair check found a serious cost in durable mode. Syncing a separate write per connection produced 113k ops/s vs 507k with Redis AOF always. Split the loop into a serial preparation pass over the ready sockets, a single sync for all staged writes, and a reply pass. A failure exits before the reply pass. There is no deliberate delay to form larger groups.

The new build passed 22 tests. Two tests run eight connections at once. One forces a short append and watches for any reply escaping the failed group. Another kills the owner while draining eight pipelines, restarts it and checks a prefix on each stream covering every observed success. Both passed ten additional runs. Three exploratory durable pairs yielded 122k vs 117k ops/s. The large change in the reference rate makes these poor estimates of the speedup from the change. Durable results are reported separately.

## 2026-12-18 · Key selection, checksums and expiry text

The [public verdict](https://github.com/mikolalysenko/ratdis/actions/runs/50404688357) covered the parser, cache and persistence barrier and caught all 14 deliberate errors in that revision. The next application theorem relates the local bucket to the full-key hash and the routing slot to Redis tag selection followed by CRC16/XMODEM. The specification requires the first valid pair under Redis's rule and forbids a different substring in other cases. The journal checksum now has an analogous CRC32C recurrence. Changing one bit of the CRC16 polynomial caused the inner loop preservation goal to fail.

The TTL parser shares the decimal specification. A successful result witnesses positive canonical digits and the exact absolute deadline, with at most 19 digits. All 22 tests passed. Two new primary smoke pairs on the optimized development build gave a ratio of 2.59. Rerun the full comparison after the checked build.

## 2026-12-18 · Uniqueness and an abstract crash theorem

A probe of a well-formed bucket identifies the only possible live position for that key. Its selected target cannot hold a different live key. The replacement proof now preserves uniqueness under this condition. Erasing a position and advancing time preserve it as well. These are local induction steps. The invariant still relies on one table owner, correct call order and monotonic time.

The checked [recovery model](../specs/Recovery.antt) cuts a sequence of variable-width records at any byte. Recovery preserves an intact stable prefix, takes only complete records from the uncertain suffix, respects their order for every deterministic state transition and gives the same result on a second restart after truncation. It bounds the recovered count by the available bytes divided by 28. Counting an incomplete record one byte early failed the prefix proof. The model assumes the encoder and decoder implement the layout. It does not establish how a particular filesystem behaves on power loss.

## 2026-12-18 · Wire limits and concurrent histories

Added an 8,192-byte binary echo, a rejected 8,193-byte frame and a 600-command pipeline fragmented at pseudorandom byte offsets. A separate history checker now examines 80 short races of three clients on a single key, half durable. It tries legal orders of overlapping operations while requiring every earlier completion to precede every later invocation. The observed replies and final state admitted such an order in all runs. Hand-constructed impossible histories check the checker. These are finite observations.

## 2026-12-18 · Checking the bytes in a staged record

Linked the real writer to the recovery model's width and byte layout. The stage function now proves its capacity decision, that a refusal changes no buffered bytes, and that success preserves the prior buffer and appends the specified offset, cell, expiry, lengths, both CRC32Cs, key and value. The checksum helper sees one record and proves it leaves the preceding fields and payload intact. Adding one to the recorded cell or leaving four bytes out of the header checksum fails the proofs.

An independent test serializes a journal using Python's little-endian struct format and checks a known CRC32C vector. Its bytes matched the running writer for a binary key, an overwrite with 4,096 bytes and a deletion. The full 26-test suite passed. The earlier [public build](https://github.com/mikolalysenko/ratdis/actions/runs/50405648424) verified the hash and expiry changes. Its checked binary measured 2.82× on the primary mix, including one pair below target when the process saw only about half a CPU.

## 2026-12-18 · Checking replay metadata

A total decoder verifies each accepted fixed header against its little-endian fields, physical cell bound, allowed deadlines, position and header checksum. The disk reader also checks shard ownership of the actual key. New cases use internally consistent CRCs on an impossible position, invalid sizes, invalid deadlines and a record copied to the wrong shard. All were rejected without changing the file. All 27 integration tests passed on the optimized iteration build. Checksums do not authenticate a journal or prevent an operator from restoring a stale, valid one.

## 2026-12-18 · Testing parallel owners

Added a placement comparison. Two independent clients use 8,192 keys each, with tags mapped to opposite halves of the slot space. Keep the command count, 90/10 mix, value length, 16 connections and depth 128 fixed. Compare a standalone server, two live owners pinned to one CPU and those same owners on distinct CPUs. Rotate the order and measure from the first start to the last finish. This is a balanced two-owner workload. A hot tag still goes to just one owner.

A two-CPU smoke test with shared client CPUs verified every reply. The manual proof workflow has an optional `measure_shards` input for six trials with separate client CPUs. The primary Redis comparison keeps its original trace generator and now shares its socket and verification helpers with this experiment.

## 2026-12-18 · Audit and operating model

Updated the [proof ledger](properties.md) with the evidence for each of the eight original goals and explicit limits on those conclusions. Added the [owner recovery runbook](operations.md) with a two-process example, a failure matrix, the ambiguous-outcome rule and the operational difference between first boot and restart. Replaying up to J journal bytes is linear work. The storage and scheduler assumptions do not imply any absolute restart time.

## 2026-12-18 · Sync failure after a full write

The [checked writer and decoder build](https://github.com/mikolalysenko/ratdis/actions/runs/50407347757) passed 27 tests and rejected all 23 deliberate errors. Three further tests passed on the same executable. A child-only [libseccomp rule](https://man7.org/linux/man-pages/man3/seccomp_rule_add.3.html) returned EIO for fdatasync while leaving startup fsync and the journal write alone. No SET or dependent GET reply escaped. Restarting on the same boot found the complete but unanswered change. This deliberately demonstrates the ambiguous outcome. It did not simulate power loss.

The other tests verify replay after both expired and deleted positions are reused in a saturated bucket and confirm a volatile owner restarts empty while a second owner continues. The full integration suite is now 30 tests.

## 2026-12-18 · Measurements on the checked executable

The [seven-pair primary comparison and controls](performance.md) used the public build of `e221e9d`. All seven primary ratios exceeded 2×. The ratio of median rates was 2.82×. At depth 16 it fell to 1.69×. With 16 clients at depth 1, Redis won every pair. The durable ratio was 1.42×, with storage-sensitive results. Five pairs using the stock Redis benchmark client independently measured 2.68× on GET and 2.44× on SET.

A [second proof build](https://github.com/mikolalysenko/ratdis/actions/runs/50407618363) produced the same binary SHA-256. Six trials comparing two owners sharing one CPU with the same owners on separate cores showed 1.73× scaling for balanced traffic. Both builds rejected all 23 deliberate faults.

## 2026-12-18 · Maximum topology failure drill

Started all 16 owners with even indices durable and odd indices volatile. Populated one key in every hash slot. Stopped owners 0, 5, 10 and 15. All 12,288 unaffected keys remained readable, and a surviving owner redirected attempted writes to the missing owners. After restart all 2,048 affected durable keys were restored and all 2,048 affected volatile keys were absent. The suite now has 31 tests.

## 2026-12-18 · Full journal boundary

Filled a real 1 GiB journal via 262,144 SETs on an isolated tmpfs. Reads continued, updates and live deletes returned OOM and a missing delete still returned zero. The last value survived a full replay. Startup refused the journal one byte over the limit. The [optional test](../tests/full_journal.py) reproduced this in 19.97 seconds including 8.74 seconds for reopen. A memory-backed filesystem exercises byte handling and the cap. Physical disk latency and power failure need different experiments.

## 2026-12-18 · Hardening the first release

The [release plan](release-plan.md) adds three-voter replication and explicit deployment gates. Started an [independent compiler bootstrap](https://github.com/mikolalysenko/ratdis/actions/runs/50413072999) using only the pinned source tree, Rust and AnTT. The source recipe splits work at upstream's resumable frontend and stage 1.

A durable owner now locks a private directory for its lifetime and compacts at a group boundary. It writes a new, dense log of live records, syncs it, replaces the original and syncs the directory. A replacement failure stops service. The original WAL format stays readable. Added offline initialization and validation, idle slot reclamation and handling for SIGTERM and SIGINT. The application theorem and 39 development tests passed, including an injected rename failure. Those tests are evidence for the integration. The original byte-cut theorem alone does not prove compaction.

## 2026-12-18 · Recovery must reestablish key uniqueness

A review found that valid per-record checksums and correct placement still allow two live cells for one key. DEL would expose the second. Recovery now checks the final buckets before any tail repair. The validator has a two-way contract for the size and uniqueness condition. Lookup proves the first match and, from a bucket with distinct positive-deadline keys, selects the existing cell even if it has expired and another hole exists. A deletion releases the key and value allocations. There is no secure erasure guarantee.

The initialization proof establishes the empty table and its size. Tests construct a duplicate with intact checksums, exercise a valid legacy dead copy, and inspect the actual WAL position after expiry. All 42 tests passed on the development executable. Correct real time on restart remains necessary for the TTL of a key whose deadline has elapsed.

## 2026-12-19 · What a quorum must establish

The [consensus model](../specs/Consensus.antt) gives each voter a finite trace of durable states. Terms can only increase. Within a term the accepted snapshot generation and offset cannot regress. A new promise retains the accepted prefix. Under those rules AnTT checks intersection, exclusive election, fencing and selection of a state at least as recent as any earlier quorum's acknowledged position.

The `preservation` and `agreement` proofs use one ordered stream per term. They induct over arbitrarily many elections. The transfer premise requires that each new term copy its selected parent before adding mutations. Compaction is represented by a generation change retaining the logical history. These are explicit model premises. The model does not prove TCP, file replacement or correct implementation of the transfer. The [decision functions](../src/consensus.rt) check majority, grant, position comparison, replacement and append admission. Read barriers use zero-length appends.

The [checked hardening build](https://github.com/mikolalysenko/ratdis/actions/runs/50414713807) passed the full-journal exercise on tmpfs. Filling and checking the cap took 11.54 seconds. A full reopen with automatic compaction disabled took 8.75 seconds. The default restart then reduced the 1 GiB file to 4,096 bytes, preserved the final value and accepted a new write.

## 2026-12-19 · Static routing across addresses

Added explicit private IPv4 binding and an ordered list of advertised addresses. Both MOVED and CLUSTER SLOTS use those addresses. Loopback remains the default. Only deploy on an isolated trusted network or behind authenticated tunnels. Private IP addressing provides no authentication.

[Partition proofs](../specs/Partition.antt) cover the disjointness, completeness and equal width of supported ranges, and the number of slots available given an owner count. The [owner](../src/policy.rt) and [endpoint index and interval](../src/cluster.rt) contracts link those ranges to routing. The [all-slots test](../tests/all_slots.py) checked 2,064,384 direct GETs against each active owner at widths 2, 4, 8, 16, 32 and 64. The loopback address test uses distinct IP addresses in one isolated network namespace. It does not measure a physical network.

Redis 8.12.2 rejected `EX +1` and `EX 01` in the reference process. Keeping canonical TTL digits agrees on rejection, though the error text needs separate comparison.

## 2026-12-19 · Persistent voters

Implemented the [storage protocol](replication.md) and a separate test client. Five direct protocol tests exercise persistent promises, refusal of old-term reads and writes, metadata damage, mixed identities, failed rename and data sync, torn appends and an interrupted snapshot. The voter never exposes a GET or SET interface. The owner coordinator is the next integration step.

## 2026-12-19 · Owner elections and recovery

Connected normal Redis commands to three durable voters. The owner fetches the maximum accepted parent from its grants, verifies and installs it on a majority, and only then starts service. Every ready group now has a quorum barrier in this profile. Authority never comes from the owner's working copy. The application theorem passed. Seven [new drills](../tests/test_quorum.py) passed on a development build, including a paused old owner, same-port standby takeover, no majority, mixed identities, follower catch-up, working-copy loss and a compacted generation beating a longer stale log. This is process-level evidence on isolated loopback.

## 2026-12-19 · Acknowledged boundaries

The first replicated CI run hit an ephemeral client port during 64-owner startup. The [rerun](https://github.com/mikolalysenko/ratdis/actions/runs/50417669682) passed the full owner/slot matrix after reserving listeners outside that range.

Storage review found two holes. A failed data sync can leave clean cache pages visible to a new descriptor. A complete-length tail can have missing sectors. Added an [independently synced boundary and recovery interlock](storage.md) to both append paths. Reopen copies only validated committed bytes to a new inode. The new four-call trace proof and application theorem passed locally. All 59 development tests passed, covering failures before acknowledgement, operator recovery, corruption of each marker byte, short committed prefixes, zero-filled tails and voter truncation. This costs an extra sync per write group and requires xattr-aware storage and backups. Old development logs lack the marker and require a refill.

## 2026-12-19 · Disk loss and term jumps

A freshly initialized empty voter with an existing ID would violate quorum intersection across crashes. Removed individual voter initialization. [Group creation and replacement](replication.md) now generate a fresh incarnation for all three members. A destructive disk loss requires two surviving, matching directories. The offline tool retires the old majority and seeds the new members from its greatest accepted position. The regression reproduces loss of member B while A alone holds the newest write. Stale C and an empty replacement cannot elect. Recovery from C and A then returns that write on each of three possible new majorities. A checked upper bound on a term jump rejects a proposal at the maximum u64 from a fresh group.

## 2026-12-19 · Observed expiration across elections

The event loop now samples suspend-aware elapsed time once per group. Durable TTL creation, an expired miss and reuse of an expired entry can advance a monotone clock floor in the same log as the data. The command cannot publish its result if that record fails. Recovery and compaction carry the floor forward. The checked observation routine advances it with an exact 28-byte encoding. Recovery checks uniqueness of all allocated keys at time zero, so acceptance no longer varies with wall time. The 64 development tests passed, including a five-minute backward jump simulated in a committed prefix, a newly elected majority after a miss, and rejection of non-increasing time records. Absolute time while a shard is down remains a clock assumption.

## 2026-12-19 · History checking during failure

Added [faults.py](../tests/faults.py). Four clients share three registers while real TCP links are delayed, partitioned or cut within an append. Other rounds lose replies, kill one voter or the owner, race both failures or pause the old owner across an election. Every round elects from a random pair of restarted voters. An independent search checks each register against the recorded real-time intervals and final value. An interrupted call can be absent or take effect once after invocation. A durable canary connects successive epochs. Repeated overwrites force periodic snapshot replacement.

The first 64 rounds of the final harness with seed 8173 passed on the optimized development build. This covered 192 register histories, 1,088 timed commands of which 192 lost contact, and 2,500 extra snapshot-driving writes. This exercises real processes and sockets on one kernel. It cannot simulate host-wide power loss. The proof workflow now runs all eight scenarios twice and accepts a longer optional soak.

## 2026-12-19 · Proving the client release path

Moved all client sends into [delivery.rt](../src/delivery.rt). The standalone mutation path proves each syscall prefix and the final response counts. Failure before publication cannot send a dependent reply. Separate preconditions require an empty local batch, no journal for volatile mode or majority votes for replication. Peer state advances by the exact successful short count and retains the buffer on interruption. The complete application proof passed and negative trials rejected all three changes that omitted commit, sent before sync or ignored a missing majority. All 67 development tests and a 16-round fault check passed. This narrows the gap to a full service theorem. See the [ledger](properties.md) for unproved integration steps.

The [checked time-floor build](https://github.com/mikolalysenko/ratdis/actions/runs/50419266466) also passed the 1 GiB test on tmpfs in 29.89 seconds, including a 9.20 second reopen and fresh inode copy.

## 2026-12-19 · From bytes to replay

The previous recovery result counted widths. Added [an executable mathematical decoder](../specs/Codec.antt) over the actual record fields. It handles both CRC32C values, time records, offsets and length limits. Its inverse, unique parsing, exact byte cuts and committed-prefix fold theorem passed. The Rattle writer now guarantees `Legal` and the exact encoded bytes. The Rattle header reader must accept precisely `Admits`. The marker decision is also specified in both directions. Negative trials rejected both a header reader that always returns None and a decoder skipping one extra byte between records. File reading, command refinement and physical cell validity need additional work.

The [first long fault run](https://github.com/mikolalysenko/ratdis/actions/runs/50419600124) checked 4,096 rounds at `21d385f` with seed 147793. This covered 12,288 register histories, 72,280 timed calls, 12,284 uncertain outcomes and 146,500 additional snapshot-driving writes. Each scenario ran 512 times. Both the [delivery build](https://github.com/mikolalysenko/ratdis/actions/runs/50420733672) and the [codec build](https://github.com/mikolalysenko/ratdis/actions/runs/50421515885) passed on the hosted runner.

## 2026-12-19 · Checked replay on real file reads

Switched the crate root to Rattle. IO permissions now have to be declared on each path that needs them. This exposed a missing comparison guarantee on byte slices. Recovery uses a checked equality helper. Replaced implicit buffering with bounded positional reads, and proved that the loop joins their consumed prefixes into exactly one run of [the state machine](../specs/Transition.antt). A successful read is assumed to reflect a stable file. Each call stays inside the supplied interval, with at most 17,631 replay reads per GiB. See the [details and assumptions](properties.md#from-a-file-to-a-cache).

A new regression overwrites bytes on either side of the 64 KiB boundaries and injects EIO on pread64. The reader must refuse to start. Negative proofs also change a restored clock and the floor returned to the caller. The proof excludes these faults even when the table itself would be unchanged.

## 2026-12-19 · Wire completeness and Redis errors

The frame postcondition previously gave facts only when the parser returned success. [Request.antt](../specs/Request.antt) now quantifies over valid ways to finish the input. The parser has to consume exactly the first complete request, or report a partial request if its end has yet to arrive. A concrete PING layout is a checked witness. The TTL proof also runs in both directions. Deliberate refusals of array headers, one-argument commands and EX durations all fail verification. The output contracts require canonical decimal digits and exact bulk framing.

Compared error responses directly with Redis 8.12.2. Both parsers reject EX +1 and EX 01. Redis distinguishes bad integer syntax and range from representable durations that cannot create an expiry. Added differential cases for these errors, signed limits and wrong arity. All 69 development tests and the application proof passed.

## 2026-12-19 · One model for replies, mutations and log bytes

A leased SET used to consume 28 bytes for a clock even when its data record would not fit. [The data path](../src/kv.rt) now reserves the entire command before appending anything. The [checked transition](../specs/Store.antt) includes the selected bucket, the pending log bytes, clock floor and exact reply. It also checks preservation of unrelated live entries in both directions. Deliberate omissions of the journal append or the actual installation fail separate obligations.

The development capacity test passed in 29.94 seconds. With 4,080 bytes left, SET with EX was refused without changing the file or value. The same 4,080-byte record without a lease filled the file exactly and recovered across restart and compaction. A separate check now carries the 4,096-bucket shape and uniqueness invariant through every peer turn.

## 2026-12-19 · Dispatch and discovery

Connected the parser's frame type to the actual command planner and the table operation. The checked dispatcher now rules out rejecting a valid GET, SET or DEL without handling it, changing the action, changing the store on an invalid request or executing a remote operation locally. Discovery uses the same slot partition and byte encoders as the checked MOVED handler. A deliberate mutation that routes by value failed the redirect proof.

The application theorem passed, then the optimized development binary passed 69 tests and 2,064,384 owner/slot checks. The hosted job now tries Rattle's focused trial on each deliberate code defect after building the positive verdict. It still requires a failure at the intended function and retries with a full build for any other result. Local make challenge continues to use full builds throughout.

## 2026-12-19 · Fresh paired controls

The checked bef79fb binary passed the original mixed workload at 2.89× Redis 8.12.2, with 2.08× the lowest paired ratio. The synchronous row fell to 0.58× after adding the durable boundary. The [results](performance.md) retain all observations, including large swings between runs. The low-depth Python client can also saturate before the server.

Added a native generator using the same trace and a verified byte stream on every socket. It measures full-pipeline latency and records CPU and process IO. Exercised both client schedules, hot-key selection, misses and 4 KiB values on the checked 3457526 executable. The native driver is a test tool only.

## 2026-12-19 · Coalescing durable writes

Observed one write for every eight pipelines on a 16-client workload with the native driver. Up to three additional nonblocking epoll probes before commit brought that to one per 16 in a local development run. Both storage flushes remain mandatory. Timing numbers will use the checked artifact.

[The event merger](../src/net.rt) proves prefix preservation, membership, client type, no duplicates, completeness when space remains and the 64-event cap. Skipping the final event and accepting duplicates both fail their intended proof obligations. The 70-test run included 96 simultaneously ready clients crossing both buffer thresholds, each with a split final PING. All replies and the recovered values matched.

## 2026-12-19 · Pipeline and group limits

The complete application proof includes the pipeline, its exit condition, serial composition of frame effects and the 772,636-byte upper bound at the commit call. The clock allowance is counted once per group. Returning early on a 44-byte buffer and preparing an extra peer turn failed the stopping and group budget proofs respectively. The optimized development build passed all 70 tests.

The prior checked aee4c24 artifact averaged one write per 16 pipelines in two of three longer synchronous trials. The [published results](performance.md) include a slower p99 than Redis in one pair and a 1.25× ratio of median throughput on the shared disk.

## 2026-12-19 · Connection negotiation

The server now tracks the selected wire mode across a pipeline. The pipeline witness includes session state. The total dispatcher verifies a protocol switch on valid negotiation, a stable ID and no further dispatch after QUIT or a refused MULTI or WATCH. This last condition matters for clients that send a transaction and all its writes together.

The application theorem passed. All 75 integration tests passed on the development build, including repeated RESP2/3 switches against Redis 8.12.2 and a redirect using redis-cli in RESP3. A first redis-py 8.2.1 smoke test worked standalone in both modes. In cluster mode it fetched the slot map and then failed at COMMAND. The next step is to give libraries accurate discovery for the supported commands.

## 2026-12-19 · Library discovery

Added bounded command discovery with real arity and key positions for GET, SET and single-key DEL. INFO exposes storage and version metadata. CLUSTER INFO reports the local static assignment, never remote liveness. The application theorem and all 77 integration tests passed. The [client harness](../tests/clients/) completed standalone and cross-owner requests with redis-py 8.2.1, node-redis 6.4.0, ioredis 6.2.0 and go-redis 9.24.1 on the development build. Added a separate workflow job for the same checks against the checked artifact.

## 2026-12-19 · Checking the signal dependency

The first program-wide system call limit was rejected, including on startup, signal descriptor access, waiting and implicit close. The pinned standard library has a checked IO log for signal delivery but lacks the separate effect limit used at an unconfined entry point.

Added [six restrictions](../tools/signal-effects.sh) to the pinned standard library's effect table in the disposable builder. The script checks the file digest before and after. It changes no Rattle source code, compiler, logic, axiom or bootstrap artifact. Each restriction adds obligations to the standard library build. The contract compilation passed locally. The next check is the hosted proof of the library bodies, with a separate cache key.

## 2026-12-19 · The executable's effect limit

Gave main a Linux call limit and checked the exact `main-guarantee` in [a separate proof](../proofs/Guarantee.antt). The application checker rejected the first version. Besides signals, it exposed unchecked offset arithmetic and overly broad effects on destructors and helper calls. A total next-offset check now precedes writes. The proof of peer preparation excludes sending anything. An IO trace of the complete scheduler remains open.

The application theorem passed against the updated library contracts. The checker rejected an extra getuid at main, sending an early OK during preparation and deleting the program limit. The development build passed 77 integration tests. The [preceding client checks](https://github.com/mikolalysenko/ratdis/actions/runs/50431413106) passed on the hosted checked executable.

## 2026-12-19 · Block errors and power loss

Booted the [checked d5cba0d server](https://github.com/mikolalysenko/ratdis/actions/runs/50431413106) on ext4 in Linux 6.12.113 under QEMU 10.0.13. Its SHA256 was `f814b2e7ea39c6ec8c31f9c7e381aa770747cc6be6d16a0d2610d7a73bfeea7a`. The [test device](../tests/disk/) rejected one 4 KiB data write and, independently, the next flush after a data write. Both runs withheld the whole failed group's replies and recovered the previous acknowledgement. The healthy run kept both values after power loss. Five distinct stable images spanning the second SET recovered as old, old, old, old, new. This is bounded experimental evidence on one guest configuration.

## 2026-12-19 · Whole-table lookup

Upgraded the cache invariant from uniqueness inside one vector to global placement, cell validity and uniqueness. Proved that a hit identifies a matching live cell and that every matching live cell in any bucket forces a hit at that physical address. Added an independent rejection test for a correctly checksummed mutation placed one bucket away. Check, recovery and normal startup all preserved the failed file. The application theorem, 77 existing integration tests and the expanded recovery suite passed locally.

The [hosted standard library build](https://github.com/mikolalysenko/ratdis/actions/runs/50432247784) also checked the stricter signal effect bounds. The next run includes the program guarantee witness and the placement checks together.

## 2026-12-19 · Serving and replay

Strengthened the journal relation to check the physical precondition at every intermediate image. [Bridge](../specs/Bridge.antt) proves by induction that each successful parse sequence, including any complete requests before a protocol failure, stages exactly a legal transition sequence from the old image to the new one. Publishing the pending suffix and replaying the same stable bytes restores the table and floor. The proof covers the identity step for OOM and redirects and both records of a time-sensitive mutation. A deliberate one-byte offset change in the live model failed in the connecting lemma. Added it to the negative suite. The local application verdict passed with the stronger commit and drain contracts.

## 2026-12-19 · Second extended fault run

The [checked aee4c24 build](https://github.com/mikolalysenko/ratdis/actions/runs/50428816354) completed 4,096 rounds of eight fault schedules in 1,007 seconds. The linearization checker accepted 12,288 register histories with 72,393 calls, including 12,288 uncertain outcomes. The run also drove 146,500 padding writes. The [balanced two-core experiment](../bench/results/scale-batch.jsonl) on that build reached 10.36 million requests per second. Neither experiment covers cross-host throughput.

## 2026-12-19 · Socket ingress

Connected `Peer::prepare` to the actual Linux read log. The socket descriptor supplied at registration is held for input and delivery, with the stream retaining ownership until the peer is dropped. The proof checks the counted bytes of a partial read, the existing prefix, the parser result and the retained suffix. A queued partial response prevents processing another request. The application theorem and all 78 integration tests passed. The solver rejected reading into the wrong range, reading from a different descriptor, losing the retained bytes and sending during preparation.

The preceding [hosted build](https://github.com/mikolalysenko/ratdis/actions/runs/50433615857) passed the main guarantee witness, table placement, protocol tests and client matrix.

## 2026-12-19 · Recovery and file installation

Proved the journal layout signature, marker lookup and publication, a streaming startup copy with mandatory readback, and the replacement syscall order. The new file is checked in 64 KiB blocks against the old one. A complete copy precedes the marker update. The file sync, directory-relative rename and directory sync must each succeed in order for renewal to succeed. The proof covers the descriptors, sizes and names given to this procedure. Correct path selection, opening a fresh locked inode and filesystem semantics remain explicit assumptions.

Injected EIO on the second block read, second block write, attribute update, file sync and rename. Every failed restart left the committed inode and contents intact. Reopening without the fault installed a fresh inode and served the value. The local theorem passed, including the bound of three copy syscalls per block. The copy receives two 64 KiB buffers.

## 2026-12-19 · Compaction filtering

Separated removal of expired entries from journal emission. Proved that compaction keeps exactly the entries visible at the compaction sample, in order and without duplicating a cell. The original and filtered table have the same visible entries at every future time. This holds for arbitrary entry contents and includes empty keys and binary values. The full application theorem passed on the extracted routines.

## 2026-12-19 · Recovery build under block faults

Repeated the guest ext4 tests against the [e19b5fc artifact](https://github.com/mikolalysenko/ratdis/actions/runs/50436883628), SHA256 `559f54530fdfa98be0c95182168db032d2dfb5cf2d590496a23c950b77eb06e8`. Both block write and flush EIO withheld all the dependent replies. Restart retained the acknowledged state. The five crash images gave old, old, old, old and new in persistence order. A cut after the successful acknowledgement recovered the new value.

## 2026-12-19 · Snapshot emission and capacity

Proved the replacement writer reconstructs the filtered table and clock from its exact output bytes. A partial write cannot yield success. The bound is 4,098 calls with up to 139,711 bytes per call, and 303,824,940 bytes total. The full application check passed. The solver rejected four mutations to packing, clock reset, flushing and write order.

Filled all 65,536 cells on ext4 through the client protocol with 512-byte keys and 4,096-byte values on a development build. The snapshot reached the bound exactly. The first restart including compaction took 5.443 s, the next took 2.830 s. Both preserved every value and the absolute deadline. Added both capacity workloads to the extended workflow for repetition on the checked executable.

## 2026-12-19 · Election gaps

Reproduced an election outage with one voter at term 1,048,576 and two at zero. Blindly proposing one above the highest promise left both healthy low voters outside their allowed jump. The new selector proves that it finds an eligible pair whenever one exists. When none exists, an intermediate promise can advance a lagging peer. Election and catch-up responses stay separate.

The regression failed on the preceding executable. Both the immediate election and subsequent transfer to an overlapping majority passed on the fix. A two-voter test also covers a gap of two full jumps. It observes no installation during either intermediate step. All 18 focused voter and quorum tests passed.

## 2026-12-19 · Voter headers and socket boundaries

Proved encode and decode against the 60-byte header layout, including the group, shard count, owner, member, operation, promise, position, payload length and both CRC fields. The parser accepts every representable encoding, and another identity cannot accept the same packet. The transfer contract ties these bytes to the actual receive and send calls.

Changed the internal transport to one timed MSG_WAITALL per header and per bounded body block. Every short return fails the exchange. A peer cannot refresh the same header timeout byte by byte. Ran the complete application proof and 20 voter and quorum tests. These include 60 single-byte corruptions, valid fragmentation and an incomplete header sent one byte at a time.

## 2026-12-19 · Reproducible compiler and build

The first [source bootstrap](https://github.com/mikolalysenko/ratdis/actions/runs/50413072999) completed in 5 h 37 min. Stages 4 and 5 matched. The resulting compiler SHA-256 is `f33002fbf311d44a0c1d4df229dbcbed5bdb06e401a992fb12f615fdc35747e0`, identical to the pinned development compiler. Added a [release workflow](build.md) that can use this build, start with fresh proof caches on two runners and compare the entire package. A local test packaged the same executable twice and verified identical archives and all extracted files.

## 2026-12-19 · Reject unreplayable replica appends

Reproduced a voter acknowledging a checksummed SET to the third cell of an empty bucket, then refusing to restart. A voter now validates every append on a replayed table. The checked suffix must fit the previous state, address the correct shard, preserve uniqueness and protect unrelated live entries. A rejected candidate triggers a reload from the old committed bytes. Tests cover malformed suffixes after tentative in-memory changes and refused snapshots.

The full-group test loaded 65,536 maximum-size values, added an empty member, confirmed a write while one voter was down and re-elected with only one voter containing that write. Both owners returned every expected value. On a development binary, the three-voter election took 12.792 s and the two-voter election took 9.901 s. Peak resident memory was 301,352 KiB for the largest voter and 302,388 KiB for the largest owner. Added the test to extended CI to repeat it on the checked executable.

## 2026-12-19 · Election reports and publication

The review found a gap between proving that two votes suffice and proving which responses the owner actually counted. [The election and APPEND contracts](quorum-proof.md) now follow the exchanges in member order and require matching replies. An election must take the greatest granted position. Every replicated client send requires two actual confirmations of the selected round. The full application theorem passed for both changes. Six election mutations and ten APPEND mutations failed at their intended proofs. A loopback test changes one response field at a time, including a stale generation on a read barrier.

Moved the local or replicated release decision into an IO contract on the journal itself. Its input is the pending buffer before the commit. Only an empty local buffer can take the immediate path. The replicated mirror uses one checked write and stops on a short result. Reconnecting a voter happens after release. The independently checkable parts of the proof still rely on descriptor provenance and durable peer behavior.

## 2026-12-19 · First clean release rehearsal

[Run 50494064714](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714) checked `a60d261` using [the compiler rebuilt from source](https://github.com/mikolalysenko/ratdis/actions/runs/50413072999). Two fresh builds produced [the same archive](https://github.com/mikolalysenko/ratdis/attestations/83917662), SHA-256 `95edae9dca3fcf1d23d964e6d0e7026c86d2a640a2697e8898842c680fc0b4a9`. This is a baseline for later changes.

* The [fault run](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714/job/155813541301) checked 12,288 single-key histories in 4,096 rounds, seed 147793. It found a legal order for each history, including 12,288 calls with uncertain outcomes among 72,190 calls. All participants ran on one host.
* The [capacity test](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714/job/155813541353) reread all 65,536 maximum-sized values after compaction, restart and elections. Restart took 7.325 seconds with compaction and 3.822 seconds on reopen. Election took 15.669 seconds with three members and 11.080 with two. Peak RSS was 303,228 KiB for an owner and 301,368 KiB for a voter.
* [Balanced throughput](performance.md) reached 11.77 million commands per second across two cores. This exercise routed requests directly. A popular hash tag can still concentrate demand on one owner.

The rehearsal predates the election, confirmation, storage trace and startup proofs. Check the revision in the attestation when comparing a candidate with this baseline.

## 2026-12-19 · Trace the send path and reboot the guest

[Run 50502926846](https://github.com/mikolalysenko/ratdis/actions/runs/50502926846) checked the optimized executable at [50e1908](https://github.com/mikolalysenko/ratdis/tree/50e1908), SHA-256 `a94fc3c50399a6a64369ce578535570fc369c5f8997380d43e64ae958c345663`. Its Redis integration tests, short failure histories, slot coverage and shard measurements passed. This is the first shared build with both the wider connection table and the wider slot map. The group proof follows a poll and the individual reads through staging and release. Slow clients share one immutable discovery response per owner and track separate send offsets.

Booted that binary on ext4 with a Linux 6.12.113 guest and a writeback block device in QEMU. After the first acknowledged key, both a device write error and a failed flush withheld the entire dependent pipeline. Fresh kernels recovered the first key alone. After a successful reply both keys survived. Five distinct persistence images from the success case recovered the old, old, old, old and new states in that order. The [device log](evidence/50e1908-ext4.log) records the image and server digests. These are results for a specific [drive model](../tests/disk/README.md), including sector-atomic writes and honest barriers.

A gap remained between the proof of an exact replay **on success** and the claim that a valid disk can actually be read. Added separate obligations for a failed marker read, signature check, read window and stream replay. The input must come from a legal, correctly routed encoding and an enabled sequence of physical transitions. Stable reads supply exact requested slices. A suffix after the published offset is unrestricted. Added adversarial checks for refusing a valid empty log, a full page and the upper shard-count boundary.

## 2026-12-19 · Count the replies and their return values

The [checked package at 81b8240](https://github.com/mikolalysenko/ratdis/actions/runs/50505720602) ran the same [ext4 guest tests](evidence/81b8240-ext4.log) after the incremental APPEND and lease changes. Eight reboots covered two injected device errors, an acknowledged write and five power cuts. A new owner recovered the old state after each error and the new state after the successful reply. The five cuts again yielded four old states followed by one new one. The same executable served the six paired comparisons against Redis at each of three operating points in the README.

A group with 64 events can contain fewer than 64 sends. Previously the code had to reconstruct which send results belonged to which events. [73c56cf](https://github.com/mikolalysenko/ratdis/actions/runs/50506546817) records each compact index during selection, using 64 for a skipped event. The checked group now includes applying these results to client cursors. If publication fails, no cursor advances. The [regression test](../tests/test_receipts.py) mixes incomplete inputs, complete commands and closing peers with different reply sizes. The optimized proof and Redis integration passed. This revision postdates the throughput numbers above.

## 2026-12-19 · Check the result for every event

[Run 50507949932](https://github.com/mikolalysenko/ratdis/actions/runs/50507949932) checked the optimized executable at `3d45a7a` and its Redis comparison. [Observation.completed](../specs/Observation.antt) joins the publication, ticket, syscall and cursor proofs for a whole returned group. It uses the actual postcondition of `net::turn`. Observation of a particular final cursor requires that event token to occur once. Every additional readiness poll must already preserve uniqueness when adding tokens.

On the earlier `81b8240` executable the [incomplete-frame regression](../tests/test_admission.py) could hold a slot for four seconds with a one-second idle limit by sending part of a SET every 80 ms. Account for completed frames and successful writes instead. On the fix the active peer stays available, the unfinished SET disappears with the idle connection and the next tenant sees a missing key. Disabling the timeout still allows a split binary request to finish.

## 2026-12-19 · Change majorities across abrupt power cuts

The [three-voter guest test](../tests/disk/README.md#three-voter-power-loss-storage-errors-and-partitions) ran the [checked package at 3d45a7a](https://github.com/mikolalysenko/ratdis/actions/runs/50507949932) on separate ext4 volumes. Following a block write error, the failure marker survived a power cut and blocked normal validation. Following a flush error, Linux aborted the ext4 journal. Even a probe file could no longer be created. This is why a supervisor must keep a failed service down independently of any marker on that device.

Both [recorded runs](evidence/3d45a7a-quorum.log) withheld the dependent pipeline, recovered the last acknowledged overwrite on a different majority and kept an observed expiry absent on a slower clock. Cutting the private link then stopped the owner. The guest fixture is now part of the release, soak and requested disk checks.

## 2026-12-19 · Account for connections across server turns

[Run 50511807026](https://github.com/mikolalysenko/ratdis/actions/runs/50511807026) checked the executable at [df6ca74](https://github.com/mikolalysenko/ratdis/commit/df6ca74), including [the free-stack invariants](properties.md#connection-allocation-and-reuse). The same binary passed both guest suites. The three-voter runs exchanged 144 and 146 frames before isolation and dropped 11 in each partition. The write error left a durable marker. The flush error caused a read-only remount, and recovery used the independent restart fence. Both recovered the last acknowledged value and preserved the expiry across a three-hour backwards change of owner clock.

The [disk transcript](evidence/df6ca74-disk.log) omits emulator package installation output. On the [full-session run](evidence/df6ca74-connections.json), `tests/full_connections.py --rounds 5` checked 393,216 commands in six passes, including one after replacing 4,096 of the 16,384 live connections. It saw 20,480 distinct IDs. Peak owner RSS was 202,656 KiB. This exercise checks isolation and admission. It does not estimate throughput.

## 2026-12-19 · Bind voter transitions to the storage protocol

[Run 50513520718](https://github.com/mikolalysenko/ratdis/actions/runs/50513520718)
checked the optimized program through the [publication changes](https://github.com/mikolalysenko/ratdis/commit/2e70dbb).
A PREPARE can advance a promise or lose its response. An INSTALL can
publish a new generation and lose its response. Treating every failed
connection as an unchanged vote would erase both cases. The handler now
describes the durable vote separately from whether it keeps the connection.
[The model](../specs/VoterStep.antt) derives the corresponding legal step.
The loop also checks table validity and ballot bounds across requests.

We replaced four snapshot loops with [one implementation](../src/transport.rt).
A timed Python test socket returned the first 65,536 bytes of a 65,580-byte
body from one receive. A separate socket-pair experiment reproduced that
behavior. The test client now reads until the declared size or EOF. All
59 focused development tests passed, including interrupted uploads and
failed reads and writes on the second page. [The contract](replication.md#streaming-a-full-snapshot)
states which bytes can cross each descriptor and how many calls the loop
can make.

## 2026-12-19 · Make offline group replacement single-use

A test with two retired directories produced two different replacement
group IDs. Two members in each group then granted PREPARE. The old
procedure relied on operators choosing one result. The new procedure
[records a single successor](replication.md#retiring-a-pair-and-resuming-a-rebuild)
on the source pair. An interrupted operation can finish activating its
original three replacement voters without resetting an existing promise.

The [new tests](../tests/test_rebuild.py) reverse the pair, try all other
intersecting pairs, corrupt the last seed, and exercise each cut between
activations. An injected I/O error on the first decision read left all
three seeds unable to vote. Retrying the same command completed the
recorded group. A separate failed write while copying let the same pair
restart on unused destinations before a decision existed.

### 2026-12-19 · Match received bytes to voter histories

An owner checks three replies before it can release a replicated group.
For [elections and APPEND](replication.md#relating-received-grants-to-a-ballot)
we can now relate the bytes in those reads to the actual responses of
the voter handlers. The model takes a reliable association of streams
and handler events as input. It derives the selected parent and the
majority's published position separately. A read with no pending writes
goes through the same APPEND proof.

Rebuilt the Go fixture to include the largest topology. The checked
`50e36f9` package passed the redis-py, node-redis, ioredis and go-redis
matrix including 16,384 advertised owners with one active endpoint. That
last case exercises discovery and routing without running 16,384 servers.

### 2026-12-19 · Follow the winning report through FETCH

The election proof chose a highest parent. The next step could still
read a different link or request a different image. The owner now passes
the actual votes and choice into the [checked transfer](replication.md#installing-at-the-selected-source).
It verifies the selected link's identity against the configuration.

The checked `50e36f9` owner stayed running after a FETCH response with
an undefined capability, a nonzero checksum or an invitation to promote
an empty WAL. Each response had a valid header CRC. The stricter check in
`d834dfb` also rejected unrecognized capabilities, which broke forward
compatibility tested by `test_owner_installs_on_unknown_capability`.
`SourceReply` now accepts unrecognized capabilities by falling back to
ordinary INSTALL while still rejecting nonzero checksums and invalid
promotion offers (empty WAL, non-advancing term or length above 1 GiB).
Outbound FETCH and INSTALL headers and page loops now share the paired
[Ship contract](../specs/Ship.antt). With a valid image it recovered
the value from each of the three possible winning members after that
member disconnected. Two real voters installed the exact bytes in all
three cases.

## 2026-12-19 · Offline arbitrary N → M shard expansion

Added `--reshape-check OLD NEW CHILD SOURCE0 [SOURCE1]` and
`--reshape OLD NEW CHILD SOURCE0 [SOURCE1] DEST` (`src/reshape.rt`,
`specs/Reshape.antt`, `tests/test_reshape.py`) for offline expansion
with `1 <= OLD < NEW <= 16384` and `CHILD < NEW`. Using
`cluster::bounds` and `Partition.two_sources`, each child pulls from
the exact 1 or 2 adjacent old owners, validates and locks clean tagged
standalone sources read-only, selects a common cut at least both clock
floors and wall time, and checks joined buckets against `WAYS = 16`
before creating or publishing `DEST`. Publication reuses
`Journal::child` (`RENAME_NOREPLACE`) plus readback and ordinary
read-only reopen.

This is offline expansion only — not live rebalancing — and remains
bounded by the 16,384 Redis hash-slot ceiling and per-key serialization.
