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
