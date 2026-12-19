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
source rows and incurs its own file and directory syncs.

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
