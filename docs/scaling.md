# Capacity and availability across independent shards

A deployment has one owner per fixed range of Redis hash slots. All keys
in one hash tag share a slot. Each owner executes its own queue serially.
This model covers single-key commands in a fixed topology. A MOVED reply,
a retry, a health probe and rebuilding a voter consume resources too.
Count these separately when sizing a real service.

## What a balanced layout buys

For a finite batch, assign a nonnegative cost to each routed request. Use
one unit per command for request counts, or count work in bytes or another
common unit. Let `W` be total work, `D(i)` work assigned to owner `i`,
`P` the largest `D(i)`, and `N` the owner count. [Load.antt](../specs/Load.antt)
uses the same [routing relation](../specs/Routing.antt) as the server.

| Result | Meaning for a deployment |
| --- | --- |
| `same_owner` | Two requests for the same key in this configuration route to the same owner. |
| `conservation` | The sum of owner demands equals `W`. There is no fractional or duplicated assignment. |
| `below_peak`, `fits` | All queues fit a common budget exactly when `P` fits. |
| `parallel`, `one` | `W ≤ N × P` and each queue needs at most `W`. With identical independent workers the ideal work speedup cannot exceed `N`. |
| `balanced` | When every queue has demand `v`, the largest demand is `v` and `W = N × v`. |
| `hot` | If one owner gets all demand then `P = W`, however many owners there are. |

For instance, 1,000,000 equally costly requests across four owners
need a budget of 250,000 each in the perfectly balanced case. If one
owner gets 700,000, the minimum common budget grows to 700,000. An
otherwise idle fifth owner cannot split a single hot key. Equal slot
counts alone give no traffic balance guarantee.

## Interleaving independent commands

A request to owner 2 can complete before a request to owner 1 even if it
arrived later. Which answers can change when those requests trade places?
[Interleave.antt](../specs/Interleave.antt) models a family of local
states. Each step sees and replaces only the addressed state. For any
fixed initial and final states, a global trace is possible exactly when
each owner's queue has a valid local trace. The step relation can reject
a request, have several possible outcomes or have no successor at all.

[Parallel.antt](../specs/Parallel.antt) applies this to parsed, correctly
routed single-key commands. Each event fixes the request bytes, command,
sampled clock, local session observations and response bytes. The proof
uses the actual dispatcher and journal relations.

| Result | Consequence |
| --- | --- |
| `served`, `disjoint` | A correctly routed request takes the local branch. Equal keys cannot have different owners. |
| `queues`, `swap` | A pair of adjacent actions on different owners can exchange places anywhere in a trace. |
| `shuffle` | Any interleaving preserving each local queue admits the same replies and final stores. Total work and the largest local demand are unchanged. |
| `partial` | Omitting any subset of owner queues leaves the other queues and results intact, with exactly the remaining eligible work. |
| `fixed`, `tables`, `durable` | Each topology stays fixed. Valid tables remain valid. The logical log at each durable owner extends its old prefix. |

The [journal argument](../specs/Continuity.antt) permits a command to stay
pending or be followed by a successful commit. Let G be the bytes generated
by that owner's commands and P the bytes published by its commits. In
order, P followed by the remaining pending bytes equals the original
pending bytes followed by G. Between two clean boundaries P equals G.
Given a valid starting image, G satisfies the replay and replica append
conditions. [Journal identity](../specs/Identity.antt) fixes the file,
directory, descriptor, signature, standalone or quorum mode, voter group,
term and generation. A takeover or file replacement begins a new trace.

These are statements about possible executions with the same local inputs.
Moving a request in real time can change its clock sample. Dependent
requests, cross-owner transactions, membership changes and socket delivery
are outside this model. The [schedule test](../tests/test_parallel.py)
compares the replies and full on-disk journals of persistent operations
across three owners, including bucket exhaustion, a shuffled execution
and an omitted owner.

## Changing a static layout

If the new owner count is at least the old count, each new range
draws its slots from at most two adjacent old ranges. The
[two_sources and children proofs](../specs/Partition.antt) identify a
simpler case. For an exact k-fold expansion, every old range numbered
i splits into the k consecutive child ranges from i × k through
(i + 1) × k − 1. For example, in a change from three owners to nine,
the old middle owner supplies new owners 3, 4 and 5. No other old
owner supplies a slot to any of those three children. This concerns
slot ownership in two static maps. Live traffic must stay fenced while
moving data between them.

The [offline splitter](operations.md#splitting-a-durable-owner) computes
one destination per live entry. Each child takes a subsequence of each
old bucket. The [projection proof](../specs/Split.antt) preserves exact
values, absolute deadlines, bucket placement and key uniqueness. An old
bucket with at most 16 entries gives every child at most 16 entries in
that bucket, even when all the keys share a tag. This avoids capacity
failures from combining unrelated source buckets. A nonintegral expansion
can require such a combination and is outside the command's scope.

The splitter holds one source, its route table, one child image and one
readback table. Directory identities grow with the actual number of
destinations. A wider split still takes longer. Each child scans the
source rows and incurs its own file and directory syncs. In a
[checked 97-owner run](../bench/README.md#a-checked-97-owner-run), the
65,536 entries filled every source bucket. The new owners served all
those entries. They also accepted all 196,608 previously refused keys.

### Space for an offline split

Let W be the byte length of a clean, replayable standalone journal,
including its 16-byte signature. For k children the [footprint theorem](../specs/Footprint.antt)
computes the total logical length of all successful output WALs.

```text
44 × k + Σ(28 + key bytes + value bytes) over entries live at the cut
    ≤ 44 × k + min(W − 16, 303824896)
```

The 44 bytes cover one new signature and clock. The remaining term
counts each retained entry once even when all entries choose one child.
The proof follows the bytes emitted by [the snapshot writer](../specs/Snapshot.antt)
and the exact widths of its encoded records. Replaying a source record
adds at most that record's own width to the table. The second bound
comes from 4,096 buckets of at most 16 entries with at most 4,636 bytes
per record. For example, a 10 MiB source and three children require at
most 10,485,876 bytes of additional logical WAL contents.

Use this bound separately for each source. Avoid dividing it evenly
across volumes. A single child can receive every retained entry.
[Reserve additional space](operations.md#splitting-a-durable-owner) for
physical allocation, restart copies, writes and the fenced source.

## Losing part of the cluster

Choose a service interval in which the topology is fixed. Supply each
owner's availability and three confirmation bits. Count a confirmation
only for a matching receipt from the corresponding member in the current
round. [The barrier](../src/quorum.rt) requires two confirmations even
for an empty batch. `handled` counts demand eligible to pass this gate.
It says nothing about when a client receives a complete response.

* `accounted` splits total demand into eligible and ineligible work.
* `all_served` makes every routed request eligible when each owner is up
  and has a quorum.
* `partitioned` shows that when one live owner loses its quorum while
  the rest are unchanged, eligible work falls by exactly that owner's
  demand. `outage` gives the same accounting for an owner outage.

These results assume independent workers, adequate storage and CPU
budgets, and correct routing. A shared disk, host, client, switch or
network partition can change many owners' availability at once. The
model gives no deadlines for disk service, elections, retry or network
delivery. Use [the measured trials](performance.md) and a load test
with the application's key distribution, payloads and durability mode
to select the actual budget. See [replication](replication.md) for the
crash and volume assumptions and [quorum proofs](quorum-proof.md) for
the conditions behind a confirmation.
