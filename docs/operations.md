# Running and recovering a shard

Use a disposable x86-64 Linux environment with AVX2 and trusted loopback clients. The binary has no authentication, transport encryption or automatic supervision. Keep an authoritative source outside ratdis. Stopping a volatile process loses that shard. Stopping a durable one can leave the outcome of an unanswered request uncertain.

For a supervised single-owner setup, follow the [user service guide](../deploy/README.md). The [readiness probe](../deploy/probe.py) checks the actual service at a specified IPv4 address and port. Set `--storage quorum --mode cluster` for a replicated cluster owner. A successful probe covers that endpoint alone.

## Two durable owners

From the project root, after `make check`, initialize two empty **private** directories. Each command starting a server runs in the foreground, so use a separate terminal for each owner.

```sh
mkdir -m 700 shard0 shard1
bazel-bin/ratdis --port 7000 --cluster 7000 2 --dir shard0 --init
bazel-bin/ratdis --port 7001 --cluster 7000 2 --dir shard1 --init
```

Use Redis CLI in RESP2 mode. The two example keys route to different owners.

```sh
redis-cli -2 -p 7000 CLUSTER SLOTS
redis-cli -2 -c -p 7000 SET bar west
redis-cli -2 -c -p 7000 SET foo east
redis-cli -2 -p 7000 GET foo
redis-cli -2 -c -p 7000 GET foo
```

The direct GET to port 7000 returns `MOVED 12182 127.0.0.1:7001`. The cluster-aware GET follows it and returns `east`. Clients can cache the ranges. Use the same nonempty tag, for example `user:{41}:name` and `user:{41}:email`, to route two keys together. A hot tag places all its load on one owner. The protocol still operates on one key at a time.

Stop the second owner in its terminal. Port 7000 still serves `GET bar` and still redirects `GET foo`. It cannot tell whether the other owner is alive. A connection failure at 7001 means unavailable, never a cache miss. Restart the stopped process **without** `--init`.

```sh
bazel-bin/ratdis --port 7001 --cluster 7000 2 --dir shard1
redis-cli -2 -c -p 7000 GET foo
```

Expect `east` after successful replay. The [automated failure tests](../tests/test_cluster.py) also reject that journal under a different owner or shard count. The mixed recovery test starts 16 owners with one key per slot, stops two durable and two volatile owners together and reads all 12,288 unaffected slots during the outage. It then restarts the four owners and checks all 16,384 keys. The 2,048 affected durable keys return, and the 2,048 affected volatile keys are missing.

## Choosing a map

Choose 2 through 16,384 owners for a static cluster. The [Redis slot space](https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/) permits at most one distinct primary per slot. Each owner stores the complete address list and precomputes one discovery reply. Total map storage across the fleet grows quadratically with the owner count. Each `CLUSTER SLOTS` call transfers that map, up to about 1.58 MiB. Some clients open connections to many or all owners during discovery. Check file descriptor budgets, client behavior, hot tags and traffic before choosing a large count. [Benchmarks](../bench/README.md) measure small local deployments. They cannot establish throughput for thousands of machines.

Use the same base port and ordered host list on all owners. Repeat `--advertise` to append comma-separated lists if one list would exceed the operating system's [single argument limit](https://man7.org/linux/man-pages/man2/execve.2.html). For example, `--advertise 127.0.0.1,127.0.0.2 --advertise 127.0.0.3` describes three hosts. The last port must be at most 65535.

Each host must be a loopback or private IPv4 address in dotted decimal with no leading zeros. The [routing proof](../specs/Routing.antt) bounds it at 15 bytes and its formatted MOVED destination at 24 bytes. Both fit inline in one table. [Startup](../src/cluster.rt) writes each discovery row and then reuses the host's storage for the redirect. The two replies use the same port digits.

