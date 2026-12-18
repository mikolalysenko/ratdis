# Running and recovering a shard

Use a disposable x86-64 Linux environment with AVX2 and trusted loopback clients. The binary has no authentication, transport encryption or automatic supervision. Keep an authoritative source outside ratdis. Stopping a volatile process loses that shard. Stopping a durable one can leave the outcome of an unanswered request uncertain.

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

Expect `east` after successful replay. The [automated failure tests](../tests/test_cluster.py) also reject that journal under a different owner or shard count. The largest test starts 16 owners with one key per slot, stops two durable and two volatile owners together and reads all 12,288 unaffected slots during the outage. It then restarts the four owners and checks all 16,384 keys. The 2,048 affected durable keys return, and the 2,048 affected volatile keys are missing.

## Availability contract

With S equal owners and a fixed, consistent map, A reachable owners cover exactly A × 16,384 / S slots. This is a count of slots. The fraction of useful requests served depends on traffic skew and resource limits. There is no quorum dependency between owners and no replica to take over a missing slot. Each reachable owner orders its operations serially. No operation spans two owners.

| Event | Client action | Operator action |
| --- | --- | --- |
| Volatile process lost | Bypass the cache or retry after restart. All prior keys on that owner can disappear. | Restart on the same port with the same map. Refill from the source of truth. |
| Durable process lost, synced volume intact | Bypass or retry after replay. Reads can see a later change whose reply was lost. | Confirm the old writer is stopped. Mount the original volume, check time and identity, then reopen without `--init`. |
| Owner unreachable to some clients | Reachable clients can continue to use it. Others must fail that cache operation or consult the authoritative store. | Restore reachability. Never start a second writer for the same range to mask a partition. |
| Full bucket or journal | Treat `-OOM` as a rejected mutation. GETs can still work. A missing DEL returns zero without logging. | Reduce load on a bucket, or stop and archive a full journal before an explicit restore or cold start. There is no online compactor. |
| Write or sync error | The entire group's replies are withheld. Any complete prefix of its writes could survive. | Stop restarts until storage health is known. Preserve the file for diagnosis. Resume with the original journal only if its integrity and sync guarantees hold. |
| Invalid header, bad checksum, wrong identity or missing journal | Owner remains unavailable. | Check the mount and flags. Keep a copy of the rejected file. Restore a trusted copy or explicitly start cold in a new empty directory and repopulate. |
| Media loss or stale backup | No single-copy recovery guarantee. | Fence the previous writer, invalidate stale data and refill from the authoritative source. A well-formed old file alone cannot identify lost writes. |
| Shared machine, power or network failure | All owners on that failure domain may be unavailable. | Restore the domain or recover each owner individually on a trusted host. |

Initialization exclusively creates a journal, so it cannot overwrite a file. Never put `--init` in a restart command. If a crash interrupted initial signature creation, a short file is refused. The only automatic repair on reopen is truncating an incomplete final record after a valid prefix. There is no automatic rollback to an older snapshot.

## Choosing retry and recovery policies

* Treat a received `+OK` or `:1` in durable mode as evidence of inclusion in the synced history under the [storage assumptions](design.md#restart-and-acknowledgement). Later commands, deletes and expiry still apply. Recovery time depends on reading at most 1 GiB, rebuilding the state and syncing the result. No finite elapsed time is guaranteed.
* Timeouts, disconnects and crashes can hide a successful mutation. A repeated SET can replace a newer value or extend a TTL. A repeated DEL can delete a replacement. Reconcile against the authoritative store before retrying when that matters. There are no request IDs or exactly-once retries.
* Verify wall time before reopening a durable journal. Process time is monotonic once running. A regressed wall clock at restart can revive expired entries. When the clock or volume freshness is suspect, keep the owner offline or start a new cold cache.
* To change the owner count, stop the old map, fence its ports, deploy the new consistent map with fresh state and rewarm. Refresh clients' slot maps. The journal signature identifies the count and index, not a deployment epoch. A file lock protects a single file, and cannot prevent two independent copies from serving the same range.
* All advertised addresses are loopback. Processes can use separate cores on the same host. Separate hosts require identical, externally managed forwarding of the advertised ports for every client. No peer discovery, health protocol or automatic promotion is implemented.

## If availability through owner loss becomes mandatory

A replicated version would require a different protocol. Under crash faults, a candidate design uses 2f + 1 independent replicas per shard, durable majority acknowledgement, fenced leadership, log reconciliation and a current-term read barrier. A group with fewer than f + 1 reachable voters must stop serving consistent operations. Progress would require a sufficiently stable network and storage. Read freshness, expiration clocks and recovery across leadership changes need their own proofs. The current executable never promotes an unverified copy.
