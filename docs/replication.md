# Replication contract

The optional three-voter profile is for **crash faults on authenticated, trusted links**. The voter port has no user authentication or encryption. Isolate it from all Redis clients and from other deployments. Use separate hosts and persistent local storage for independent failure domains. Every member must have correct time. Treat a voter reset, a lost volume restored from a stale image or a second writable copy of an identity as loss of the assumptions.

## Member identity and storage

Give each shard incarnation a unique positive 64-bit group number. Voters 0, 1 and 2 for that group agree on the shard index and total owner count. The assigned member number forms part of the file signatures and every message. Never point two membership positions at one volume. Use a separate private directory for every role.

* `ratdis.promise` holds the highest promised term. A higher promise is written to a separate file and synced, renamed into place and followed by a directory sync. A new promise leaves the previously accepted data available for transfer.
* `ratdis.replica` contains a fixed 60-byte snapshot header followed by the [owner WAL](design.md#journal-v1-layout). The header names the accepted term, generation and original snapshot length. Only complete data outside that length may advance the offset. Recovery refuses an incomplete base or an invalid record. A short final append may be trimmed.
* `.next` files hold interrupted replacements. The current name is authoritative. A failed storage barrier stops that process. Inspect the original media before resuming it. These files contain plaintext.

The initial position is term 0, generation 0, offset 16. At that position the voter stores an empty WAL and accepts no appends. Compare positions lexicographically by term, generation and complete byte length. A new generation can be shorter because it contains a compacted state.

## Internal messages

One request at a time per TCP connection. All integer fields are little-endian. The layout is implemented in [replication.rt](../src/replication.rt) and independently encoded in [votes.py](../tests/votes.py).

| Bytes | Field |
|---|---|
| 0–7 | `RDVOTE01` |
| 8–15 | Group |
| 16–19 | One byte each for shard count, owner index, voter index, operation |
| 20–27 | Promise |
| 28–35 | Accepted term |
| 36–43 | Generation |
| 44–47 | WAL byte position |
| 48–51 | Append byte count or busy indicator on INSPECT reply |
| 52–55 | CRC32C of the append bytes, zero for an empty body |
| 56–59 | CRC32C of bytes 0–55 |

| Operation | Required behavior |
|---|---|
| INSPECT (1) | Report current promise and position. The busy flag can defer an election. |
| PREPARE (2) | Grant a strictly higher term only if eligible. Persist the promise before replying with the accepted position. |
| FETCH (3) | Return the named WAL bytes only for an exact match of the promise and position. |
| INSTALL (4) | Read a complete WAL of the specified length. Validate and durably switch to the newer position in the promised term. |
| APPEND (5) | Require exactly the installed term, generation and predecessor length. Bound the payload to 1 MiB, check its integrity, append and data-sync. Zero bytes requests a read barrier. |
| OK (6) / REFUSED (7) | Report the durable state. Drop a refused or malformed connection. |
| PROMISE (8) / SNAPSHOT (9) | Disk headers only. |

## Evidence boundary

[Consensus.antt](../specs/Consensus.antt) proves safety implications for legal voter traces, one ordered command stream per term and state-preserving transfer of the maximum accepted parent from a granted majority. [Consensus guards](../src/consensus.rt) have contracts for the decisions used at run time. The trace is a model. The implementation must preserve its assumptions through file system calls, message processing, crashes and ordered delivery. A checksum cannot authenticate a peer. An isolated old owner must obtain a fresh majority for every new read as well as every mutation.

## Starting a three-voter shard

Use one terminal per process. This example puts all three voters on the same machine to exercise the protocol. To tolerate loss of a host, place voters on separate hosts with independent local durable storage and authenticated connectivity. One private endpoint must always lead to the same voter, including after restart.

```sh
mkdir -m 700 v0 v1 v2 owner standby
ratdis --voter 721 0 0 1 --dir v0 --port 7400 --init
ratdis --voter 721 1 0 1 --dir v1 --port 7401 --init
ratdis --voter 721 2 0 1 --dir v2 --port 7402 --init
```

The voter arguments give the group, voter index, shard index and number of shards. Omit `--init` on every subsequent start. The owner connects to these endpoints in index order.

```sh
ratdis --dir owner --port 6380 --quorum 721 127.0.0.1:7400 127.0.0.1:7401 127.0.0.1:7402
ratdis --dir standby --port 6380 --quorum 721 127.0.0.1:7400 127.0.0.1:7401 127.0.0.1:7402 --standby
```

Use the second command only for a waiting contender. It retries an election if fewer than two voters are eligible. A recent confirmation can suppress an election for three seconds. An active owner contacts voters on each group and at least attempts a heartbeat on an idle 400 ms timeout. Losing a majority terminates the owner. A supervisor should restart a stopped contender. If a paused owner still holds the same port, a new process cannot bind it until it is released. For different hosts use a stable client endpoint with external health routing. Ratdis never moves an IP address.

The owner has a disposable `ratdis.mirror` file. Every election recovers from an actual majority. Only their persistent storage provides durability. After a voter returns, the serving owner periodically attempts to bring it up to date. A stalled disk, initial recovery, replacement or repair can delay a whole shard. There is no real-time availability guarantee.

For a cluster, start one separate group per range, using the same shard index and count on all its voters. Pass the usual `--cluster BASE COUNT` to each owner. Use `--advertise IP,IP,...` in the same slot order everywhere. If one group is fenced, the other groups still serve their own ranges.
