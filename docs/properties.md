# What ratdis can establish

These were [the original proof obligations](https://github.com/mikolalysenko/ratdis/blob/aa22c86/docs/properties.md). They have three kinds of evidence. **Checked** means a property in the optimized Rattle build or an AnTT theorem about an explicit model. **Derived** is a paper argument below, conditional on the code, input limits and scheduling assumptions. **Tested** means specific executions passed. The [design](design.md) defines the supported protocol and fault model.

## Executable contract

The [entry point](../src/main.rt) has an explicit effect bound. [Guarantee.antt](../proofs/Guarantee.antt) checks the actual `main-guarantee` from Rattle against [that bound](../specs/Service.antt). Dropping it fails the witness. The [table](../specs/Allows.antt) gives the allowed Linux calls by Rattle name, including specific socket options and ioctls. It allows runtime allocation operations, heap exhaustion, panics and indefinite execution. Runtime setup, exit and panic diagnostics have the compiler's own rules.

The preparation of a peer can read, and the command and pipeline loops can allocate but make no Linux calls of their own. The reply writer is limited to sendto. Local publication can additionally write, sync data, set the boundary and sync metadata. The standard library has [six additional effect restrictions](../tools/signal-effects.sh) checked on the original signal and thread functions. These limits apply to the call graph, including destructors.

The top-level limit permits any operands of an allowed call. It does not prescribe their order or prove end-to-end durability. The more detailed IO contracts on the publisher, replay loop and reply writer are separate. The outer scheduler still has to choose the correct socket and file descriptors. A negative control adds a forbidden send during preparation. Others add a syscall to main and remove the limit entirely.

## Evidence and gaps

| ID | What is checked | Where the evidence stops |
| --- | --- | --- |
| P1 · Framing | [Parser](../src/resp.rt) totality, correct decimal value, markers and CRLF, count, size, progress and exact ordered payload slices on success. [Request](../specs/Request.antt) gives the converse for every valid layout, including fragmented frames and arbitrary pipeline suffixes. Bulk and decimal reply encoders produce the exact bytes. | An incomplete but extendible frame must give Partial. The parser can wait for more input on some irreparable prefixes. Leftover TCP bytes are [tested](../tests/test_cache.py). |
| P2 · Bindings | [Lookup and mutation](../src/policy.rt) give exact live hits, absence on miss within 16 ways, a safe target, exact stored bytes and preservation of other positions. [Data operations](../src/kv.rt) prove the selected bucket, new table, response bytes and exact pending log for a validated action. Initialization, successful recovery and the serving loop check bucket size and [uniqueness](../specs/Map.antt). | [Dispatch](../specs/Dispatch.antt) checks that every valid data frame executes exactly its action locally or leaves the store unchanged and redirects. End-to-end clock monotonicity and storage selection are still needed. The complete network service has no linearizability theorem. [Contended histories](../tests/test_history.py), collision tests and 10,000 commands compared against Redis check the integration. |
| P3 · Expiry and deletion | Equality to the deadline is expired. [TTL parsing](../src/command.rt) succeeds exactly for canonical positive integers with an absolute deadline in range. It checks both units and distinguishes nonpositive durations from out-of-range integers. Erase sets the targeted deadline to zero. | Clock accuracy and TTL persistence across downtime are tested or assumed. |
| P4 · Bounded work | [Loop invariants and measures](../proofs/Invariants.antt) for the parser, key hash, tags, checksums, expiry text and a probe of at most 16 positions. [Hash definitions](../specs/Hash.antt) tie both key hashes to input bytes. | The command-level byte counts below are derived. There is no instruction, cycle or wall-clock theorem. |
| P5 · Buffers and scheduling | The [pipeline](../specs/Pipeline.antt) has ordered frame semantics, a consumed-byte bound and a charged journal size. The [event loop](../src/net.rt) checks the pending-byte cap at the commit call. | Input delivery, the mapping from reply buffers to client sockets and wall-clock scheduling still need integration evidence. Backpressure, concurrent clients and malformed peers are exercised. The kernel and clients can stall indefinitely. |
| P6 · Storage and publication | Checked [record staging](../src/journal.rt), time advancement, [commit boundary](../src/frontier.rt), success and failure [IO traces](../specs/Lib.antt), [reply release](../src/delivery.rt), settled offsets and partial write handling. The [byte decoder](../specs/Codec.antt) covers every cut of an encoded sequence, arbitrary suffixes after a durable boundary, and prefix-free record decoding. | [Crash and corruption tests](../tests/test_journal.py), [the 1 GiB cap](../tests/full_journal.py) and [concurrent fault histories](../tests/faults.py) exercise the connections. The [positional read loop](../specs/Read.antt) now establishes exact replay on success under stable file semantics. Descriptor identity, event selection and storage behavior still require separate evidence. |
| P7 · Routing | [Tag selection and slot](../src/cluster.rt) agree with the first-brace rule and CRC16/XMODEM. The [owner function](../src/policy.rt) is bounded and gives the specified partition at every supported width. [Routing](../specs/Routing.antt) proves unique selection, exact discovery and MOVED bytes, and exclusion between local and remote. | [All slots, redirects and loss of four of 16 live owners](../tests/test_cluster.py) exercise CLI configuration, actual wire replies and restart. Membership agreement and fencing of old writers are operator responsibilities. |
| P8 · Build | The [build](https://github.com/mikolalysenko/ratdis/actions/runs/50407347757) checks the library and application theorems and requests an optimized executable verdict. [Negative controls](../tests/challenge.py) require rejection at the intended proofs. | No project axioms, foreign code or unsafe blocks. The [research preview's trust boundary](https://github.com/anthropics/rattle/blob/main/rattle/docs/THREAT_MODEL.md) and the [third-party bootstrap](log.md) still apply. Functions without totality contracts may panic or block. |

## From a frame to its owner

[Dispatch](../specs/Dispatch.antt) compares command words after ASCII case folding. For any frame the pure planner returns a data action exactly for a supported GET, DEL or SET, including the supported EX and PX modifiers. A matching action must use the requested key, value, operation and deadline. The total [dispatcher](../src/command.rt) checks the following consequences.

* Every supported data request returns either the exact single-key response described below or the exact redirect for a different owner. Redirection preserves the whole store.
* A frame outside the data language leaves both the cache and the journal unchanged. [Connection contracts](../specs/Client.antt) cover exact successful responses for PING, ECHO, SELECT 0 and QUIT as well as discovery. They track the connection ID, protocol selection and terminal commands. HELLO metadata, client names and most diagnostics still rely on tests.
* For a supplied list of advertised hosts, the constructor checks the port interval and host count, then produces exactly the corresponding ranges, host strings, ports, node IDs and destinations. The same interval predicate determines redirects. A given key has a unique effective tag and target at each supported width. The configured shape is carried through the event loop.

These contracts begin with a parsed frame or a supplied address list. The command-line conversion, complete stream of frames and communication between clients and owners have separate obligations.

## Pipeline order and journal budget

The [total consumption loop](../src/net.rt) processes at most 8,192 buffered bytes at a shared clock sample. [Sequence](../specs/Pipeline.antt) witnesses each intermediate store, connection state, response prefix, frame and byte offset in order. Each step consumes at least ten bytes. Each accepted data frame must satisfy the dispatcher contract, and each response extends the existing output. A protocol rejection appends the exact error after all complete responses. A connection marked for closure cannot execute a subsequent frame. An open connection cannot stop with room in its output and a complete legal layout at the current input position. The [socket contract](../specs/Receive.antt) relates that buffer to the actual Linux input log.

Each call to `Peer::prepare` either leaves the store, session, output and buffered data alone or processes exactly the retained bytes followed by the counted prefix of one read. A turn draining queued input needs no read. Both cases preserve the unconsumed suffix exactly, even if moving it in place overlaps the source range. Each read uses the registered descriptor and the remaining buffer space. An unfinished write goes back to the send queue before another read. The guarantee assumes the descriptor supplied at registration denotes the intended socket. Descriptor lifetime, scheduling and eventual delivery are separate obligations.

The [parser](../src/resp.rt) accounts for the lengths of the first three payloads. A data command with K key bytes and V value bytes occupies at least 19 + K + V wire bytes. Its data record uses 28 + K + V. The [charge](../specs/Store.antt) is the length of the pending buffer plus 28 if the journal clock can advance at this sample. An actual advance consumes that allowance. Each command increases the charge by at most 28/19 of its wire size. This covers clock-only misses and refusals as well as writes.

The loop carries that inequality across commands. A single peer adds at most 12,072 charged bytes. Starting from an empty pending buffer, 64 peer turns and the initial allowance bound the entire staged group by **772,636 bytes**. The commit call requires that bound and the voter barrier requires at most 1,048,576 bytes. A programmer adding a second preparation for the same turn must discharge a new proof obligation.

## Executing a single-key action

[Store.antt](../specs/Store.antt) specifies GET, SET and DEL at a sampled time. The input action has already passed size, arity, routing and expiration checks. In this representation zero denotes a GET or DEL, a positive finite deadline denotes a leased SET and the maximum unsigned integer denotes a persistent SET.

* [Resident cell validation](../src/cache.rt) checks the size and deadline domains, cleared tombstones and exact full-key bucket. It runs over the recovered and compacted tables. The [position theorem](../specs/Store.antt) combines placement and within-bucket uniqueness to exclude duplicate positive-deadline keys anywhere, including expired ones. The lookup theorem connects an action’s hit flag to every matching live cell in the entire table.
* The lookup witness distinguishes a matching live key, a vacancy and a full bucket. A successful SET installs the specified key, value and deadline. A DEL leaves no live match. For each unrelated live entry, presence at its old index is equivalent before and after the command. Only the bucket determined by the key hash may change.
* A successful read has to append the specified bulk value or null reply to the previous response buffer. SET, DEL, bucket capacity and journal capacity also have exact byte responses.
* In durable modes the state transition includes the clock floor, file offset and pending byte buffer. A refused operation leaves all three unchanged. Each successful mutation stages its record after the clock record if one is needed. A successful observation of an expired key raises the floor at least to its expired deadline.
* This contract ends at the staged buffer. The [separate release proof](#from-a-file-to-a-cache) applies to a supplied batch and reply list. Connection ownership and the exact pairing of replies with sockets are additional obligations.

The [voter envelope](../specs/Wire.antt) has an exact 60-byte encoding. For every representable message, parsing its encoding recovers the same message and another identity cannot accept those bytes. The inverse theorem needs no checksum collision assumption. The decoder checks the full identity, both WAL bounds and the CRC over all 56 preceding bytes. [Transfer](../specs/Transfer.antt) proves a header receive requires one complete 60-byte MSG_WAITALL input and returns the decoded fields of those exact bytes. Each transmit attempts exactly the encoding on its supplied descriptor with MSG_NOSIGNAL, reporting success only for a full send. These properties leave connection identity, delivery, ordering across sockets and authentication to the transport and caller.

The [ballot selector](../specs/Ballot.antt) covers all three pairs, including unavailable members and integer exhaustion. For any snapshot of promises, a positive selection admits at least two eligible voters. If any representable term would admit two, the selector produces a positive selection. The Rattle function proves both implications. A catch-up step never overshoots its target and takes a full bounded jump unless it reaches the target. A snapshot predicts eligibility only. A promise change, outage or another contender can still prevent grants.

## Compaction

The [filter proof](../specs/Projection.antt) covers the in-place walk over every bucket. At each step the untouched prefix is followed by precisely the order-preserving live subsequence of the original suffix. Each retained entry has a distinct index in the original vector. This preserves size bounds, placement and uniqueness. `equivalent` proves both directions of membership for every entry at every later observation time. It includes the entire key, value and absolute deadline. Physical cell numbers may change.

The [snapshot proof](../specs/Snapshot.antt) follows the actual write calls. After packing bucket `b`, the bytes already written and those still staged reconstruct the first `b + 1` buckets, leaving the rest empty. The clock record comes first when the floor is positive. On success the exact emitted bytes consist of the layout signature and a log satisfying [Stored](../specs/Bridge.antt) for **any** empty initial table. A short or failed write aborts. This contract covers emission on the supplied descriptor. Persistence still requires successful installation on a fresh file.

The proof bounds emission at 4,098 write calls, 139,711 bytes per call and 303,824,940 bytes in total. The last bound is tight. One signature, one clock record and 65,536 records at 4,636 bytes each attain it. [full_table.py](../tests/full_table.py) constructs that workload and reads every value after compaction and after reopening.

## Deriving a command bound

Let F be request bytes, K and V be key and value sizes, and W be the number of candidate positions. F ≤ 8,192, K ≤ 512, V ≤ 4,096 and W ≤ 16. These are per-request limits for the data commands. Count byte inspections, comparisons, copies and journal bytes. The arithmetic does not assume random hashes.

1. **Parsing.** Each length has one marker, at most four digits and CRLF. There are at most six length fields and ten payload delimiter bytes. The parser checks at most 52 such byte positions per attempt. It borrows payloads without scanning their contents. A fragmented frame can repeat this bounded header work. It needs at most F successful input reads, even with one byte per read. There is no retry loop on a would-block result. Buffer compaction can move at most 8,192 residual bytes per peer turn.
2. **Hashing.** The local hash visits K bytes. A clustered request can also search for braces over at most K positions and run at most 8K CRC steps. A TTL has at most 19 decimal steps. The two hashes serve different purposes. Cluster tags do not replace local key identity.
3. **Lookup.** The probe starts at zero, advances one candidate per unsuccessful iteration and decreases the measure 16 − i. A full bucket can cost W exact key comparisons of at most K bytes apiece. That is at most 8,192 logical key-byte comparisons. Hash collisions cannot create a longer chain. A full bucket returns an error instead of scanning elsewhere.
4. **Copying and logging.** A replacement copies K + V bytes. A hit returns at most V payload bytes. Each durable change adds exactly 28 + K + V bytes, at most 4,636. Deletion uses V = 0. Each record's CRC32C loops run 8(K + V + 24) bit steps. The static slot map has one row per owner.

This gives **O(F + W·K + V)** algorithmic work for a data command, with amortized vector growth, and **O(1)** additional storage at the configured caps. Per-turn buffer movement is accounted for separately. Allocator pauses, scheduling, I/O and transport costs are outside the model. The [performance experiment](../bench/README.md) measures throughput separately.

## Deriving the per-owner bounds

| Quantity | Bound | Reason |
| --- | ---: | --- |
| Logical key/value bytes | 288 MiB | 4,096 buckets × 16 positions × (512 + 4,096). Collisions can cause an earlier refusal. |
| Requests per peer turn | 819 | The shortest accepted frame is 10 bytes, including an empty command name. |
| Requests per group | 52,416 | At most 64 ready events × 819. A socket is registered once with the level-triggered epoll loop. |
| Logical input and output | 10 MiB | 128 × (8,192 input + 65,536 high-water mark + 8,192 maximum extra reply). Even the largest PING echo is shorter than its request. GET and the 64-row slot map fit as well. |
| Journal bytes per group | 772,636 | Checked as 64 × floor(8,192 × 28 / 19) + 28. A byte-level calculation using complete commands gives a slightly smaller upper bound. |
| Sync calls per active journal or voter | 2 | One combined append and fdatasync followed by a boundary update and fsync. Empty groups skip both. Replacement and recovery have additional barriers. |
| Complete records per restart | 38,347,921 | Floor of (1 GiB − 16) / 28. The model proves 28 × recovered count ≤ available record bytes. |

When a write has been staged, the event loop can make up to three further nonblocking readiness probes. The [checked merger](../specs/Batch.antt) leaves all previous peer tokens in order. Each new token must have appeared in that poll, be below 128 and differ from every preceding token. If the group has room left, no eligible token in the result can be absent. Each merge scans at most 64 old and 64 new events. The initial epoll result is assumed to include each registered descriptor at most once.

Limits on logical bytes exclude allocation slack, descriptors, metadata, runtime, stack, code and kernel buffers. Large response queues can remain pinned by slow readers. Each peer gets one nonblocking read and at most one nonblocking write per ready event. A single blocked sync stalls that shard. For a journal of J bytes, recovery takes **O(J)** work with a fixed header and a 65,536-byte replay window in addition to the cache.

## Why the crash argument works

[Codec.antt](../specs/Codec.antt) defines the actual little-endian fields, both CRC checks, the reserved time record, length and offset limits and a byte reader. The checked stage routine appends exactly `encoded offset r` and proves `Legal offset r` on success. The checked header decoder succeeds exactly under `Admits` and returns the matching fields. The marker decoder also has an exact decision contract. The following results are checked in AnTT.

* `roundtrip` consumes a legal record from a stream with any following bytes. It returns the original cell, key, value and deadline and leaves that suffix untouched. `unique` rules out a different interpretation at the same offset, independently of CRC collisions.
* `cut_stream` runs a byte reader with enough steps for the original list. For every byte cut of a well-formed encoded sequence it returns precisely the abstract complete-record prefix. It reasons about a partial header and a partial body separately from valid complete records.
* `recover` takes exactly the committed byte count after the 16-byte file signature and excludes any following bytes. For every deterministic interpretation of a mutation, folding this decoder output equals folding the original changes. These codec results do not establish that a particular disk read returned the expected stream, that a record belongs to this shard, or that a particular table transition was correct.

### From a file to a cache

The Rattle replay path uses a plain Rattle crate root. This makes IO permissions explicit on the functions that perform it. This change confines the pure paths called by the proof. The entry point delegates to effect-limited setup and scheduling code.

* The checked record reader succeeds exactly when `passes` is true and returns the decoded fields. Its bytes re-encode identically. The cell update succeeds exactly under `Enabled`. An accepted change performs the physical table operation or advances the clock. A rejected cell update leaves both unchanged.
* [Transition.Run](../specs/Transition.antt) witnesses the complete list of legal mutations. Its stream is required to equal the exact input bytes. Its final image must equal the left fold of the physical transition over the initial buckets and clock. `readback` proves that for bytes emitted by a legal list, both the witness list and the resulting image agree with that list.
* [Bridge.batch](../specs/Bridge.antt) takes the actual `net::consume` postcondition. For a durable store its exact pending suffix must represent an enabled run from the previous table and floor to the new table and floor, including empty replies, journal refusal and any terminal parse error. Each delete must name an existing cell and each clock must advance. The proof composes by induction over requests and by transitivity across batches.
* `Bridge.extend` and `Bridge.publish` preserve this correspondence when we append to a matching prefix and advance the sync offset. `Bridge.restart` proves that successful replay of those same bytes from the same initial table recovers exactly the resulting cells and persisted clock for every suffix beyond the frontier. This is a conditional equivalence. File selection, committing the right inode and the success of every recovery attempt require separate arguments.
* [Read.Loaded](../specs/Read.antt) connects the loop to the actual `pread64` log. Assume that each full-length successful read of this descriptor returns the requested bytes of the same file. For any such file of sufficient length, success implies a Run from the initial cache at clock zero over precisely bytes [16, end) of the journal. The file base is zero for a standalone log and 60 for a voter. The bound excludes its identity prefix.
* Each replay read asks for 1 to 65,536 bytes inside the committed interval. Every nonfinal successful window advances by at least 60,901 bytes because a record is at most 4,636 bytes. The checked bound for a returning replay, including its last failed request if any, is `ceil((end - 16) / 60901)` calls. This gives at most 17,631 positional reads at the 1 GiB cap. Signature checks, directory operations and the fresh inode copy are separate. A syscall may block indefinitely.

The [frontier inspection contract](../specs/Boundary.antt) checks the actual descriptor, name and size of the extended attribute read. The marker must have the correct magic, checksum and in-file length. [Startup copying](../specs/Copy.antt) permits positional reads of either file and writes only to the fresh descriptor. For a prefix of B bytes, including any voter header, at most 3 × ⌈B / 65,536⌉ such calls occur. Every successful block has one full read of the source, one exact write, and a matching full read from the destination. For consistent reads of each range `Copy.prefix` proves equality of the two complete prefixes. This readback can hit the page cache. Durability still depends on the following sync operations.

The [replacement contract](../specs/Rename.antt) orders file sync, directory-relative rename and directory sync and checks the return value at each step. Both operands use the supplied directory descriptor. [Renewal](../src/frontier.rt) requires a complete verified copy before setting the destination attribute and a successful marker before any installation call. A successful renewal covers all three operations in order, including sync of the directory. The raw-descriptor procedure is called after the directory wrapper opens and locks the fresh file.

The loop contract is conditional on success. Errors abort startup and the caller must discard any partially restored table. Selecting the right descriptor, base, signature and end, accepting every reachable history and excluding an obsolete but internally consistent file require further evidence.

Take a sequence S of stable changes and an uncertain group U. Let C(X, n) be the longest complete record prefix of X within n bytes. The model proves

```text
C(S ++ U, size(S) + n) = S ++ C(U, n)
fold(step, initial, S ++ C(U, n)) = fold(step, fold(step, initial, S), C(U, n))
C(C(X, n), size(C(X, n))) = C(X, n)
```

The second equation holds for any deterministic state transition. The physical cell in a record makes replay independent of the time of restart. The last equation is the idempotence of reopening a repaired prefix. Corruption is outside the prefix model. Detected corruption stops the owner.

The serving loop assembles reply slices and a count. For a standalone write group the [local release procedure](../src/delivery.rt) proves the following at every syscall. Either it is still publishing the batch, or the complete write, fdatasync, boundary xattr update and fsync have succeeded on one descriptor before a prefix of the specified sends. A failed publication returns without sends. On success every selected reply gets one sendto with its supplied bytes in order. Each result slot records that syscall’s return value. The [peer bookkeeping](../src/net.rt) keeps the unsent suffix on short writes and handles EINTR and EAGAIN. The event loop must establish an empty pending buffer before finishing a peer.

Replicated delivery requires a majority result even for a read. Local read-only delivery requires an empty batch. Volatile delivery requires the absence of a journal. These are checked function contracts. There is no whole-program IO trace theorem linking every input to its output. The application still has to choose the correct file and socket descriptors, keep the input and reply slices associated with the right peer and supply each authentic voter response. Negative controls remove the commit, move the send ahead of publication and remove the successful majority check.

The [storage protocol](storage.md) uses a separate synced end on the inode. Under those assumptions the durable end identifies a complete sequence S. Bytes after that end are ignored even if they form complete records. A group that reached the new boundary before losing its reply can supersede an earlier write.

## Further proof work

* Bound the time an incomplete frame can hold a connection, including irreparable prefixes that receive no further bytes.
* Connect the checked dispatcher and pipeline history to socket publication.
* Connect successful replay to file selection, compaction and the full restart path. Exercise real filesystem and device faults separately.
* The [election model](../specs/Consensus.antt) assumes legal voter traces and state-preserving transfers. Link the network and storage implementation to those premises. Membership remains static until an offline rebuild.
