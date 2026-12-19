# Replication contract

The optional three-voter profile is for **crash faults on trusted or shared-secret-authenticated links**. Without `--auth-file`, the voter port runs in unauthenticated lab mode with no encryption; isolate it from all Redis clients and other deployments. With `--auth-file PATH`, every voter RPC connection performs a mutual nonce handshake and authenticates every header and payload byte with RFC 7693 BLAKE2s-256 keyed MACs (see [Shared-secret authentication](#shared-secret-authentication)). Traffic remains **unencrypted** on the wire, so confidential deployments still require WireGuard, mTLS, or another encrypted tunnel. Use separate hosts and persistent local storage for independent failure domains. Every member must have correct time. Treat a voter reset, a lost volume restored from a stale image or a second writable copy of an identity as loss of the assumptions.

## Member identity and storage

Create all three voters together with `--new-group`. Ratdis obtains a new positive 64-bit incarnation from the operating system. No initialization command accepts a caller-selected group ID. As with any random identifier, uniqueness is an assumption. Voters 0, 1 and 2 for that group agree on the shard index and total owner count. The assigned member number forms part of the file signatures and every message. Never point two membership positions at one volume. Use a separate private directory for every role.

* `ratdis.promise` holds the highest promised term. A higher promise is written to a separate file and synced, renamed into place and followed by a directory sync. A new promise leaves the previously accepted data available for transfer.
* `ratdis.replica` contains a fixed 60-byte snapshot header followed by the [owner WAL](design.md#journal-v1-layout). The header names the accepted term, generation and original snapshot length. A mandatory [committed length attribute](storage.md) protects the whole accepted prefix. Recovery refuses any cut before the boundary and discards uncommitted bytes beyond it.
* `.next` files hold interrupted replacements. The current name is authoritative. A failed storage barrier stops that process. Inspect the original media before resuming it. These files contain plaintext.

New voters start at term 0, generation 0, offset 16. A rebuilt group starts at the same term and generation with a shared recovered prefix. No voter accepts appends at term 0. Compare positions lexicographically by term, generation and complete byte length. A new generation can be shorter because it contains a compacted state.

A voter keeps one replayed table and a 1 MiB batch buffer. A complete INSTALL may reuse the table only after comparing every byte of the accepted WAL, including its signature, with the candidate. The two 60-byte metadata headers are separate. If the candidate adds up to 1 MiB, the voter checks those bytes against the table and stored clock using the APPEND validator. Equal positions or checksums alone cannot authorize reuse. A shorter or divergent candidate, a larger tail or an unsuccessful suffix check causes a full replay from an empty table. A failed positional read while comparing or loading the suffix stops the voter.

Both paths still publish a fresh inode with its own header and committed length. The voter stamps and syncs the file, renames it and syncs the directory before acknowledging the new position. If full validation rejects the candidate, including a failed scan of its staged bytes, or an append batch fails replay, the voter reloads its committed file before processing another request. A failure to reload stops the voter. This extra work affects latency on malformed input. Budget memory separately for each voter, owner and standby. The [maximum table test](../tests/full_group.py) exercises a full transfer, a missed write and two elections and reports peak resident memory. On one Linux test the peak per voter was 301,352 KiB. Leave additional room for allocator behavior and filesystem caching.

## Internal messages

One request at a time per TCP connection. Contiguous integer fields are little-endian. The count and owner index use split bytes so all original offsets remain stable. The layout is implemented in [replication.rt](../src/replication.rt) and independently encoded in [votes.py](../tests/votes.py).

| Bytes | Field |
|---|---|
| 0–7 | `RDVOTE01` for counts through 255. Larger maps use `RDVO02` and the high bytes of the shard count and owner index, in that order |
| 8–15 | Group |
| 16–19 | Low byte of shard count, low byte of owner index, voter index, operation |
| 20–27 | Promise |
| 28–35 | Accepted term |
| 36–43 | Generation |
| 44–47 | WAL byte position |
| 48–51 | APPEND byte count, INSPECT reply busy flag or FETCH reply capability |
| 52–55 | CRC32C of the append bytes, zero for an empty body |
| 56–59 | CRC32C of bytes 0–55 |

| Operation | Required behavior |
|---|---|
| INSPECT (1) | Report current promise and position. The busy flag can defer an election. |
| PREPARE (2) | Grant a strictly higher term only if eligible, advancing by at most 1,048,576 per request. Persist the promise before replying with the accepted position. |
| FETCH (3) | Return the named WAL bytes only for an exact match of the promise and position. |
| INSTALL (4) | Read a complete WAL of the specified length. Validate and durably switch to the newer position in the promised term. |
| APPEND (5) | Require exactly the installed term, generation and predecessor length. Bound the payload to 1 MiB and check its integrity. Replay it against the voter's table and refuse a skipped cell, a second cell for one key, replacement of a different unexpired key, a clock that does not advance or a record for another shard. Then append, sync data and publish the durable boundary. A refused batch changes neither the file nor the boundary. Zero bytes requests a read barrier. |
| OK (6) / REFUSED (7) | Report the durable state. Drop a refused or malformed connection. |
| PROMISE (8) / SNAPSHOT (9) | Disk headers only. |
| PROMOTE (10) | After an explicit FETCH offer on this connection, install the exact same WAL under the promised term, generation zero. The request names the old position and has no body. |

Each header uses a single 60-byte blocking receive with MSG_WAITALL. Each append body uses one receive for at most 1 MiB. A longer snapshot streams in blocks of up to 64 KiB. Partial sends or receives fail the exchange. The normal socket timeout is 600 ms per call. The transfer timeout is 120 s per call. These limits do not bound scheduling time, installation, disk access or total transfer time.

### Shared-secret authentication

Pass `--auth-file PATH` to both `--voter` and `--quorum` owners/standbys to enable RFC 7693 BLAKE2s-256 keyed MAC authentication on voter RPC links. The key never appears on the command line or in `/proc/<pid>/cmdline`.

* **Key file requirements:** regular single-link file (`nlink == 1`), owned by `geteuid()`, no group/world/special mode bits (`mode & 0o7077 == 0`, e.g., `0600` or `0400`), opened with `O_NOFOLLOW | O_NONBLOCK`, exact **32 raw bytes** (checked by metadata and EOF read). Symlinks, hard links, FIFOs, directories, wrong permissions, and wrong sizes are refused.
* **Mutual nonce handshake (per TCP connection, before any RPC header):**
  1. Owner sends 32 random bytes `c_nonce` from `getrandom`.
  2. Voter generates 32 random bytes `s_nonce` from `getrandom`.
  3. Both derive `session_key = BLAKE2s-256(master_key, 0x01 || id_tag[0..19] || c_nonce || s_nonce)`, binding the master key, protocol magic, shard count, owner index, group incarnation, member index, and both nonces.
  4. Voter sends `s_nonce || BLAKE2s-256(session_key, [0x02, 0x02] || c_nonce || s_nonce)` (64 bytes). Owner verifies the proof in constant time before sending any RPC.
* **Per-frame MACs (strictly sequenced, direction-separated):**
  * `dir` is `1` for owner→voter and `2` for voter→owner.
  * Every 60-byte header is followed by a 32-byte tag (92 bytes on the wire): `BLAKE2s-256(session_key, [dir, 0x10] || seq_le64 || header[0..60])`, with `seq` starting at `0` and strictly incrementing per direction (refused at `u64::MAX`).
  * Every non-empty body (`APPEND` with `size > 0`, `INSTALL`, `FETCH`) is followed by a 32-byte streaming tag: `BLAKE2s-256(session_key, [dir, 0x20] || seq_le64 || header[0..60] || body[0..N])`, using the same `seq` as its header.
  * Tags are verified in constant time across all 32 bytes before parsing the header, checking CRC32C, advancing `promise`, or modifying `ratdis.replica` / `ratdis.mirror`. Any failure closes the connection immediately.
* **Unauthenticated lab mode:** omitting `--auth-file` preserves the legacy 60-byte wire format for backward compatibility with existing tests and upgrade fixtures. Never omit `--auth-file` on untrusted or shared networks.
* **On-disk format unchanged:** `ratdis.promise` and `ratdis.replica` stay plaintext 60-byte-header files compatible with `--new-group` and `--rebuild-group`.
* **Residual limitations:** this mode does not encrypt payloads or metadata (use WireGuard/mTLS for confidentiality). A network attacker can still consume up to the 16-slot voter TCP connection limit with slow/idle unauthenticated sockets until their 600 ms read timeout expires. A compromised host with the key file can impersonate any member holding that key.

Before sending APPEND, the owner can poll up to three more times with a
zero timeout. It admits only new client tokens, up to 64 events in all.
Even a group of read-only requests can share one confirmation round.
A lone reader can incur one extra poll.
Each group still waits for two fresh confirmations before publishing
replies. No later group can reuse them.

### Installing at the selected source

During an election the owner fetches the complete parent from the member
selected by the PREPARE round. It validates the WAL before asking any
member to install it. For a WAL longer than the 16-byte signature, a
successful FETCH reply can set bytes 48–51 to the value 10. Only the
source that sent this offer may receive PROMOTE. This avoids sending
the complete WAL back to its source. The other voters receive ordinary INSTALL messages.
An older voter returns zero in this field, and any unrecognized capability
falls back to ordinary INSTALL so future voters can negotiate new offers.
A new owner still rejects a promotion offer for a signature-only image, a
stale or equal-term parent, a WAL beyond 1 GiB, or a nonzero payload
checksum in the FETCH reply.
An older owner ignores the offer and sends INSTALL as usual.

The [owner's FETCH contract](../specs/Acquire.antt) requires the original
grant set and its highest choice. The selected link must match the
configured group, map size, owner and winning member. The [implementation](../src/acquire.rt)
sends that exact term and parent, receives the reply under the control
timeout, and only then extends the receive timeout for data. A successful
result includes a complete stream of the selected length to the new
mirror. On the wire, the [combined transfer contract](../specs/Ship.antt)
pairs outbound FETCH and INSTALL headers with their page streams (reading
past the 60-byte voter header on FETCH and from byte 0 on the owner's
mirror on INSTALL) and requires the matching acknowledgement before
INSTALL reports success. It assumes correct association between a
descriptor and its endpoint, an immutable source file, and a faithful
byte stream between sender and receiver.
The [election tests](../tests/test_acquire.py) leave two older voters
online while the newest source disconnects. A bad response or short
body stops the election even though a different majority is available,
while an unrecognized capability falls back to ordinary INSTALL.

An offer expires after the next command on that same connection. The
source must still hold the same promise and the exact parent. A change
of promise, acceptance of a different position, or reconnect invalidates
the offer. The voter creates a new snapshot header, copies its accepted
WAL to the new inode and verifies every full and partial page by readback.
It keeps the existing table and clock. Only after the same frontier,
file and directory barriers as INSTALL can it acknowledge the new term.
A lost acknowledgement leaves that acceptance durable. The owner still
needs confirmations for the new position from at least two voters.
Compaction and reconnect never use this exchange. A failed local copy or
publication stops the voter and attempts to leave the storage failure
marker. Follow the [offline recovery procedure](storage.md) after
checking the device.

### Streaming a full snapshot

The four FETCH and INSTALL paths share [one Rattle loop](../src/transport.rt).
A voter starts after the 60-byte metadata header. An owner starts at byte
zero. Both include the WAL signature. Senders use positional reads. Receivers
append to a new private file. No operation retries a partial page or fills
the remainder with old buffer contents.

For a transfer of `n` bytes, the loop issues at most
`2 × ceil(n / 65,536)` data calls per endpoint. The 1 GiB limit gives
32,768 calls. This excludes control messages, timeouts, validation,
publication and any separate connection attempt. Wall time also depends
on the devices and peers. A timeout applies to one socket operation.

[Relay.Page](../specs/Relay.antt) pairs a full read with the exact bytes
sent or written. `Moving` requires that same provenance even for a
second call that fails. `Relayed` concatenates each complete page in order
on success. `source` proves the sent payload equals the specified file
prefix when positional reads agree with one immutable image. The two
endpoints assume an ordered, unmodified TCP stream and exclusive append
access to the receiving file. The [transfer tests](../tests/test_transport.py)
exercise truncation on either side of a page boundary and disk failures
after a full page.

## Evidence boundary

[Consensus.antt](../specs/Consensus.antt) proves safety implications for legal voter traces, one ordered command stream per term and state-preserving transfer of the maximum accepted parent from a granted majority. [Consensus guards](../src/consensus.rt) have contracts for the decisions used at run time. The [wire proof](../specs/Wire.antt) connects the parser and emitter to all fields in the byte layout. The [transfer contracts](../specs/Transfer.antt) use the actual fixed-size receives and sends on the supplied descriptors. The trace is a model. The implementation must preserve its assumptions through file system calls, message processing, crashes and ordered delivery. A checksum cannot authenticate a peer. An isolated old owner must obtain a fresh majority for every new read as well as every mutation.

[VoterStep.obeys](../specs/VoterStep.antt) derives a legal consensus step
from the postcondition of the live request handler. It includes requests
that change a durable vote and then lose the response. `recorded` assembles
three histories from term zero into a legal trace, including a rebuilt
group with a nonempty initial WAL. The label for the attempt that raised
a promise is a proof variable. It is absent from the wire.

The voter loop carries identity, ballot and WAL bounds, the size of its
batch buffer and the table invariant from verified open across normal
returns. For INSTALL, the [publication proof](../specs/VoteInstall.antt)
requires the frontier, file sync, rename and directory sync before the
sender can try an OK. These results leave obligations at the boundaries.
In particular, a crash can interrupt a request before it returns. A
recovered voter must match its prior stable fields or an authorized
change, and an election must associate each reply with the right attempt,
member and parent. The tests exercise failures at these boundaries.

### Relating received grants to a ballot

[Origin](../specs/Origin.antt) finds a handler event in the ordered voter
history and recovers the payload from its final send. A PREPARE response
requires a saved promise followed by a full send. The returned position
must be the one the voter held when raising that promise.

[GrantLink](../specs/GrantLink.antt) starts with `election::poll`'s two
intermediate log boundaries, the final log and the actual three socket
options. Each counted OK must come from a successful PREPARE on the
addressed member in that attempt. The transport premise identifies the
issuing event and the received bytes with its final send. The proof
decodes those bytes, locates the corresponding trace cell and derives
`Election.Observed`. It uses the selector's result to prove that the parent
is the highest granted position. Two successful rounds at the same term
in those histories must carry the same attempt label.

This argument requires complete per-voter histories including every
published grant, bounded wire fields and correctly associated requests
and responses. It does not authenticate a TCP connection or assign a
globally unique network ID to an attempt. Use an authenticated channel
between hosts and one distinct attempt label per campaign in the model.

### Relating APPEND acknowledgements to a published position

[AppendLink](../specs/AppendLink.antt) follows the three socket offers and
their reads at the authorization boundary before client sends. A missing
socket or a failed offer cannot contribute a vote. For each counted OK
the transport must associate that socket, request and payload with a
completed APPEND on the addressed voter and deliver that handler's final
response. This includes empty batches used to fence reads.

Given those associations, `checked` derives successful replay of the exact
batch and the required persistence operations. `from_receipt` identifies
the accepted position in the ordered voter history. `committed` combines
the three checks with the sender's quorum test to prove that a majority
published the advanced position in those histories.

[ConfirmedTurn.released](../specs/ConfirmedTurn.antt) starts from a
successful replicated `net::turn`. It selects that turn's authorization
boundary and derives both the published position and the exact send
request for every queued client reply. The reply at index k occupies
system call k after that boundary. A send request can still return a short
count or an error, so the cursor proof handles its outcome separately.

The position consists of a term, generation and byte offset. The proof
requires complete histories and correct transport associations as above.
Preserving the contents of an entire prefix across elections additionally
requires a correct transfer from the selected parent. A crash before
the handler returns still requires recovery of the stable state.

## Starting a three-voter shard

Use one terminal per process. This example puts all three voters on the same machine to exercise the protocol. To tolerate loss of a host, place voters on separate hosts with independent local durable storage and authenticated connectivity. One private endpoint must always lead to the same voter, including after restart.

```sh
mkdir -m 700 v0 v1 v2 owner standby
group=$(ratdis --new-group 0 1 v0 v1 v2)
printf '%s\n' "$group"
ratdis --voter "$group" 0 0 1 --dir v0 --port 7400
ratdis --voter "$group" 1 0 1 --dir v1 --port 7401
ratdis --voter "$group" 2 0 1 --dir v2 --port 7402
```

The voter arguments give the group, voter index, shard index and number of shards. Record the printed ID and set `group` in each terminal. Voters always require existing, matching files. Move each directory with attributes intact to its host once before starting it. Do not leave usable copies of initial or old images. The owner connects to these endpoints in index order.

```sh
ratdis --dir owner --port 6380 --quorum "$group" 127.0.0.1:7400 127.0.0.1:7401 127.0.0.1:7402
ratdis --dir standby --port 6380 --quorum "$group" 127.0.0.1:7400 127.0.0.1:7401 127.0.0.1:7402 --standby
```

The proposer uses the promises of reachable idle voters. For each pair, the first possible term is one above its larger promise, provided both jumps fit the per-message limit. It chooses the greatest of the feasible pair proposals. A lone outlier cannot strand an eligible pair. When no pair overlaps, a round can advance lagging promises by at most 1,048,576 toward the highest one. All responses from that round are discarded. A new election needs fresh grants. This permits recovery from arbitrarily large gaps below term exhaustion, potentially over many rounds. A voter at the maximum unsigned 64-bit promise has no successor.

Use the second command only for a waiting contender. It retries an election if fewer than two voters are eligible. A recent confirmation can suppress an election for three seconds. An active owner contacts voters on each group and at least attempts a heartbeat on an idle 400 ms timeout. Losing a majority terminates the owner. A supervisor should restart a stopped contender. If a paused owner still holds the same port, a new process cannot bind it until it is released. For different hosts use a stable client endpoint with external health routing. Ratdis never moves an IP address.

The owner has a disposable `ratdis.mirror` file. Every election recovers from an actual majority. Only their persistent storage provides durability. After a voter returns, the serving owner periodically attempts to bring it up to date. A voter already at the target needs no transfer. For a shorter log, the owner can use a single APPEND if the voter reports exactly the last position that link confirmed, the term and generation match, and the missing suffix is at most 1 MiB. A changed generation, unconfirmed intermediate position or larger gap requires a full INSTALL. The returning voter checks the same record transitions and commits the same two barriers as an ordinary append. The owner needs an exact confirmation before reusing the link. A short read, partial exchange or lost reply retires the stream and forces a fresh inspection.

This optimization relies on the same one-stream-per-term and no-rollback assumptions as normal replication. The term and generation identify an immutable sequence of WAL bytes, and a confirmed length identifies its exact prefix. This follows the general [partial resynchronization principle](https://redis.io/docs/latest/manual/replication/) and uses a [predecessor check](https://web.stanford.edu/~ouster/cgi-bin/papers/raft-extended.pdf). It uses Ratdis's private voter protocol. The [replay argument](../specs/Resume.antt) also assumes positional reads return the specified range of a stable file. A stalled disk, initial recovery, replacement or repair can delay a whole shard. There is no real-time availability guarantee.

For a cluster, start one separate group per range, using the same shard index and count on all its voters. Pass the usual `--cluster BASE COUNT` to each owner. Use `--advertise IP,IP,...` in the same slot order everywhere. If one group is fenced, the other groups still serve their own ranges.

### Long transfers and standby elections

The three-second busy flag suppresses elections only while voters have
recent contact. It grants no serving authority. During a long FETCH, the two other
voters can become idle while the owner is still receiving the selected
WAL. They can then grant a standby a higher term. Snapshot creation,
serial installation and a blocking repair of one missing voter can also
delay heartbeats to a majority. A preempted owner can lose its next
majority and stop. Repeated preemption can prevent progress.

The [delayed FETCH test](../tests/test_quorum.py) holds a real transfer
across this interval. The standby installs a higher term and accepts a
write. The original source refuses the old PROMOTE request, the earlier
candidate exits, and a fresh election after restarting all three voters
recovers the new write.

Budget for the longest interval without majority contact. At 1 Gbit/s
a single 512 MiB transfer takes at least 4.29 s before TCP overhead,
validation and disk stalls. Even a 128 MiB transfer takes 3 s at about
43 MiB/s. A maximum-size local snapshot alone needs about 97 MiB/s to
write within 3 s, before allowing time for encoding and sync. The per-call
socket timeout gives no bound on these intervals.

Measure recovery with the real live set, links, storage and standby.
Leave margin for competing I/O and flush latency. Lower
`--compact-at-mib` when long overwrite histories dominate. A large
live table can still produce large snapshots, so split the shard if
necessary. For planned recovery with very long transfers, stop competing
standbys while the selected owner installs, keep prior writers fenced
and restore standby coverage after verifying healthy majority reads
and writes. Every serving owner still needs the ordinary majority.

## Permanent voter loss

A blank disk cannot grant under the original group. Use an offline group replacement after permanent loss, term exhaustion or when bounded catch-up would take too long. Keep the two intact members serving while planning downtime. Stop every owner and standby and fence the old network endpoints. Stop both surviving voters. Record the group ID and member numbers. If a survivor needs suffix repair or has a failure marker, follow the [storage procedure](storage.md) on the original host first.

Move the two surviving directories to the same maintenance host with exclusive custody, file modes and extended attributes intact. In the following example members 0 and 2 of a single-shard deployment survived. Allocate room for three new replicas in empty private directories.

```sh
mkdir -m 700 replacement0 replacement1 replacement2
replacement=$(ratdis --rebuild-group "$group" 0 1 0 v0 2 v2 replacement0 replacement1 replacement2)
printf '%s\n' "$replacement"
```

The command locks both original directories and all three destinations.
It checks the identities and committed prefixes, then selects the greatest
accepted term, generation and length. A later unacknowledged operation can
survive. Two survivors at the same position must agree byte for byte. The
command refuses divergent images before retiring either member.

### Retiring a pair and resuming a rebuild

Keep clients and former owners fenced until the replacement is ready.
Keep all five directories, their extended attributes and their original
member order. Do not copy a voter to produce another voting identity.

1. Both old members record the other member in `ratdis.retired`. A zero
   successor reserves the pair. Each file is staged, synced, renamed and
   followed by a directory sync. Both members now refuse service.
2. Each replacement gets the same recovered WAL, a new header and a
   synced initial promise named `ratdis.seed`. It cannot vote yet. Ratdis
   verifies each copied page by reading it back.
3. The two originals record the same positive, randomly chosen group ID.
   Any nonzero decision fixes the group for all subsequent retries.
4. Each activation reads both exact decisions and its own initial promise
   and syncs the three directories. It renames the seed to `ratdis.promise`
   with `RENAME_NOREPLACE`, then syncs the destination directory. A retry
   leaves every activated member's existing promise and log intact.

After an interruption, first rerun the **same command** with all five
directories. This also recovers the group ID after a lost stdout response.
If a copy stopped before a successor was recorded, use the same source
pair and three fresh, private, empty destinations. A partial set of
unactivated seeds cannot serve. After either decision names a successor,
only the three matching replacement members can finish that rebuild.
Do not delete or edit markers or repurpose partially activated voters.
An unreadable, corrupt or legacy empty retirement marker blocks automatic
rebuild. Preserve the media and resolve the history offline. A second
loss of durable members can put recovery outside the fault budget.

Verify each replacement with `--check`, update all endpoints and owner
configurations together, then start voters and owners. Keep old voters
offline. The retirement format uses a checksummed 60-byte record bound
to the original identity, operation 11, the successor ID in the promise
field and the other member index in the term field. Generation is zero
and length is 16. This record stays on disk.

[Rebuild](../specs/Rebuild.antt) checks the selection rules and publication
calls. It proves that two successful approvals must name one successor
if storage retains each nonzero decision. [Survivors](../specs/Survivors.antt)
relates the ID to the read bytes and proves the highest final survivor
covers all published positions, even in the same term. Preserving the
logical edit history also requires the consensus model's single stream
per term and state-preserving transfers between terms. Correct path
resolution, exclusive storage, truthful reads, successful syncs and intact
member identities remain assumptions. The [rebuild tests](../tests/test_rebuild.py)
exercise intersecting pairs, interrupted activations and read and write errors.

## Measuring election and rejoin

Run the [recovery benchmark](../bench/recovery.py) on isolated Linux
loopback with local, xattr-capable scratch space in `TMPDIR`. Build both
executables with the checked configuration and record the revisions,
compiler, filesystem and hardware alongside the emitted binary hashes.

```sh
python3 bench/recovery.py bazel-bin/ratdis --baseline ../old/bazel-bin/ratdis --mib 32 --trials 5 --rejoin
```

The benchmark seeds all three voters with the same WAL of 4 KiB overwrites
and restarts them before timing. This separates history length from live
table size. Each timed interval runs from owner launch through the first
successful PING, with a 1 ms retry interval. It includes the election, WAL
transfer and durable installation. The benchmark also reports process CPU
seconds for the owner and the sum across voters, plus Linux main-thread
nanoseconds when available. After the timer stops, the harness checks the
owner mirror and all three installed WALs against the original digest, each
snapshot header, each committed frontier and the recovered value. Setup,
voter startup, verification and teardown are outside the timer.

Use `--scratch DIR` to select a filesystem. Pair order alternates. For three
builds, add `--previous PATH --trials 6` to the command above. Each order
runs once per six trials. The summary gives median times for each binary,
the median of each reference time divided by its paired candidate time,
and the number of trials the candidate won against each reference.

With `--rejoin`, each trial also stops one voter, writes a 4 KiB record and
restarts that voter. The check compares the full recovered WAL to the
owner mirror, checks the committed end and uses the immutable snapshot
length to distinguish APPEND from INSTALL. The periodic repair delay is
outside the election measurement.

### Checked 16 MiB election trials

[Raw measurements](../bench/results/2ad3fe7-recovery.jsonl) cover all six
orders of three optimized, proof-checked builds. One owner and three
voters shared Linux 7.0.14-8-pve, an i5-12600H with CPUs 13 and 14
available, loopback and one ext4 filesystem. The harness used Python
3.13.5 and the builds used [pinned Rattle](build.md) with whole-program
O3. The input contained 4,096 overwrites of one key plus the 16-byte
signature. Each row gives the median of six runs. CPU columns use
Linux scheduler time of the owner main thread and the sum across the
three voter main threads, in milliseconds.

| Revision and proof build | Election ms | Min–max ms | Owner CPU ms | Voters CPU ms | Rejoin after one 4 KiB write |
|---|---:|---:|---:|---:|---|
| [5c3a836](https://github.com/mikolalysenko/ratdis/actions/runs/50496748240) | 1,308.43 | 763.76–2,033.95 | 155.47 | 439.87 | Full INSTALL |
| [50e1908](https://github.com/mikolalysenko/ratdis/actions/runs/50502926846) | 185.49 | 171.15–751.59 | 30.33 | 48.38 | APPEND |
| [2ad3fe7](https://github.com/mikolalysenko/ratdis/actions/runs/50507015593) | 167.92 | 163.37–626.67 | 26.37 | 45.14 | APPEND |

The candidate won all six pairs against 5c3a836 and five against
50e1908. Median paired speedups were 7.18× and 1.13× respectively.
Each rejoin took the indicated path in all six runs. These are
whole-build comparisons. The candidate can save one 16,777,232-byte
return transfer with PROMOTE. Other changes also affect timing.

The host was shared and elapsed times varied considerably. All measured
elections finished within three seconds here. These warm, single-key,
loopback trials do not estimate failover time with a large live table,
cold media, remote voters or concurrent contenders. Test those
[long-transfer conditions](#long-transfers-and-standby-elections)
separately.

```sh
python3 -B bench/recovery.py ./ratdis-2ad3fe7 --baseline ./ratdis-5c3a836 \
  --previous ./ratdis-50e1908 --scratch /path/to/ext4 --mib 16 --trials 6 --rejoin
```
