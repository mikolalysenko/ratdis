# Review notes: is this proving something, and can it run in production?

Reviewer: Claude. **First pass** 2026-12-18 at `50f455f` through `4be4c60`, by reading only. **Second pass** 2026-12-19: the mutant, test and capacity results below were run at `3f21780` plus the voter table check, the code that is now commit `a60d261`. I then read `ebc3b64`, which landed while this was being written, without running it. `5c3a836` landed after that and I only skimmed it. **Third pass** later on 2026-12-19 at `9153360`, 239 commits on: a status check, summarized in [Status at `9153360`](#status-at-9153360). This file replaces the first-pass text. The [last section](#first-pass-findings-and-what-became-of-them) lists every first-pass finding and what became of it. In-tree notes are tagged `REVIEW(claude)`. Those about code that is still changing name the commit they describe. Issues #1–#18 were filed by a second reviewer during the first pass.

**Verdict at `9153360`.** Not production ready as a Redis replacement. The proofs are real, and they now reach the code between the proved functions: every mutant I built against that code is rejected by a proof. What stops it is the product and its age. It has no eviction, a fixed table of 65,536 entries and an unkeyed hash, so it is not yet a cache. Nothing authenticates a client or a voter. The three-voter protocol was first committed on 2026-12-18 and its fault tests run for minutes on one machine. Proofs run only when someone dispatches them, and `9153360` fails one test. The volatile single-owner profile is the closest to usable.

## Status at `9153360`

This pass checks what became of the earlier findings. It is not a review of the proofs added since `5c3a836`. I read the hosted runs, the list of negative controls and the code my earlier notes pointed at, and I ran the new test and the failing one. The sections after this one describe `a60d261` through `5c3a836` unless they say otherwise.

Closed or changed:

* **All seven glue mutants are rejected by proofs.** Each edit, or the same fault in the restructured code, is a negative control in [`tests/challenge.py`](../tests/challenge.py). Hosted run [50510468859](https://github.com/mikolalysenko/ratdis/actions/runs/50510468859) at `8859961` rejected all 261 controls it ran, these among them, and passed 161 tests. The [table below](#mutants-of-the-glue) names the control for each.
* **A reader that refuses everything no longer verifies.** `journal::window`, `journal::replay` and `journal::intact` now constrain failure: a well-formed input may not return `None`. For `replay` that is a valid journal image read from a healthy descriptor.
* **The voter has contracts.** Its handlers carry postconditions, and `VoterStep.antt`, `Origin.antt`, `GrantLink.antt` and `AppendLink.antt` connect them and the owner's counted replies to the consensus model. [replication.md](replication.md#evidence-boundary) lists the transport premises they rest on. I have not reviewed these.
* **The fetch after an election has a contract** (`acquire.rt`, `d834dfb`), with five controls. Its first complete hosted run was still going when this was written.
* **A lagging voter is not always copied in full.** One that reports exactly the last confirmed position and is at most 1 MiB behind gets a single append. The project measures a small-state election at 168 ms, from 1,308 ms at `5c3a836`. I have not repeated the election at the 304 MB ceiling.
* **Fault tests left loopback.** A three-voter test in QEMU guests uses separate ext4 volumes, a block write error, a flush error, a power cut, a three-hour backwards clock change and a cut private link. It runs when the disk, soak or release checks are selected.
* **Clients.** The limit is 128 by default and up to 16,384 with `--max-clients`.
* **`SIGPIPE` (#12).** Every socket send now goes through one of two calls that pass `MSG_NOSIGNAL` themselves (`delivery.rt`, `replication.rt`).
* **Benchmarks.** The README reports `de72d7d`: 4.14× Redis on the pipelined in-memory mix, 2.66× durable and 1.04× at depth 1. I have not recomputed these.
* **Size.** 216 tests and 359 source controls, from 85 and 112.

Unchanged:

* The theorem about the whole executable is still memory safety plus a system-call allow-list.
* No eviction, a 16-way table of 4,096 buckets and an unkeyed hash. None of these is on the [release plan](release-plan.md).
* No authentication or encryption, for clients or between voters.
* Both workflows run only on manual dispatch. There is no tag or release.
* A voter restored from an older image of its own directory is still an assumption.

**`9153360` is red.** Hosted run [50519999329](https://github.com/mikolalysenko/ratdis/actions/runs/50519999329) on `9153360` failed one of 216 tests, `test_owner_installs_on_unknown_capability`: the owner exits with "no matching majority". It failed in each of five runs on an unoptimized build of `9153360` here. By reading, `acquire::acceptable` accepts a source reply only with a zero size field or an exact promotion offer, while the test offers an unknown capability and expects an install. [replication.md](replication.md) says a new owner rejects any other capability, so the test and the document disagree. `f9362c4`, which this document is committed on top of, restores the fallback. In hosted run [50520631158](https://github.com/mikolalysenko/ratdis/actions/runs/50520631158) at `3e441de` the proof build and the test step passed, and the challenge step had not finished when this was written. The last commit with a complete green hosted run is `8859961`.

## How this was checked

| Claim | Method | Result |
| --- | --- | --- |
| What a Rattle verdict means | Read the reference and threat model in the pinned tree `3237c14` | First pass. Unchanged |
| Application theorem | Full check on the build host with the pinned compiler and the checked library artifacts | Passed at `3f21780` plus the voter change (the code of `a60d261`). The hosted run [50441795408](https://github.com/mikolalysenko/ratdis/actions/runs/50441795408) passed at `3f21780`. Run [50494064714](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714) on `a60d261` was still in progress when this was written |
| Integration tests | `unittest discover` against the optimized build | 85 pass in about 20 s at the code of `a60d261` |
| Negative controls | Each control through the full theorem | The four new voter controls are rejected. A full run of all 112 was interrupted after the first 9, all rejected. The hosted challenge step is the complete evidence |
| Glue mutants | Seven edits to code with no contract. Full theorem, then the whole suite, for each | All seven passed the proofs. The tests caught all seven. [Table below](#mutants-of-the-glue) |
| Fault histories | `tests/faults.py --rounds 512 --seed 20261219` | 1,536 register histories, 8,765 calls, 1,536 uncertain outcomes. All linearizable |
| Maximum table under replication | New [`tests/full_group.py`](../tests/full_group.py) | Passes. Numbers under [Replication](#replication) |
| Compiler provenance | Read hosted run [50413072999](https://github.com/mikolalysenko/ratdis/actions/runs/50413072999) | The source rebuild through stage 5 matches the development compiler digest |
| Election proof in `ebc3b64` | Read the code, both new specifications and the six new controls | Sound as far as it claims. Not run by me. [Notes below](#the-election-proof-in-ebc3b64) |
| Throughput tables | First pass: recomputed every median and range from the raw trials | All matched. Not re-measured |
| Bucket-full rate (#5) | First pass: simulated placement, 200 runs | First `-OOM` at a median 37% fill |
| Mutants as controls | Third pass: matched each mutant to a control and read the log of hosted run [50510468859](https://github.com/mikolalysenko/ratdis/actions/runs/50510468859) | All seven listed and rejected at `8859961` |
| New stalled-majority test | Third pass: unoptimized build of `9153360` | Five of five pass. The other 19 tests in its module pass |
| Failing test at `9153360` | Third pass: read hosted run [50519999329](https://github.com/mikolalysenko/ratdis/actions/runs/50519999329), then ran the test | Fails in each of five runs on an unoptimized build |

The build host runs the same compiler without Bazel, and the tests ran on the `make fast` build, which checks no proof. The hosted workflow remains the published evidence. Not done: mutants of the replay loop, the snapshot writer and the voter's reload after a refused snapshot. A later attempt at those ran against a half-edited tree and its output was discarded.

## What the proofs establish

**The theorem about the executable** is memory safety plus an allow-list of system calls. `main` carries an effect bound, [Allows.antt](../specs/Allows.antt) names the permitted calls, and [Guarantee.antt](../proofs/Guarantee.antt) checks the bound against Rattle's `main-guarantee`. It does not constrain the order or the arguments of those calls. The program may still panic or run forever. [properties.md](properties.md) says all of this.

**Function contracts** covered about 129 of 197 functions at `3f21780` by a crude count. The first pass counted about 30 of 110. I have not recounted at `9153360`. The table describes `ebc3b64`. Its last column is where the proofs stopped then, and [Status](#status-at-9153360) says which of those have moved.

| Area | What is proved | Where it stops |
| --- | --- | --- |
| Request and TTL parsing | Sound and complete against [Request.antt](../specs/Request.antt). The first-pass objection that a parser rejecting everything would verify is closed | An irreparable prefix can wait for more input |
| GET, SET, DEL | Exact reply bytes, exact table change, exact journal bytes, one cell per key preserved ([kv.rt](../src/kv.rt), [Store.antt](../specs/Store.antt)) | Ends at the staged buffer |
| Record codec and replay | A single record decodes in both directions. A successful replay is an exact run over the bytes it read ([Read.antt](../specs/Read.antt)) | `window`, `replay` and `intact` leave `None` unconstrained. Refusing every journal verifies |
| Publication | `delivery::local` proves write, `fdatasync`, boundary attribute, `fsync`, then the sends, on one descriptor. `send` is private, so every path to a client goes through one of four entry points that each demand a reason | The caller picks the entry point and the descriptors |
| Compaction | The filter keeps exactly the visible entries in order. The snapshot bytes reconstruct that table | `compact` chooses the file and installs it without an IO contract |
| Voter wire and ballots | The 60-byte envelope round-trips. Transfers are single fixed-size calls. The ballot selector finds a viable pair exactly when one exists | Connection identity and delivery order |
| Voter append | An accepted batch is a verified suffix of the voter's table ([Replica.antt](../specs/Replica.antt), `a60d261`) | The caller must keep the table equal to the replay of its file |
| Election | The three PREPARE exchanges, which replies count, and the choice of the newest granted parent ([election.rt](../src/election.rt), `ebc3b64`) | Assumes each grant reports real durable voter state. The fetch and install that follow are unproved |
| No contract at `ebc3b64` | `voter.rt`, the append acknowledgment (since addressed in `5c3a836`) and repair paths in `quorum.rt`, most of `storage.rt`, the choices made in `net::serve`, `Journal::open` and `Journal::commit` | Correct by test |

### Mutants of the glue

The first pass listed edits that would pass every proof and said I had not built them. This pass built seven at `3f21780` plus the voter change. Each was run through the full theorem and then the whole test suite of 84 tests.

| Mutant | Proofs at `a60d261` | Tests that fail | Control that rejects it at `8859961` |
| --- | --- | --- | --- |
| The event loop releases replies before the durability barrier (`delivery::readonly` with an empty literal, then `commit`) | Pass | 70 | `net-turn-io` and `delivery-issue-io` |
| `Journal::commit` sends through `delivery::replicated([true; 3], …)` before the local sync | Pass | 65 | `journal-impl-Journal-commit-io`, the same edit |
| The owner counts a vote without waiting for the voter's confirmation | Pass | 1 | `replicate-confirm-io` (`5c3a836`). A second test also covers it, see below |
| A voter acknowledges an append without storing it | Pass | 13 | `vote-record-io` and `voter-impl-Voter-append-io` |
| `Journal::open` trusts the file length instead of the committed boundary | Pass | 42 | `journal-impl-Journal-open`, the same edit, and `startup-open-io` |
| An election selects the older of two grants | Pass | 3 | `election-select` (`ebc3b64`) |
| A voter grants a term without persisting the promise | Pass | 14 | `voter-impl-Voter-prepare-io` |

This is what properties.md already says in prose: there is no whole-program theorem, and the application must choose the right descriptors and supply authentic voter responses. The table gives that statement a size. At `a60d261` every durability and consensus property a client can observe depended on code the proofs did not see, and the evidence for it was the test suite. The last column is the answer: each of these faults now fails a proof in the hosted challenge step. A control shows that one wrong edit is rejected. It does not show that the contract is the right one, and I have not reviewed the new contracts.

The third mutant was caught only by `test_paused_owner_cannot_publish_after_takeover`. This review adds `test_stalled_majority_releases_no_reply`: two voters are stopped so that they take the bytes and never answer, and no reply may reach the client. It passed five of five runs on an optimized build of the `a60d261` code. It failed three of three on an unoptimized build of `ebc3b64` with the mutant applied, each time with a reply byte where the connection should have closed. `test_no_majority_no_mutation_or_read_reply` passed on that mutant build, because killed voters refuse the connection. It also passed three of three on an unmodified, unoptimized build of `5c3a836`, where a new `replicate.rt` replaces this path, and five of five on an unoptimized build of `9153360`.

The author's agent took the open rows as its work list, and each ended as a contract with the mutant as a negative control.

### The election proof in `ebc3b64`

Read, not run.

* `election::select` is proved in both directions. It returns a choice exactly when two members granted. The choice is one of the reports, tagged with the member that made it, and no grant is newer. Swapping the comparison or the member index is a negative control.
* `election::report` equals a specification of which reply counts: an `OK` for this term, no payload, and a position from an earlier term. `election::poll` proves three exchanges in member order on the given descriptors, each a PREPARE packet for that member followed by one fixed-size read.
* [Election.antt](../specs/Election.antt) builds the abstract election of [Consensus.antt](../specs/Consensus.antt) from that result and concludes that every published position of an earlier term is at most the chosen parent.

What it leaves, and [quorum-proof.md](quorum-proof.md) says so: the bridge assumes `Observed`, that each decoded grant is a durable state the voter really reached. That is the voter's promise persistence, which has no contract yet. `campaign` constrains its result on success only. The caller then fetches the chosen parent from the chosen member, validates it and installs it on the others, all without a contract. A caller that fetched another member's own, older report would verify. That is the older-grant mutant moved one function up, and I did not build it.

### The models

* **Recovery, Codec, Read, Bridge.** The first pass found list arithmetic with no tie to bytes. That is fixed. The codec has a round trip and prefix-free decoding, the read loop is tied to the `pread64` log, and the bytes staged by live requests are shown to replay to the same table.
* **Consensus.** A sound skeleton whose premises are the hard part: every voter obeys `step`, one stream per term, transfers preserve state. The code closed the concrete cases I had against those premises (see Replication), and the owner's side of an election now refines it. The voter's side is still by test.
* **Partition, Ballot, Wire.** Small and cited by code contracts.

## Replication

Closed since the first pass, checked in the code at `3f21780`:

* A voter can be created only by `--new-group` or `--rebuild-group`, which draw a fresh random group number. A blank directory cannot vote under a live group. `--rebuild-group` replaces a lost voter offline from two survivors and retires them.
* A grant moves a promise by at most 1,048,576, and a voter at the largest term is never eligible. One message can no longer make every later election fail.
* The clock is `CLOCK_BOOTTIME` anchored at the larger of wall time and the journaled floor. An expiry that any client observed is journaled before its reply, so a new owner cannot serve that key again.
* Compaction is proved to keep exactly the visible entries.

Closed in `a60d261`:

* A voter used to accept any batch of well-formed records. A batch that skipped a cell was acknowledged, and the voter then refused to reopen its own file. Voters now replay every append against their own table and refuse a skipped cell, a second cell for one key, replacement of a different unexpired key, a clock that does not advance, or a record for another shard. I traced what a correct owner emits (`kv::moment`, `save`, `stage`, the compaction snapshot) against the stricter rule and found no legitimate batch it refuses.

Open at `5c3a836`. Items 1, 4 and 6 have since moved, as [Status](#status-at-9153360) describes:

1. **The voter has no contract.** Two of the mutants are in `voter.rt`.
2. **A voter restored from an older image of its own directory can vote.** Nothing distinguishes it from the voter that acknowledged later writes. [replication.md](replication.md) states this as an assumption. A monotonic counter outside the directory, or a third voter that refuses to proceed after a regression, would detect it.
3. **The group number is the only credential.** It is on every command line. Any host that can reach a voter port and knows it can take a promise, which stops the serving owner. The runbook says to isolate the port.
4. **Every election copies everything.** With all 65,536 cells at the maximum size (304 MB), the election test on the development host took 12.8 s when it also filled an empty voter and 9.9 s between two voters. There is no service during that time. A voter one append behind is also repaired by a full install.
5. **Every read needs a majority round trip.** That is the design, and it is the price of never serving a stale read from a deposed owner.
6. **Fault testing is one host on loopback.** 4,096 rounds in the hosted soak and 512 here. No separate machines, no injected clock skew, no storage faults on a voter during a partition.
7. **A TTL can run long.** A new owner whose clock is behind keeps unobserved keys alive for the difference. Observed expiry never reverses.

## Found and fixed in the second pass

The first three are in `a60d261`. The fourth arrives with this document.

1. **A negative control that CI could not pass.** The new `journal-intact` control (stop the loop one byte early) is rejected by the prover with the right counterexample, but inside a hand-written proof in `proofs/Lib.antt`. The driver only recognised the "has goals" message, so the challenge step would have failed. A control can now name the proof line that must reject it.
2. **A voter held two tables during a snapshot install.** With the table check, a voter at the ceiling peaked at 588 MiB resident, twice the table. It now releases the accepted table before replaying the candidate and rebuilds it from the unchanged file on refusal. Peak is 294 MiB. `test_refused_snapshot_keeps_the_accepted_table` covers the refusal path. I did not build the mutant that omits the rebuild.
3. **No test of the protocol at the table ceiling.** `tests/full_group.py` fills all 65,536 cells, installs the table on voters, and runs two elections, one of which only the newest voter can supply. It is in the extended CI job.
4. **One test stood between the unconfirmed-vote mutant and a release.** `test_stalled_majority_releases_no_reply`, described above.

## As a product

* **It is not yet a cache.** No eviction. A full 16-way bucket refuses the write, which first happens at a median 37% fill. Capacity is fixed at 65,536 keys per owner, 4,096-byte values and 512-byte keys. The client limit was 128 and is now configurable up to 16,384. The hash is unkeyed, so 17 chosen keys disable a bucket. Redis with `noeviction` also refuses writes, but at a memory limit the operator sets.
* **Clients.** redis-py, node-redis, ioredis and go-redis run in CI, in standalone and cluster mode. Jedis and Lettuce are untested.
* **One thread does everything.** Reads wait behind every sync and behind compaction.
* **Observability.** `INFO` reports the mode, journal size, compactions and clock floor. There are no counters for connections, commands, refused writes or keys, and no latency figures from the server.
* **No authentication or encryption**, for clients or between voters. The journal is plaintext.
* **Trust.** The compiler is a research preview whose front end is unverified. Its kernel model is Linux 6.18 and the test hosts run 7.0. The third-party compiler binary is now reproduced from source, which removes one item.
* **Process.** Both workflows still run only on manual dispatch, so a push is not checked. The guest-disk harness now runs in the hosted workflow when the disk, soak or release checks are selected. There is no tag or release, and `VERSION` says 0.1.0. The first commit is from 2026-12-18.

## Benchmarks

The numbers reproduce from the raw trials. "Strictly better than Redis" is not what they show. At `bef79fb`: 2.89× on the deep-pipeline mix, 2.73× GET, 2.58× SET. At depth 1 with 16 clients Redis leads (0.80×), with the Python driver saturated. Durable mode with the two-flush protocol measured 0.58× with the Python driver and 1.25× median with the native driver, with Redis ahead on p99 in one of three pairs. The workload fills a quarter of the table, where no bucket can fill. Performance work on the `perf/*` branches started after the second pass and is not reviewed here. The README now reports 4.14× on the pipelined in-memory mix, 2.66× durable and 1.04× at depth 1 for `de72d7d`, measured with a native driver. I have not recomputed those from the raw trials.

## Getting to production

In order. Each gate needs evidence.

1. **Cut the release to what has evidence.** Ship the volatile profile, and the single-volume durable profile if wanted, as 0.1. Mark the three-voter profile experimental.
2. **Make it a cache.** Eviction within a bucket, a memory budget, a keyed hash and a configurable table. This changes proved semantics (`unrelated` in `kv::access`, `Protects` on voters, the journal budget), so it is proof work as well as code, and it needs an owner's decision on the policy.
3. **Give the glue contracts.** Done for the seven mutants at `8859961`: each fails a proof and is a negative control. What remains is an independent read of the new contracts, above all the transport premises under the voter and election links, and a fresh round of mutants against the code as it now stands.
4. **Authenticate voter links.** A shared-secret MAC on the 60-byte envelope is enough to stop a stray host deposing an owner.
5. **Soak on separate hosts.** A partition-and-crash history checker across machines for days, with clock skew and voter disk faults. Real devices under power loss. The guest test added since covers each of these faults once, for minutes, on one machine.
6. **Operate it.** Counters and latency in `INFO`, a packaged release with checksums, proofs gated on every push, compaction off the request path.

Today the place this could run is as a loopback sidecar for one application that treats every error as a miss, keeps well under 65,536 keys per owner and tolerates a cold restart.

## First-pass findings and what became of them

| First-pass finding | Status at `9153360` |
| --- | --- |
| `main` has no contract; the program theorem is memory safety only | Partly closed. `main` has a system-call allow-list (`5143b9f`). Still no ordering or service theorem |
| About 30 of 110 functions carry a contract | About 129 of 197 at `3f21780` |
| `parse`, `number`, `expiration`, `decode` are success-only | Closed for those. `window`, `replay` and `intact` now constrain failure too |
| Five edits that pass every proof | Built as seven mutants. All passed the proofs at `a60d261` and the tests caught all seven. All seven are negative controls, rejected in a hosted run at `8859961` |
| Recovery model is list arithmetic unrelated to bytes | Closed (`cbd4bf2`, `4db50a2`, `fbd2a9e`) |
| Consensus premises are unproved | Owner's election refines the model (`ebc3b64`). The voter side now has `VoterStep.antt` and three link files, under stated transport premises. Not reviewed |
| Restart after a failed sync launders the failure | Closed in `4be4c60`. Copy readback and install order proved in `e19b5fc`. Block write and flush errors under ext4 tested in a guest (`4b5be27`) |
| No commit boundary in the journal | Closed in `4be4c60` |
| TTLs outlive their deadline across a suspend | Closed (`a3e293b`, `CLOCK_BOOTTIME`) |
| Uniqueness check depends on the clock at open | Closed. `Cache::valid` checks at clock zero |
| Compaction blocks the loop; equivalence unproved; full disk is a crash loop | Equivalence proved (`8f47036`, `84a5702`). It still runs on the event loop, and a failed compaction still stops the owner |
| A wiped voter can vote; a dead one cannot be replaced | Closed (`4f6441a`). A stale image of the same voter remains an assumption |
| Expiry judged by the new owner's clock | Closed for observed expiry (`a3e293b`) |
| One `PREPARE` with the largest term stops all elections | Closed (`1d55110`, bounded jumps) |
| Every election copies everything | Partly closed. A voter at most 1 MiB behind a confirmed position gets an append. The election at the table ceiling is not re-measured |
| No partition, delay or history test under faults | Closed on one host (`21d385f`, `tests/faults.py`), and in three guests with disk faults, a power cut and clock skew |
| No real client library has connected | Closed for four libraries (`d5cba0d`) |
| No eviction, fixed table, unkeyed hash | Open |
| Proofs run only on manual dispatch | Open |
| Third-party bootstrap compiler | Closed. Reproduced from source |
| Durable benchmark predates the second flush | Re-measured in `aee4c24`. See Benchmarks |
| #12 claims a socket `SIGPIPE` risk | Closed in the code: every socket send passes `MSG_NOSIGNAL`. Whether a diagnostic written to a closed `stderr` pipe can raise it is unchecked |
