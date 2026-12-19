# Ratdis interface and fault model

This is the contract to build against. [Proof and test obligations](properties.md) track evidence separately. The [runbook](operations.md) covers initialization, owner loss and recovery. The goal is a cache in front of an authoritative store. An application must tolerate a cold cache. The optional durable mode gives a stronger restart contract for the same single-key operations.

## Interface first

```text
ratdis [--bind IP] [--port PORT] [--idle-seconds N] [--max-clients N]
       [--cluster BASE COUNT] [--advertise IP,IP,...]
       [--dir DIRECTORY [--init | --init-only | --check | --recover] [--compact-at-mib N]]
       [--quorum GROUP ENDPOINT0 ENDPOINT1 ENDPOINT2 [--standby]]
```

* Default to IPv4 loopback, port 6380. Private IPv4 binds require network isolation. Serve binary [RESP2 and RESP3](https://redis.io/docs/latest/develop/reference/protocol-spec/) over persistent TCP. One process owns one shard. Allow only trusted clients. The [replication contract](replication.md) defines voter commands and endpoint ordering.
* With no directory, start empty. With `--dir`, require an existing private directory on a local filesystem. Use `--init` once to create `ratdis.wal` exclusively. Omit it on restart to require an existing journal. Lock, recover and sync the file before accepting clients. Give every shard its own directory.
* `--cluster 7000 4` assigns equal ranges to ports 7000 through 7003. Run four processes, each with its own `--port`. The count can be any integer from 2 through 16,384. Reject invalid options, an overflowing port range or a port outside that range.
* There is one database. No inline commands, transactions, background replication, eviction of live keys, or non-string data types.

### Wire behavior

Accept arrays of 1–7 non-null bulk strings. Use canonical, unsigned decimal lengths and exact CRLF delimiters. Match command and option names case-insensitively in ASCII. Empty keys, empty values, embedded NULs and CRLF in payloads are valid. Requests can span reads. Replies to pipelined commands preserve order.

| Request | Success | Other result |
| --- | --- | --- |
| `PING` or `PING message` | `+PONG` or bulk echo | Wrong arity gives an error |
| `GET key` | Bulk string | Missing or expired gives `$-1` in RESP2 and `_` in RESP3 |
| `SET key value [NX \| XX] [GET] [EX seconds \| PX milliseconds \| KEEPTTL]` | `+OK` or the prior value with GET | A failed predicate returns null or the prior value with GET. Invalid TTL, syntax or capacity gives an error without changing the binding. |
| `GETDEL key` | Remove and return the old bulk string | Same null as GET when absent or expired |
| `DEL key` or `UNLINK key` | `:1` when a live key was removed | `:0` when absent or expired |
| `EXISTS key` | `:1` when live | `:0` when absent or expired |
| `TYPE key` | `+string` | `+none` when absent or expired |
| `STRLEN key` | Integer byte count | `:0` when absent or expired |
| `TTL key` or `PTTL key` | Remaining seconds or milliseconds | `:-1` when persistent, `:-2` when absent or expired |
| `EXPIRETIME key` or `PEXPIRETIME key` | Unix deadline in seconds or milliseconds | Same sentinels as TTL |
| `CLUSTER SLOTS` | Static range and primary endpoint per shard | Disabled on a standalone server |

[SET](https://redis.io/docs/latest/commands/set/) accepts the options above in any order within the frame limit. NX requires absence, XX requires a live key and KEEPTTL preserves a live key’s exact deadline. With GET, both a successful write and a failed predicate return the pre-operation string or null. A missing key created with KEEPTTL has no expiry. Conflicting conditions or expiry units are syntax errors. If a unit repeats, the last duration wins. An expiry observation can require a journal clock record even if a predicate fails. A full journal may prevent the observation. No old value is returned on a capacity or commit failure.

Command and option keywords must match in full. In particular Ratdis rejects an option containing a NUL even when Redis 8.12.2 would recognize the prefix. NUL bytes in keys and values retain their usual binary meaning. Unsupported SET conditions and absolute deadline options are outside this subset.

The four time queries follow [Redis 8.12.2 rounding](https://github.com/redis/redis/blob/8.12.2/src/expire.c#L805-L844). Seconds round to the nearest second with ties up. A live key can have a TTL of zero. The P variants keep the exact milliseconds at the sampled logical time. Expiry observations use the same durable clock rule as GET.

[GETDEL](https://redis.io/docs/latest/commands/getdel/) returns the pre-deletion bytes only after any required commit succeeds. A lost reply can still mean the deletion happened. DEL, EXISTS and [UNLINK](https://redis.io/docs/latest/commands/unlink/) accept one key here. Reclaiming a bounded string is synchronous. There is no background freeing thread.

For example, sending `*2\r\n$3\r\nGET\r\n$1\r\nk\r\n` after setting `k` to the empty value returns `$0\r\n\r\n`. A miss returns `$-1\r\n` in the initial protocol.

### Connection setup

* Start each connection in RESP2. [HELLO](https://redis.io/docs/latest/commands/hello/) returns server metadata with the actual Ratdis version. `HELLO 3` selects a RESP3 map and native nulls, and `HELLO 2` restores arrays and null bulk strings. An optional `SETNAME name` follows the protocol number. A failed negotiation leaves the protocol unchanged. The selected mode takes effect inside the current pipeline.
* Support `ECHO message`, `SELECT 0`, `CLIENT ID`, `CLIENT GETNAME`, `CLIENT SETNAME name` and [CLIENT SETINFO](https://redis.io/docs/latest/commands/client-setinfo/) for library name and version. Names use printable ASCII without spaces. Metadata and connection IDs are local to one process. Authentication is disabled.
* [COMMAND](https://redis.io/docs/latest/commands/command/), `COMMAND COUNT` and `COMMAND INFO` describe the supported top-level commands. The table declares one key for each data command. It advertises the supported arities and key flags for this subset. It omits optional flags and subcommand descriptions. `CLUSTER KEYSLOT key` computes the Redis slot.
* [INFO](https://redis.io/docs/latest/commands/info/) accepts one optional section, including SERVER, PERSISTENCE, REPLICATION and CLUSTER. The version is Ratdis's version. WAL bytes reflect the last completed local sync. `CLUSTER INFO` reports the static assignment at the responding owner. `cluster_state:ok` means this owner has a valid map with all slots assigned. Probe each owner independently to determine reachability.
* `QUIT` acknowledges and closes. A refused `MULTI` or `WATCH` also closes, discarding the rest of the stream. Use nontransactional pipelines. A client must not emulate atomic operations by retrying individual commands.

Reject malformed lengths, bad framing and frames outside parser limits with a protocol error and close that connection. Drop a partial frame on EOF. Apart from the terminal cases above, keep a connection usable after a well-framed unsupported command, a bad argument, a redirect or a capacity error. Finish all earlier valid commands in either case. A client that disconnects after sending a complete request must allow for its execution.

## State and resource limits

Each command runs to completion against the shard's single state owner. A read observes the most recent preceding successful write for that exact byte key unless deleted or expired. Use [Linux CLOCK_BOOTTIME](https://man7.org/linux/man-pages/man2/clock_gettime.2.html) for elapsed time including suspend. Anchor at startup to the greater of Unix milliseconds and the recovered clock floor. Startup rejects a missing or invalid clock reading. During service, a failed sample or a decrease in boot milliseconds since the previous sample stops the process before it takes further work. Readings at the same millisecond are valid. Time saturates at the signed millisecond limit, where only persistent writes are possible. A key with a deadline is live strictly before the deadline. Accept canonical positive decimal TTLs of at most 19 digits with checked unit conversion and addition into the signed 64-bit Unix millisecond range. A plain SET removes the old TTL.

| Limit per shard | Value | Consequence |
| --- | ---: | --- |
| Clients | 128 by default, up to 16,384 | Close excess connections. Reserve 16 descriptors from the process soft limit. |
| Buffered request bytes per client | 8,192 | Never allocate from a declared wire length |
| Key / value bytes | 512 / 4,096 | Larger items are outside the interface |
| Buckets × ways | 4,096 × 16 | At most 65,536 records and 288 MiB of logical key/value bytes |
| Output per client | 64 KiB plus one bounded reply | Pause input until queued output drains. A large slot map uses one shared immutable suffix |
| Journal | 1 GiB | Reject mutations that would exceed the limit |

Use fixed-size buckets and full-key equality. Hashes only select candidates. Overwrite an existing key before considering a free or expired position. If every position in that bucket holds another live key, reply `-OOM`, even if other buckets have space. This trades occupancy for bounded work and protects previously acknowledged entries. A slow reader cannot create an unbounded reply queue. Bounds on payload exclude allocator slack, socket buffers, stacks, code and runtime overhead.

## Restart and acknowledgement

1. Validate framing, arguments, ownership and capacity before deciding a mutation. Represent mutations as position replacements or clears. Record the position so replay never chooses victims based on a later clock.
2. In durable mode, append versioned, length-bounded records with order information, absolute expiry, a protected header and a payload checksum. Group up to 64 ready sockets. When a write is pending or the owner needs quorum confirmation, collect up to three additional zero-timeout epoll results and skip every already scheduled token. Each peer gets one input batch and the group shares one clock sample. Process those batches serially. Later batches in the group may read earlier staged writes, but no socket receives a reply during this phase.
3. Issue one append and data sync, then publish and sync the [committed length](storage.md) for a nonempty group. Finish both syncs before releasing **any** replies that can observe those mutations. Sync the parent directory on creation as well. A write or sync failure halts service without acknowledging the batch. A client timeout is ambiguous, since a synced command may have lost its reply.
4. Replay in order under an exclusive file lock before serving. Require all bytes up to the committed end, ignore any uncommitted tail and sync a fresh generation. An ordinary standalone restart already due to compact writes the filtered image directly and replays it for comparison before publication. Refuse detected corruption, gaps, invalid sizes, invalid deadlines, keys routed to another owner, incompatible shard identity and unsupported versions. Preserve the file on detected corruption. Never renew a TTL on replay.

The crash model assumes one writer, intact synced bytes and metadata, a possibly torn later append, and a filesystem and device that honor [Linux sync semantics](https://man7.org/linux/man-pages/man2/fsync.2.html). Expiry across restarts assumes a trustworthy wall clock. Checksums detect accidental damage with limited coverage. The boundary detects a missing suffix unless its metadata was also rolled back. Checksums cannot authenticate hostile edits or repair lost media. Compaction normally starts at 512 MiB. Zero disables it. At the cap writes or clock advances without space return an error. Reopening with compaction enabled can recover space.

Durable TTL changes and newly observed expirations advance the clock floor in the same ordered journal. A group adds at most one 28-byte time record. A miss after expiry cannot be published before that observation is durable. On failover the floor follows the selected prefix, including across compaction. A wall clock behind this floor starts there and continues advancing. Unobserved deadlines and time spent offline still require trustworthy UTC on every host. A badly skewed clock can expire entries early or late. Avoid using this cache as the authority for security deadlines.

## Availability and routing

Use [Redis hash slots](https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/). Find the first opening brace and then the first closing brace after it. Hash the bytes between those braces if nonempty. Otherwise hash the whole key, even if a later tag is nonempty. Compute CRC16/XMODEM modulo 16,384. For S owners, the index of slot x is `floor(x × S / 16384)`. This is [multiply-and-shift range reduction](https://lemire.me/blog/2016/06/27/a-fast-alternative-to-the-modulo-reduction/) on 14 bits. The [inverse map](../specs/Partition.antt) starts row i at `ceil(i × 16384 / S)`. The last slot in each row precedes the next start. With three owners the ranges are 0–5,461, 5,462–10,922 and 10,923–16,383. Power-of-two deployments retain every slot assignment and their existing storage and voter identities.

A request to the wrong shard gets `-MOVED slot 127.0.0.1:port` without executing there. Clients can cache the static map. There is no proxy hop. Replicated owners also contact their voters. Private clusters advertise their configured address for each owner.

| Assumption or failure | What stays available | Recovery and guarantees |
| --- | --- | --- |
| All assigned owners up, identical map | Every slot | Per-key ordering on its single owner. No cross-shard ordering. |
| A reader stalls or sends bad frames | Other connections with free capacity | Backpressure or disconnect only that peer. Resource exhaustion can still deny new clients. |
| Volatile owner crashes | Reachable owners' slots | Restart empty. The application refills from its source of truth. |
| Durable owner crashes, volume intact | Other owners while it replays | Restart the same owner on the same volume. The recovered prefix includes every acknowledged mutation. Later valid mutations may also survive. |
| Client cannot reach an owner | Only slots whose owners it reaches | Retry that owner or bypass the cache. Never treat a timeout as a miss or let another shard accept the write. |
| Disk sync fails, checksum fails, or storage is lost | Unaffected owners | Stop the affected shard. Repair or restore from a trusted copy, or explicitly abandon the cache. A single disk cannot guarantee survival of media loss. |
| Owners disagree on the map or two writers claim a slot | No consistency guarantee for those slots | Fence the old deployment. Change membership offline and repopulate. |

For replicas, see [three-voter elections and recovery](replication.md). Each owner has an independent fixed group. Reads and writes need a fresh majority. A minority stops serving its shard. A hot key still uses one owner. The shard map changes offline and there is no atomic operation spanning shards.

## Journal v1 layout

The v1 record format supports two versions of the 16-byte journal signature. For 1 through 255 owners the first eight bytes remain `RATDIS01`. For 256 through 16,384 owners the first six bytes are `RATD02`, followed by the high byte of the count and the high byte of the zero-based owner index. Both layouts use bytes 8 and 9 for the low bytes of count and index, bytes 10 and 11 for ways and log₂(bucket count), and bytes 12–15 for a CRC32C over the first 12 bytes. A standalone owner uses (1, 0). Each following record has a 28-byte header and two variable-length byte strings. Contiguous integer fields use little-endian order.

| Offset | Size | Meaning |
| ---: | ---: | --- |
| 0 | 4 | Record's absolute byte offset in the file |
| 4 | 4 | Bucket number × 16 + position, or 65,536 for a time observation |
| 8 | 8 | Deadline in Unix ms. Zero clears a slot, UINT64_MAX removes expiry. |
| 16 | 2 | Key length K |
| 18 | 2 | Value length V, zero for DEL |
| 20 | 4 | CRC32C of the K + V payload bytes |
| 24 | 4 | CRC32C of header bytes 0–23 |
| 28 | K + V | Exact key then value |

Replay rejects replacing a persistent key with a different key in the same cell. After the first time record, a leased key also retains its cell until the recorded floor reaches its deadline. Earlier [writers](https://github.com/mikolalysenko/ratdis/tree/4f6441a) could reuse expired leases without writing a clock. A finite lease in a prefix with no time record therefore remains eligible for replacement. [Compatibility tests](../tests/test_recovery.py) include bytes written by that version. The reader checks the final table for duplicate keys. This format cannot identify every impossible intermediate state.

Only explicit initialization creates the file and writes a signature. A missing file or a short signature, including a zero-length file, stops a restart. Check the mount before attempting repair. Time observations have no key or value, carry a strictly increasing positive signed-range millisecond deadline, and use the same checksums. Every record must end within the committed length. CRC32C is the reflected Castagnoli variant with all-one initialization and final inversion. The journal contains plaintext keys and values, including old, expired and deleted values. Protect the directory and backups accordingly.