You can [move an intact standalone owner](scaling.md#moving-a-fixed-owner) to a new CPU or machine while the others continue serving. Keep the same count, index and endpoint, and fence the old writer and volume before reopening.

Up to 255 owners use the original journal and voter bytes. Larger counts require the wide signatures on all owners and voters. Earlier binaries accept only the sizes they supported originally. Changing the owner count requires a fenced offline restart. A whole-number expansion can preserve an existing local journal using the procedure below. The server does not migrate slots between live maps.

## Splitting a durable owner

Stop all writers and disable automatic restarts on the old and new maps. Keep clients fenced until the **entire** new deployment has been checked. This procedure applies to standalone journals, including a shard in a static cluster. A voter, quorum mirror, volatile process or live owner cannot supply the source.

Use `ratdis --split SOURCE OWNER COUNT CHILD0 CHILD1 [CHILD...]`. The arguments after the source path are its zero-based **old** owner and count, then one new private directory per child. All paths must be stable, locally mounted and free of symlinks. Prepare new directories with mode 0700. Check the system clock and [storage requirements](storage.md) first.

To expand one unsharded journal to three owners, run the following from the directory containing the stopped `old` state.

```sh
set -e
mkdir -m 700 child0 child1 child2
ratdis --split old 0 1 child0 child1 child2
for i in 0 1 2; do
    ratdis --cluster 7000 3 --port "$((7000 + i))" --dir "child$i" --check
done
```

For an existing cluster, run one split per old owner with the same number of children k. Multiply the old count by k, up to 16,384. List the destination directories in order starting at old owner × k. For instance, `ratdis --split old1 1 3 child3 child4 child5` supplies new owners 3 through 5 of 9. Independent sources can split in parallel into disjoint destinations. [The layout proof](scaling.md#changing-a-static-layout) explains why each child needs only one source.

The command locks the source, rejects an uncommitted tail and checks every destination before writing. It samples one clock value per source, at least the journal's recorded floor, and copies only entries still live then. Expiry timestamps stay absolute. Each child gets a compact image with a new identity and that clock floor. The command stamps the stage, compares each decoded record to the projected rows in order, syncs the file, installs it without replacing an existing journal, syncs the directory and reopens the child for another comparison. It holds only one destination at a time.

To [size the new journals](scaling.md#space-for-an-offline-split), allow up to `44 × k + min(W − 16, 303824896)` logical bytes per source of W bytes. Keep the source and any remnants from earlier attempts. Allow for per-file block rounding, directories, inodes, extended attributes, filesystem overhead and quotas. Each startup also needs space for a validated replacement alongside its old file. Allow for these copies on every volume hosting simultaneous restarts and for future writes and compactions. The split does not reserve space in advance.

**Publication is atomic per child.** A failed or interrupted run can leave complete children and an incomplete `ratdis.wal.next`. Keep them offline. Resolve any storage fault, check the untouched source and repeat the split for that source with **fresh** child directories. A retry will refuse reserved files. Never substitute `--init` for checking a missing child. After every split succeeds, start the new owners without `--init`, using the same new count, base and advertisement order everywhere. Refresh client routing and keep the old map fenced. Returning to the old journals after new writes would lose those writes.

## Availability contract

With S owners and a fixed, consistent map, let Q be the integer quotient of 16,384 divided by S and R the remainder. Each owner serves Q or Q + 1 slots. Any A reachable owners cover between A × Q + max(0, R − (S − A)) and A × Q + min(A, R) slots. There are only R longer ranges, and at most S − A can belong to unreachable owners. To get the exact total, add the lengths of the reachable rows reported by `CLUSTER SLOTS`. The fraction of useful requests served depends on traffic skew and resource limits. There is no quorum dependency across ranges. The single-copy examples here have no replica. The [replicated profile](replication.md) requires two of three independent voters per range and a reachable owner. Each reachable owner orders its operations serially. No operation spans two owners.

| Event | Client action | Operator action |
| --- | --- | --- |
| Volatile process lost | Bypass the cache or retry after restart. All prior keys on that owner can disappear. | Restart on the same port with the same map. Refill from the source of truth. |
| Durable process lost, synced volume intact | Bypass or retry after replay. Reads can see a later change whose reply was lost. | Confirm the old writer is stopped. Mount the original volume, check time and identity, then reopen without `--init`. |
| Owner unreachable to some clients | Reachable clients can continue to use it. Others must fail that cache operation or consult the authoritative store. | Restore reachability. Never start a second writer for the same range to mask a partition. |
| Full bucket or journal | Treat `-OOM` as a rejected mutation. A read or DEL observing expiry may also require a journal clock record. | Reduce load on a bucket. Automatic compaction normally starts at 512 MiB and blocks this owner. If disabled, stop and reopen with compaction enabled. |
| Write or sync error | The entire group's replies are withheld. A disconnected client may have committed. | Stop restarts and preserve the directory, including extended attributes. Inspect the device. Follow the [offline recovery procedure](storage.md#restart-and-operator-actions) before attempting to serve again. |
| Invalid header, bad checksum, wrong identity or missing journal | Owner remains unavailable. | Check the mount and flags. Keep a copy of the rejected file. Restore a trusted copy or explicitly start cold in a new empty directory and repopulate. |
| Media loss or stale backup | No single-copy recovery guarantee. | Fence the previous writer, invalidate stale data and refill from the authoritative source. A well-formed old file alone cannot identify lost writes. |
| Shared machine, power or network failure | All owners on that failure domain may be unavailable. | Restore the domain or recover each owner individually on a trusted host. |

Initialization exclusively creates a journal, so it cannot overwrite a file. Never put `--init` in a restart command. If first creation was interrupted, follow the [initialization procedure](storage.md#creating-a-standalone-journal). An active file with a truncated signature is always refused. Reopen checks the signature, identity, commit boundary and every committed record. Only an uncommitted tail may be discarded. It copies the validated prefix to a fresh file, syncs and renames it, then syncs the directory. Budget space for two full generations, growth and filesystem overhead.

Before a backup, stop the owner and take a copy of the private directory preserving ownership, mode and extended attributes, including `user.ratdis.frontier`. Test the restored copy offline with `--dir COPY --check` and the same identity options. A missing xattr invalidates the copy. Never roll a voter back to an earlier state. For lost voter media follow [group reconstruction](replication.md).

## Choosing retry and recovery policies

* Treat a received `+OK` or `:1` in durable mode as evidence of inclusion in the synced history under the [storage assumptions](design.md#restart-and-acknowledgement). Later commands, deletes and expiry still apply. Recovery time depends on reading at most 1 GiB, rebuilding the state and syncing the result. No finite elapsed time is guaranteed.
* Timeouts, disconnects and crashes can hide a successful mutation. A repeated SET can replace a newer value or extend a TTL. A repeated DEL can delete a replacement. Reconcile against the authoritative store before retrying when that matters. There are no request IDs or exactly-once retries.
* Verify wall time before reopening a durable journal. Elapsed time uses CLOCK_BOOTTIME. A new writer starts no earlier than the durable clock floor, which includes observed expirations and accepted leases. A slow replacement clock may extend unobserved leases and a fast one may expire them early. Clock synchronization and a downtime policy are still required. When the clock or volume freshness is suspect, keep the owner offline or start a new cold cache.
* To change the owner count, stop the old map, fence its ports, deploy the new consistent map with fresh state and rewarm. Refresh clients' slot maps. The journal signature identifies the count and index, not a deployment epoch. A file lock protects a single file, and cannot prevent two independent copies from serving the same range.
* By default the advertised addresses are loopback. For private hosts supply `--bind IP` and the same ordered `--advertise IP0,IP1,...` list to every owner. Maintain a stable address per range that reaches only its active owner. Keep client and voter networks separate and restrict them to trusted systems.

## Continuing through owner loss

Provision the [three-voter profile](replication.md) before a failure. Place voters on independent media and failure domains. An owner must contact a majority on every command group. After the active writer stops, a standby may elect a new term and transfer the latest accepted state. Route traffic to the new owner after a successful read barrier. Clients must reconnect and resolve unanswered writes. With fewer than two available voters the range must stay unavailable. Do not initialize replacement voters individually, serve from a stale mirror or promote a minority.

## Connection capacity

Choose `--max-clients N` per owner. The default is 128 and the accepted range
is 1 through 16,384. The owner reads its soft open-file limit at startup and
reserves 16 descriptors for standard streams, listeners, journal operations,
signals and voter links. It uses the smaller of N and that limit minus 16,
and fails to start if this leaves no client slot. Close unused inherited
descriptors in the process supervisor.

With a soft limit of 1,024 the effective maximum is 1,008. To request
4,096 sessions, provision a soft limit of at least 4,112. Excess sockets are
closed before serving requests. Use a bounded connection pool and back off
on a failed connection. If the kernel refuses an accept because file
descriptors or socket memory are exhausted, the owner removes its listener
from epoll and tries to register it again after at least 200 ms. Existing
clients, shutdown signals and quorum pulses remain eligible for service.

The idle timer defaults to 300 seconds. Set `--idle-seconds N` to change it
or use zero to disable it. Time starts at admission. Completing a command
or successfully sending bytes resets the timer. Sending more bytes of one
unfinished request cannot keep a slot indefinitely. An enabled owner checks
for idle sessions on the first turn at least one second after the previous
sweep. Budget for scheduling delays, large compactions and sync calls.

Client slots are reused from a stack. At most 32 accept attempts precede one
group. The event loop decodes both low bytes of each token, so client slot
256 cannot alias slot 0. [Admission tests](../tests/test_admission.py) cover
both identities, rapid reuse, low process limits and an active reduction of
the limit beneath the process's open descriptor count.

The [full connection check](../tests/full_connections.py) holds 16,384
sessions, checks an excess connection is refused, and replaces 4,096
sessions with unfinished writes. On [this build](evidence/3d45a7a-connections.json)
the test saw 20,480 distinct IDs and checked 65,536 replies per round,
including the four-command pipelines after replacement. The server's peak
resident set was 202,660 KiB. This run used short keys and responses with
an almost empty cache. It excludes client and kernel memory.

Size memory for the cache, the current journal group and per-connection
buffers. At 16,384 sessions, 8 KiB input and the initial 128 bytes of
output capacity per peer reserve 130 MiB. Private output retains capacity
after serving replies. Large values and deep pipelines can increase
resident memory after admission. Logical input and private output queues
together can reach 80 KiB per session, or 10 MiB at the default limit and
1,280 MiB at the maximum. Each owner keeps one encoded
slot map of at most 1.58 MiB. Isolated discovery requests, replies that
reach the output threshold and final maps of at least 16 KiB share this
map even when a client stalls. Other pipelined maps can use the private
queue. Include vector growth, allocator slack, kernel socket buffers and
a transient replacement file in capacity tests. Use [the work model](scaling.md) to check the most
heavily loaded owner.
