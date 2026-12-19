# From replica messages to the quorum proof

This is a map of the proof obligations at the boundary between the
three-member protocol and `specs/Consensus.antt`. A machine-checked
implication can still have premises that a deployment must satisfy.

## Choosing a parent

1. `election::solicit` sends the PREPARE header for the specified term
   before reading a reply. Its IO contract includes failed and short
   transfers. An absent socket has an empty trace. The reply must pass
   the header checks for that group, shard, count and member, be an OK
   for the same term with no payload, and report an earlier term.
2. `election::poll` makes these exchanges in member order 0, 1, 2.
   `Solicit.Counted` identifies the three adjacent sections of the IO log
   and the position or absence returned by each. The same member cannot
   supply two positions by repeating its own header.
3. `election::select` succeeds exactly when at least two reports qualify.
   `Election.Highest` requires a source that reported the chosen position
   and an upper bound on **all** qualifying positions, ordered by term,
   generation and byte count. A successful `quorum::campaign` returns
   these witnesses and starts generation zero with the parent's byte count.
4. `Election.elect` constructs an abstract election from that result.
   `Election.inherits` applies the quorum intersection theorem. Every
   previously published lower-term position in the trace is at most the
   selected parent. This is an ordering fact. The separate prefix argument
   requires that installation and append preserve the contents.

The bridge assumes `Observed`. Each decoded grant corresponds to an
actual durable state of the indicated member in a legal trace. This
requires trusted peer channels, one persistent identity per member and
no disk rollback. Connection establishment, the address-to-fd mapping,
fetching the selected file and installing its bytes are separate obligations.

Run `tests/challenge.py` through the check workflow for negative controls
covering the comparison direction, source identity, reply status, term,
poll member and campaign length.

## Reusing an accepted prefix

* On a reconnect, `resume::gap` admits only a strict extension of the
  previously confirmed position by at most 1 MiB in the same nonzero
  term and generation. `Resume.Repaired` requires a complete positional
  read at the old end, an offer of exactly those bytes and the matching
  receipt. Given a stable mirror, the same prefix and a voter-checked
  suffix, `Resume.resumed` yields the result of replaying the full log.
* For an INSTALL, `resume::compare` checks two 64 KiB pages at a time.
  Each file contributes at most one read per page. Successful comparison
  means the complete old WAL matches a prefix of the staged WAL when
  both descriptors return consistent ranges. `Resume.reused` composes
  that equality with any validated suffix. It recovers the same 16-byte
  signature, table and persisted clock as replay from the beginning.

These lemmas assume the previous table came from replay of the accepted
prefix. They leave file selection, stable reads, mapping a stream to the
right member and durability of Linux barriers as separate obligations.
The checks in [test_voter.py](../tests/test_voter.py) exercise mismatched
final pages, read failures and rejected tentative changes. The
[reconnect cases](../tests/test_quorum.py) distinguish APPEND from INSTALL
through the immutable snapshot length and compare all committed bytes.

## Installing at the FETCH source

* `promote::offered` and `promote::accept` check the precise invitation,
  request, promise and parent. A successful local promotion strictly
  advances the term, resets the generation and preserves the length.
  `Voter::promote` also preserves the voter identity, table and clock.
* `Promote.Promoted` constrains the request sent to the named member
  and its matching confirmation. `Promote.Cloned` requires the new
  60-byte snapshot header, the complete WAL copied at base 60, the
  frontier and both syncs around the fixed-name replacement.
  `Promote.inherited` uses `Copy.prefix` to recover the same WAL, table
  and clock given consistent positional reads. The I/O contract of
  `promote::commit` permits the OK send only after this installation.
  A lost response still records an acceptance.
* `Connection::begin` consumes the previous offer. `Voter::handle` may
  retain a new invitation only for a successful FETCH naming the current
  promise and parent. The connection loop records the offer after
  finishing the FETCH body. The proofs assume correct stream association,
  trustworthy transport, stable input and fresh output
  descriptors, and no rollback. [Protocol tests](../tests/test_promotion.py)
  exercise those gates, an intervening installation, a lost reply,
  storage failures, restart and older peers.

## Counting append acknowledgements

The owner sends one APPEND header per attached voter, followed by
the pending bytes when the batch is nonempty. It then reads responses
in member order. The three voters can flush in parallel.

* `Confirm.Offered` checks the complete header send and, when needed,
  the complete body send. The header includes the previous position,
  size and CRC32C of this batch.
* `Confirm.Confirmed` admits a vote only after a successful offer to
  that member and a complete, matching OK. Term, generation, new end
  offset, promise, identity and the absence of a response body all matter.
  `Confirm.Exchanged` connects the six exchanges in order.
* `Owner::barrier` validates the current offset and term, requires two
  votes and advances the end by exactly the batch length. The IO contract
  requires the round to precede every client send. A failed barrier has
  no client sends. An empty APPEND follows the same rules for reads.
* `Confirm.publish` constructs `Consensus.Published` when each counted OK
  corresponds to an actual durable state in the trace. This is the
  `Attested` premise. The proof of a completed network round alone says
  nothing about a device's persistence.

`tests/test_confirmation.py` uses a real owner, one real voter and one
scripted voter. It varies one reply field at a time and recomputes the
header checksum. A short reply and a failed read barrier are separate
cases. Every case must terminate the owner without sending a client byte.

## Storage-side proof obligations

A storage voter must keep the accepted point when the network fails
after publication. The outcome codes in `vote.rt` distinguish an invalid
request (0), a rejected tentative state that requires reloading (1), a
disk failure (2), a lost response after acceptance (3), and acceptance
with a complete response (4). Only the last case keeps the socket.

* [Vote.antt](../specs/Vote.antt) connects the incoming length and CRC,
  the existing promise and predecessor, the verified replica transition,
  the publication boundary and the bytes of the outgoing receipt. A
  nonempty body requires a write, data sync, boundary change and inode
  sync. A read can acknowledge its unchanged predecessor. The proof of
  `append_step` uses a fixed writer for the current promise.
* [Promise.antt](../specs/Promise.antt) specifies the 60-byte promise
  record for this member, full write, file sync, directory-relative
  rename to `ratdis.promise`, directory sync and response. Granting
  increases the promise and preserves the accepted point. The promise
  stays advanced even if transmitting its reply fails.
* `tests/test_voter.py` tests both cases with real sockets. One test
  queues the full request and resets the connection before the voter can
  respond. Another forces a failed promise write and checks the old file
  and the recovery interlock.

These checks depend on an exclusive new staging file, the correct open
descriptors, the high-level request dispatcher and the filesystem
assumptions in [storage.md](storage.md).
