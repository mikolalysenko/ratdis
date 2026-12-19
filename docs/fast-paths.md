# CPU paths and their proof obligations

The target is Linux x86-64-v3. The checked binary can require AVX2 and BMI1.
An older CPU or an ARM machine needs a different target and another verdict.
The source uses checked Rattle operations, including portable vector operations,
with the pinned compiler and standard library. There are no CPU-specific foreign
calls or unchecked alternate implementations.

## Slot search and bucket selection

Redis Cluster [specifies](https://redis.io/docs/latest/reference/cluster-spec/)
the first opening brace and the next closing brace. If the pair is empty or
incomplete, the entire binary key is hashed. Searching for a later pair after
an empty one would route some clients to the wrong owner.

[The implementation](../src/cluster.rt) uses Rattle's
[byte search](https://github.com/anthropics/rattle/blob/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle/library/core/src/slice/words.rt).
The library tries the near word first and scans long runs in blocks of 32
bytes. The last block may overlap an earlier one. Its first-match contract
and the [suffix lemma](../specs/Hash.antt) put both the position and the
absence of an earlier match back in the original key's coordinate system.
The [lookup mask](lookup.md) uses the entire key for bucket placement.
Two keys with the same tag can occupy different local buckets.

## Sliced checksums

Both wire formats are fixed. Slot selection uses zero-initialized CRC16/XMODEM
and keeps the low 14 bits. Each journal record has separate reflected CRC32C
checks of its header and payload. CRC32C also protects the committed boundary.
It cannot establish freshness, byte equality between replicas or authenticity.

The [kernel's CRC tutorial](https://docs.kernel.org/next/staging/crc32.html)
explains why slicing allows independent table accesses. Each position in the
eight-byte block has its own table. An entry is the contribution of one
input byte advanced through the remaining positions with zero input.
The matrices are implicit. The two sets of compiled tables contain
8 × 256 × (4 + 2) = 12,288 bytes, shared by all connections.

* [Hash.antt](../specs/Hash.antt) defines the original bit-by-bit recurrences.
  [Checksum.antt](../specs/Checksum.antt) checks all 4,096 actual compiled entries.
  It proves linearity of both feedback steps and the four-byte decomposition
  for arbitrary in-range states and byte values. Advancing the first half
  through 32 zero bits and combining it with the second half started at zero
  yields the full eight-byte result.
* The implementation [packs the first four bytes](../src/checksum.rt) with a
  little-endian read and XOR for CRC32C. A proof relates its four indices to
  the original mixed state bytes. Neither CRC reads beyond the slice. A
  four-byte step and one-byte steps handle every tail length, including zero.
* [Loop invariants](../proofs/Invariants.antt) relate the accumulator at each
  cursor position to the serial checksum of the consumed prefix.
  [Negative controls](../tests/challenge.py) change polynomials, byte order,
  slice numbers and position arithmetic. [Independent tests](../tests/test_checksums.py)
  verify binary input, vector boundaries, on-disk bytes and reopen behavior.

We screened four, eight and sixteen-byte CRC32C variants. Eight left more
room for other hot data than sixteen and was faster in the warm replay
screening. The x86 CRC instruction has the correct polynomial only for the
journal. Specialized [parallel CRC32C kernels](https://www.corsix.org/content/fast-crc32c-4k)
would need instruction contracts in the checked toolchain. This path stays
within the existing instruction interface and keeps both formats unchanged.

## Short RESP frames

A frequent request has two or three arguments and a three-byte command.
The [parser](../src/resp.rt) loads the first eight bytes once, compares the two
literal prefixes and then checks the command terminator. It leaves case folding
and semantics to dispatch. The binary payloads may contain any delimiter, so
their boundaries still come from the length fields. A miss or an incomplete
argument goes through the full parser. This specialization borrows the idea of
checking adjacent structural bytes together from work on
[branch reduction in RESP decoding](https://kevinmontrose.com/2025/09/15/a-nearly-branchless-resp-request-parser/).
It requires neither padding after the input nor a second representation
of each request.

The [pipeline loop](../src/net.rt) allocates one frame on its stack. The
parser fills it with slices of the current input and returns a small status.
Every successful parse replaces the full frame, including on a change from
seven arguments to two. An incomplete or malformed request leaves the frame
unchanged and stops dispatch. The next pass starts with a fresh frame.

The [length probe](../src/resp.rt) treats up to four ASCII digits as
byte lanes of one little-endian word. This is SIMD within a register
(SWAR), a technique used
for [short integers in fast_float](https://github.com/fastfloat/fast_float/pull/438).
Subtracting `0x30303030` and adding `0x46464646` to the original word
flag the first out-of-range byte. Counting trailing zeros in the combined
high bits gives the prefix length in bytes after dividing by eight. A
zero mask has 32 trailing zeros, so all four bytes are digits in that case.

The [arithmetic proof](../specs/BulkHeader.antt) checks the prefix in order.
Each earlier digit rules out a carry or borrow into the next byte. Bytes
after the first non-digit can contain arbitrary binary data. Shifting
discards them before two multiply-add steps convert the digits to a length.
The caller still checks the marker, leading zero rule, frame limit and
both CRLF pairs. On output, each one- to four-digit bulk header is appended
as a single slice. Its bytes must agree with the general decimal encoder.

The proof covers both directions. Each success constructs an ordinary RESP
[Prefix](../specs/Request.antt), including argument values, size bounds and
the number of bytes consumed. An induction on that prefix shows that every
valid completion, including one followed by arbitrary pipeline data, agrees
with all the parsed boundaries and payloads. The general parser's completeness
contract still applies at every split. [Socket tests](../tests/test_cache.py)
try each fragment boundary, corrupt individual markers and exercise the
8,192-byte limit from both sides. [Length tests](../tests/test_resp_lengths.py)
compare raw RESP2 and RESP3 reply bytes around each decimal width boundary
and check that a bad length prevents the next pipelined write.

## Command dispatch

A single frame lives for the duration of one pipeline. On success the
[parser](../src/resp.rt) writes the entire frame, including all borrowed
argument slices. An incomplete or malformed request must leave the previous
frame intact. Only success can reach dispatch. A short request following a
seven-argument SET cannot inherit any old options.

[Dispatch](../src/command.rt) packs exactly three bytes into a little-endian
word and sets the three ASCII case bits once for GET, SET and DEL. The
[proof](../specs/Short.antt) covers arbitrary input bytes. Setting bit 5
would collapse other pairs of characters, so this trick only compares to
known ASCII letters. At each position the two possible matches are the
uppercase and lowercase spelling. Other lengths take the ordinary path.
[Socket checks](../tests/test_options.py) try every byte in each position
and check the key after every reply.

[Execution](../src/kv.rt) borrows the original action unless it has to
resolve an existence condition or copy an existing deadline. Both paths
use the same response, mutation and journal contracts. Inlining the probe
and length reader is a compiler hint.

## Inspecting a build

The compiler is free to choose a different instruction sequence in another
build. On the [checked integration build](https://github.com/mikolalysenko/ratdis/actions/runs/50499856018)
the 32-byte search used YMM registers with `vpcmpeqb` and `vpmovmskb`,
and the word input mix used a 32-bit memory XOR. The
[measurement instructions](../bench/README.md#key-slot-queries-and-wal-recovery)
compare the whole server. Disassembly alone cannot predict throughput.

```sh
objdump -d --disassemble='ratdis::cluster::key_slot' bazel-bin/ratdis
objdump -d --disassemble='core::slice::words::first_place' bazel-bin/ratdis
objdump -d --disassemble='ratdis::journal::crc' bazel-bin/ratdis
```
