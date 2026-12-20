"""Negative controls for the contracts, run after a successful proof build."""
import argparse
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile

# Each single-line bug must reach the named proof, not just cause a build error.
BUGS = [
    ("journal-impl-Journal-maintain", "leader.maintain(&self.file);", "leader.maintain(&self.file); self.floor = 0;"),
    ("quorum-impl-Owner-maintain", "self.repair_at = Instant::now();", "self.repair_at = Instant::now(); self.point.bytes = 0;"),
    ("journal-impl-Journal-stage", "seal(&mut data[at..]);", "seal(&mut data[at..]); self.fd ^= 1;"),
    ("journal-impl-Journal-observe", "self.floor = now;\n        true", "self.floor = now; self.fd ^= 1;\n        true"),
    ("journal-impl-Journal-open", "end = verified.end();", "end = length;"),
    ("journal-impl-Journal-open", "floor = verified.floor();", "floor = 0;"),
    ("review-skip", "b += 1;", "b += 2;"),
    ("review-advance", "x.deadline != clock", "x.deadline > clock"),
    ("review-advance", "x.cell != b * WAYS + i", "x.cell < b * WAYS + i"),
    ("review-advance", "e.deadline != x.deadline", "e.deadline > x.deadline"),
    ("review-advance", "!policy::same(&e.key, x.key)", "e.key.len() != x.key.len()"),
    ("review-advance", "!policy::same(&e.value, x.value)", "e.value.len() != x.value.len()"),
    ("review-window", "belongs(&x, count, owner)", "belongs(&x, count, owner ^ 1)"),
    ("review-replay-io", "cursor.floor == clock", "cursor.floor >= clock"),
    ("review-replay-io", "crate::storage::pread_all(fd, &mut scratch[..n], at)",
     "crate::storage::pread_all(fd, &mut scratch[..n], 0)"),
    ("startup-confirm-io", "tag(fd, 0, count, owner)", "tag(fd, 0, count, owner ^ 1)"),
    ("startup-open-io", "scan(fd, cache, scratch, base, end, count, owner)?;",
     "scan(fd, cache, scratch, base, size, count, owner)?;"),
    ("startup-open-io", "frontier::inspect(fd, size)", "frontier::inspect(fd ^ 1, size)"),
    ("startup-open-io", "    let floor = scan(fd, cache, scratch, base, end, count, owner)?;",
     "    if end == 16 { return None; }\n    let floor = scan(fd, cache, scratch, base, end, count, owner)?;"),
    ("startup-scan-io", "journal::replay(fd, cache, scratch, base, end,",
     "journal::replay(fd, cache, scratch, base, 16,"),
    ("startup-scan-io", "if !tag(fd, base, count, owner) { return None; }",
     "if !tag(fd, base, count, owner) { return Some(0); }"),
    ("startup-tag-io", "crate::storage::pread_all(fd, &mut bytes, base)",
     "crate::storage::pread_all(fd, &mut bytes, 0)"),
    ("startup-tag-io", "policy::same(&bytes, &journal::signature(count, owner))",
     "policy::same(&bytes, &journal::signature(count, owner)) && count < 16384"),
    ("startup-scan-io", "    journal::replay(fd, cache, scratch, base, end, count, owner)",
     "    if end == 16 { return None; }\n    journal::replay(fd, cache, scratch, base, end, count, owner)"),
    ("voter-impl-Voter-append-io", "auth::record(peer, file, session, self.id, next, body)",
     'auth::record(peer, file, session, self.id, next, b"")'),
    ("voter-impl-Voter-append-io", "rpc::pull(peer, body)", "rpc::pull(peer ^ 1, body)"),
    ("voter-impl-Voter-append-io", "journal::crc(body) != request.checksum", "false"),
    ("voter-impl-Voter-append", "if answer != vote::FAILED", "if answer == vote::SENT"),
    ("voter-impl-Voter-prepare-io", "if !vote::save(dir, file, self.id, next) { return vote::FAILED; }", ""),
    ("voter-impl-Voter-prepare", "self.promise = next;", ""),
    ("vote-install-io", "if !frontier::mark(fd, next.bytes)", "if !frontier::mark(fd ^ 1, next.bytes)"),
    ("vote-install-io", 'swap(dir, fd, b"ratdis.replica.next', 'swap(dir, dir, b"ratdis.replica.next'),
    ("vote-install-io", "if reply(peer, id, next.term, next)", "if reply(peer, id, 0, next)"),
    ("voter-impl-Voter-install", "self.point = next;\n        Ok(result)", "self.point.bytes = next.bytes;\n        Ok(result)"),
    ("voter-impl-Voter-grant", "Ok(answer == vote::SENT)", "self.promise = 0; Ok(answer == vote::SENT)"),
    ("voter-impl-Voter-accept", "return Ok(outcome == vote::SENT);",
     "self.point.bytes = 16; return Ok(outcome == vote::SENT);"),
    ("voter-run", "if !keep { clients[i] = None; }", "if !keep { clients[i] = None; voter.promise = 0; }"),
    ("voter-impl-Voter-open", "point.bytes = end;", "point.bytes = end - 1;"),
    ("voter-impl-Voter-reload", "self.cache = Cache::new();\n        self.file.seek",
     "self.promise = 0; self.cache = Cache::new();\n        self.file.seek"),
    ("voter-impl-Voter-send_file",
     "None => transport::supply(self.file.as_raw_fd() as u32, peer.as_raw_fd() as u32,\n                self.id, self.promise, self.point, request, reply, &mut self.buffer),",
     "None => { self.point.generation = 0; transport::supply(self.file.as_raw_fd() as u32, peer.as_raw_fd() as u32,\n                self.id, self.promise, self.point, request, reply, &mut self.buffer) },"),
    ("transport-page-io", "rpc::pull(peer, bytes)", "rpc::pull(peer ^ 1, bytes)"),
    ("transport-page-io", "if !crate::storage::write_all(file, bytes) { return STORAGE; }",
     "if !crate::storage::write_all(peer, bytes) { return STORAGE; }"),
    ("transport-page-io", "full(file, offset, bytes)", "full(file, 0, bytes)"),
    ("transport-page-io", "rpc::push(peer, bytes)", "rpc::push(file, bytes)"),
    ("transport-copy-io", "while at < total", "while at + 1 < total"),
    ("transport-copy-io", "base + at, &mut buffer", "base, &mut buffer"),
    ("transport-ship-io", "copy(file, peer, false, base, size, buffer)",
     "copy(file, peer, false, 0, size, buffer)"),
    ("transport-supply-io", "ship(file, peer, id, reply, rpc::HEADER, parent.bytes, buffer)",
     "ship(file, peer, id, request, rpc::HEADER, parent.bytes, buffer)"),
    ("transport-install-io", "ship(file, peer, id, header, 0, point.bytes, buffer)",
     "ship(file, peer, id, header, rpc::HEADER, point.bytes, buffer)"),
    ("transport-install-io", "if !crate::replicate::confirm(Some(peer), true, id, point) { return LINK; }",
     "if !crate::replicate::confirm(Some(peer), true, id, point) { return DONE; }"),
    ("voter-impl-Voter-process", "return self.grant(peer, session, req.promise);", "return self.grant(peer, session, 1);"),
    ("voter-impl-Voter-handle", "return self.process(peer, session, req, header);",
     "let result = self.process(peer, session, req, header); self.promise = 0; return result;"),
    ("rebuild-successor", "i == j", "false"),
    ("rebuild-successor", "if a != 0 { a }", "if a != 0 { fresh }"),
    ("rebuild-successor", "a != b", "false"),
    ("rebuild-first", "consensus::newer(a, b)", "consensus::newer(b, a)"),
    ("rebuild-matches", "a.member != b.member &&", ""),
    ("rebuild-matches", "a.owner == target.owner &&", ""),
    ("rebuild-witness-io", "if !crate::policy::same(&buf, expected)", "if !crate::policy::same(expected, expected)"),
    ("rebuild-witness-io", "crate::storage::fsync_retry(place.dir)", "crate::storage::fsync_retry(place.file)"),
    ("rebuild-activate-io", "witness(b, &second)", "witness(a, &second)"),
    ("rebuild-activate-io", "witness(target, &initial)", "witness(target, &first)"),
    ("rebuild-activate-io", 'b"ratdis.promise\\0", 1', 'b"ratdis.promise\\0", 0'),
    ("rebuild-header", "term: other as u64", "term: id.member as u64"),
    ("rebuild-seal-io", "if !crate::storage::write_all(file, &packet) { return false; }\n    crate::storage::swap(dir, file, b\"ratdis.retired.next\\0\", b\"ratdis.retired\\0\")",
     "if !crate::storage::write_all(dir, &packet) { return false; }\n    crate::storage::swap(dir, file, b\"ratdis.retired.next\\0\", b\"ratdis.retired\\0\")"),
    ("rebuild-seal-io", 'b"ratdis.retired\\0"', 'b"ratdis.retirEd\\0"'),
    ("vote-save-io", "if !crate::storage::write_all(file, &packet) { return false; }\n    crate::storage::swap(dir, file, b\"ratdis.promise.next\\0\", b\"ratdis.promise\\0\")",
     "if !crate::storage::write_all(dir, &packet) { return false; }\n    crate::storage::swap(dir, file, b\"ratdis.promise.next\\0\", b\"ratdis.promise\\0\")"),
    ("vote-save-io", 'b"ratdis.promise\\0"', 'b"ratdis.promisE\\0"'),
    ("vote-reply-io", "Message::new(rpc::OK,", "Message::new(rpc::REFUSED,"),
    ("vote-record-io", "if !body.is_empty() && !frontier::record(file, point.bytes, body)", "if false"),
    ("frontier-record-io", "publish(fd, batch, &encode(end))", "publish(fd ^ 1, batch, &encode(end))"),
    ("journal-impl-Journal-copy_batch-io", "crate::storage::write_all(fd, batch)",
     "crate::storage::write_all(fd ^ 1, batch)"),
    ("journal-impl-Journal-commit", "self.synced = end;", "self.synced = end; self.tag[8] ^= 1;"),
    ("quorum-impl-Owner-barrier", "self.point.bytes += batch.len();",
     "self.point.bytes += batch.len(); self.peers.id.owner ^= 1;"),
    ("journal-impl-Journal-commit", "let Some(end) = self.next_offset() else { return false; };",
     "let Some(end) = self.next_offset() else { self.floor = 0; return false; };"),
    ("journal-impl-Journal-commit-io", "if self.leader.is_some() && !Self::copy_batch(self.fd, &self.pending)", "if false"),
    ("journal-impl-Journal-commit-io", "if !leader.barrier(self.synced, &self.pending, replies, results)",
     "if !leader.barrier(self.synced, b\"\", replies, results)"),
    ("journal-impl-Journal-commit-io", "if self.pending.is_empty() {\n            crate::delivery::readonly(&self.pending,",
     "if true {\n            crate::delivery::readonly(b\"\","),
    ("journal-impl-Journal-commit-io", "if !frontier::append(self.fd, end, &self.pending, replies, results)",
     "if { crate::delivery::replicated([true; 3], replies, results); "
     "!frontier::append(self.fd, end, &self.pending, &[], &mut []) }"),
    ("replicate-header", "message.checksum = journal::crc(batch);", "message.checksum = 0;"),
    ("replicate-matching", "rpc::same(m.point, after)", "true"),
    ("replicate-matching", "m.promise == after.term", "true"),
    ("replicate-matching", "m.checksum == 0", "true"),
    ("replicate-submit-io", "rpc::push(fd, batch)", "true"),
    ("replicate-confirm-io", "if !issued { return false; }", "if !issued { return true; }"),
    ("replicate-confirm-io", "matching(Message::receive(fd, id), after)",
     "matching(Message::receive(fd, id), after) || true"),
    ("replicate-round-io", "confirm(peers.c, z, third, after)", "confirm(peers.c, z, second, after)"),
    ("quorum-impl-Owner-barrier-io", "let accepted = [votes.a, votes.b, votes.c];",
     "let accepted = [votes.a, true, votes.c];"),
    ("election-select", "votes.a.is_none() || consensus::newer(point, best.parent)",
     "votes.a.is_none() || consensus::newer(best.parent, point)"),
    ("election-select", "Choice { member: 2, parent: point }", "Choice { member: 1, parent: point }"),
    ("election-report", "reply.op != rpc::OK", "reply.op != rpc::REFUSED"),
    ("election-report", "reply.promise != term", "false"),
    ("election-poll-io", "solicit(c, Identity { member: 2", "solicit(c, Identity { member: 1"),
    ("quorum-campaign", "generation: 0, bytes: choice.parent.bytes", "generation: 0, bytes: 16"),
    ("quorum-impl-Owner-elect", "id.member != expected.member", "false"),
    ("quorum-impl-Owner-elect", "id.group != expected.group", "false"),
    ("acquire-acceptable", "reply.size != rpc::PROMOTE as usize", "true"),
    ("acquire-acceptable", "reply.checksum == 0", "true"),
    ("acquire-ask-io", "Message::new(rpc::FETCH, term, parent)", "Message::new(rpc::FETCH, term, rpc::empty())"),
    ("acquire-fetch-io", "true, 0, choice.parent.bytes, buffer", "true, 0, 16, buffer"),
    ("acquire-fetch-io", "(status, Some(reply))", "(transport::DONE, Some(reply))"),
    ("journal-inspect", "loc: cache::locate(key),", "loc: cache::locate(value),"),
    ("promote-offered", "reply.size == rpc::PROMOTE as usize", "true"),
    ("promote-accept", "request.promise != promise", "false"),
    ("promote-accept", "!rpc::same(request.point, parent)", "false"),
    ("promote-replace-io", "src, dst, rpc::HEADER, next.bytes", "src, dst, 0, next.bytes"),
    ("promote-replace-io", "crate::frontier::mark(dst, next.bytes)", "crate::frontier::mark(src, next.bytes)"),
    ("promote-commit-io", "return vote::FAILED;", "return vote::SENT;"),
    ("promote-eligible", "id.member == ticket.member", "true"),
    ("promote-request-io", "command(next.term, ticket.parent)", "command(next.term, next)"),
    ("voter-impl-Connection-begin", "self.offer = None;", ""),
    ("voter-impl-Voter-handle", "connection.offer = Some(reply);", "connection.offer = Some(req);"),
    ("voter-impl-Voter-promote", "self.point = next;\n        self.contact", "self.point.bytes = next.bytes;\n        self.contact"),
    ("resume-gap", "!rpc::same(confirmed, old)", "false"),
    ("resume-gap", "old.generation != target.generation", "false"),
    ("resume-gap", "old.bytes >= target.bytes", "old.bytes > target.bytes"),
    ("resume-forward-io", "full(file, old.bytes, bytes)", "full(socket, old.bytes, bytes)"),
    ("resume-compare-io", "while at < total", "while at + 1 < total"),
    ("resume-page-io", "crate::policy::same(left, right)", "crate::policy::same(left, left)",
     "grind only (other, known.if-not-full-2.is, right, known.same.ensures.yes (grind only ok))"),
    ("quorum-impl-Link-lost", "self.confirmed = previous;", "self.confirmed = rpc::empty();"),
    ("journal-replacement", "if current.deadline > floor", "if false"),
    ("journal-replacement", "if hit { return None; }", "if false { return None; }"),
    ("journal-replacement", "if current.deadline != 0 && policy::same(&current.key, key)", "if current.deadline != 0"),
    ("journal-replacement", "current.deadline != 0 && policy::same", "policy::same"),
    ("journal-replacement", "key, 0, row.mask(tag, 0)", "key, floor, row.mask(tag, floor)"),
    ("journal-accept", "if x.loc.0 != b || x.key.len()", "if x.key.len()"),
    ("journal-accept", "x.value.len() > MAX_VALUE", "x.value.len() >= MAX_VALUE"),
    ("journal-intact", "if at < HEADER || bytes.len() > LIMIT", "if at <= HEADER || bytes.len() > LIMIT"),
    # Explicit proofs discharge this loop. Name the step that needs the whole batch.
    ("journal-intact", "while pos < bytes.len() {", "while pos + 1 < bytes.len() {",
     "let same : cur.pos ≡ length known.args.bytes.now = grind in"),
    ("journal-belongs", "count <= 1 || policy::owner", "count <= 2 || policy::owner"),
    ("journal-belongs", "if owner >= count || count > crate::cluster::MAX_OWNERS",
     "if owner >= count || count >= crate::cluster::MAX_OWNERS"),
    ("replication-pull-io", "fd, bytes, 0x100, 0", "fd, bytes, 0, 0"),
    ("replication-pull-io", "if got == -4 && retries < crate::storage::MAX_EINTR {",
     "if got == -5 && retries < crate::storage::MAX_EINTR {"),
    ("replication-push-io", "fd, bytes, 0x4000, None", "fd, bytes, 0, None"),
    ("replication-push-io", "if sent == -4 && retries < crate::storage::MAX_EINTR {",
     "if sent == -5 && retries < crate::storage::MAX_EINTR {"),
    ("replication-impl-Message-receive-io", "if !pull(fd, &mut bytes)", "if !pull(fd ^ 1, &mut bytes)"),
    ("replication-impl-Message-transmit-io", "push(fd, &self.encode(id))", "push(fd ^ 1, &self.encode(id))"),
    ("replication-impl-Identity-new", "member >= 3", "member > 3"),
    ("replication-impl-Identity-tag", "data[18] = self.member;", "data[18] = self.owner as u8;"),
    ("replication-impl-Message-encode", "b[36..44].copy_from_slice", "b[28..36].copy_from_slice"),
    ("replication-impl-Message-parse", "read_u64(b, 36)", "read_u64(b, 28)"),
    ("replication-impl-Message-parse", "read_u32(b, 56) != crc(&b[..56])", "false"),
    ("auth-verify_tag", "diff |= expected[i] ^ actual[i];", "diff &= expected[i] ^ actual[i];"),
    ("auth-verify_tag", "diff == 0", "true"),
    ("auth-verify_tag", "while i < TAG", "while i + 1 < TAG"),
    ("auth-pack_frame", "wire[rpc::HEADER..FRAME].copy_from_slice(tag);",
     "wire[rpc::HEADER..FRAME].copy_from_slice(tag); wire[rpc::HEADER] ^= 1;"),
    ("auth-record-io", "if !body.is_empty() && !crate::frontier::record(file, point.bytes, body)", "if false"),
    ("auth-install_vote-io", "if !crate::frontier::mark(fd, next.bytes)", "if !crate::frontier::mark(fd ^ 1, next.bytes)"),
    ("auth-commit_promote-io",
     "if !promote::replace(dir, src, dst, id, next, bytes) { return crate::vote::FAILED; }",
     "if !promote::replace(dir, src, dst, id, next, bytes) { return crate::vote::SENT; }"),
    ("auth-submit-io", "    rpc::push(fd, &tag)", "    true"),
    ("auth-round-io", "confirm(peers.c, &mut ch.c, z, third, after)", "confirm(peers.c, &mut ch.c, z, second, after)"),
    ("consensus-pair", "top - b >= 1048576", "top - b > 1048576"),
    ("consensus-ballot", "pair(a, b).max(pair(a, c))", "pair(a, b).max(pair(b, c))"),
    ("consensus-advance", "(target - promise).min(1048576)", "(target - promise).min(1048577)"),
    ("main", "    match run() {", "    let _ = std::os::linux::getuid(); match run() {"),
    ("net-impl-Peer-prepare", "if self.sent < self.output.len() { return FLUSH; }",
     'let _ = linux::sendto(self.fd, b"+OK\\r\\n", 0x4000, None, 0); if self.sent < self.output.len() { return FLUSH; }'),
    ("net-receive-io", "linux::read(fd, &mut input[used..])", "linux::read(fd, &mut input[..])"),
    ("net-shift", "input.copy_within(pos..used, 0);", ""),
    ("net-impl-Peer-prepare-io", "let n = receive(self.fd,", "let n = receive(self.fd ^ 1,"),
    ("journal-trim", "if !policy::live(entries.rows()[i].deadline, now)", "if policy::live(entries.rows()[i].deadline, now)"),
    ("journal-vacuum", "while b < cache.buckets.len() {\n        trim",
     "while b + 1 < cache.buckets.len() {\n        trim"),
    ("journal-impl-Journal-pack", "while i < entries.len() {\n            let e",
     "while i + 1 < entries.len() {\n            let e"),
    ("journal-impl-Journal-reset", "if self.floor == 0 { return true; }", "if self.floor <= 1 { return true; }"),
    ("journal-impl-Journal-spill-io", "if n == 0 { return true; }\n        if !crate::storage::write_all(fd, &self.pending)",
     "if n <= 1 { return true; }\n        if !crate::storage::write_all(fd, &self.pending)"),
    ("journal-impl-Journal-snapshot-io", "crate::storage::write_all(fd, &self.tag)",
     "crate::storage::write_all(fd ^ 1, &self.tag)"),
    ("journal-signature", "count as u8, owner as u8, WAYS as u8, 12", "owner as u8, count as u8, WAYS as u8, 12"),
    ("journal-impl-Journal-next_offset", "Some(self.synced + self.pending.len())", "Some(self.synced)"),
    ("cache-impl-Cache-new", "while i < BUCKETS {\n            buckets.push",
     "while i + 1 < BUCKETS {\n            buckets.push"),
    ("cache-placed", "else if bucket(&e.key) != b", "else if false"),
    ("cache-placed", "e.value.len() > MAX_VALUE", "e.value.len() >= MAX_VALUE"),
    ("cache-position", "h ^ (h >> 32)", "h ^ (h >> 31)"),
    ("cache-position", "(mixed >> 16) as u8", "(mixed >> 17) as u8"),
    ("prefix-impl-Prefix-new", "seed: hash(&bytes)", "seed: 0"),
    ("prefix-impl-Prefix-digest", "if self.bytes.as_slice() == prefix", "if true"),
    ("prefix-impl-Prefix-digest", "self.bytes.copy_from_slice(prefix);", ""),
    ("prefix-impl-Prefix-digest", "self.seed = h;", ""),
    ("siphash-rotl64", "(x << n) | (x >> (64 - n))", "(x << n) | (x >> (63 - n))"),
    ("siphash-sip_round", "v.v1 = rotl64(v.v1, 13);", "v.v1 = rotl64(v.v1, 17);"),
    ("siphash-absorb_word", "v.v3 ^= m;", "v.v2 ^= m;"),
    ("siphash-load_tail",
     "if rem >= 7 { b |= (bytes[start + 6] as u64) << 48; }",
     "if rem >= 7 { b |= (bytes[start + 5] as u64) << 48; }"),
    ("siphash-siphash24", "v.v2 ^= 0xff;", "v.v2 ^= 0xfe;"),
    ("siphash-bucket", "((h ^ (h >> 32)) as usize) & 4095", "((h ^ (h >> 31)) as usize) & 4095"),
    ("siphash-fingerprint",
     "let mixed = h ^ (h >> 32);\n    (((mixed >> 16) % 256) as u8).max(1)\n}",
     "let mixed = h ^ (h >> 32);\n    (((mixed >> 17) % 256) as u8).max(1)\n}"),
    ("cache-scrub_bytes", "buf[i] = 0;", "buf[i] = 1;"),
    ("cache-replace_vec", "dst.extend_from_slice(value);", ""),
    ("cache-impl-Key-new", "Self::Inline(data, bytes.len() as u8)", "Self::Inline(data, 0)"),
    ("cache-impl-Key-replace", "replace_vec(old, bytes);", ""),
    ("cache-impl-Key-as_slice", "(*n as usize).min(INLINE)", "(*n as usize).min(INLINE - 1)"),
    ("filter-control", "if deadline == 0 { 0 }", "if deadline == 1 { 0 }"),
    ("filter-refresh",
     "requires { specs.Indexed cells.now tags.old 0 }\n    ensures { specs.Indexed cells.now tags.new result }\n    ensures next { (now < result) ⊎ (now ≡ 18446744073709551615) }\n{\n    let mut next = u64::MAX;\n    let mut i = 0;\n    while i < cells.len() {\n        let deadline = cells[i].deadline;\n        if deadline <= now",
     "requires { specs.Indexed cells.now tags.old 0 }\n    ensures { specs.Indexed cells.now tags.new result }\n    ensures next { (now < result) ⊎ (now ≡ 18446744073709551615) }\n{\n    let mut next = u64::MAX;\n    let mut i = 0;\n    while i < cells.len() {\n        let deadline = cells[i].deadline;\n        if deadline < now"),
    ("filter-refresh",
     "requires { specs.Indexed cells.now tags.old 0 }\n    ensures { specs.Indexed cells.now tags.new result }\n    ensures next { (now < result) ⊎ (now ≡ 18446744073709551615) }\n{\n    let mut next = u64::MAX;\n    let mut i = 0;\n    while i < cells.len() {\n        let deadline = cells[i].deadline;\n        if deadline <= now { tags[i] = 0; }\n        else { next = next.min(deadline);",
     "requires { specs.Indexed cells.now tags.old 0 }\n    ensures { specs.Indexed cells.now tags.new result }\n    ensures next { (now < result) ⊎ (now ≡ 18446744073709551615) }\n{\n    let mut next = u64::MAX;\n    let mut i = 0;\n    while i < cells.len() {\n        let deadline = cells[i].deadline;\n        if deadline <= now { tags[i] = 0; }\n        else { next = next.max(deadline);"),
    ("policy-install", "entries.until = entries.until.min(deadline);\n    if i == entries.cells.len()", "if i == entries.cells.len()"),
    ("filter-candidate", "row.simd_eq(u8x16::splat(0))", "row.simd_eq(u8x16::splat(1))"),
    ("filter-impl-Bucket-mask",
     "// also use this method without first refreshing the index.\n        if now >= self.until { return 65535; }",
     "// also use this method without first refreshing the index.\n        "),
    ("filter-advance", "bits & (bits - 1)", "bits & (bits - 2)"),
    ("filter-impl-Bucket-peers", "if tag == 0 { return 65535; }", "if tag == 0 { return 0; }"),
    ("filter-impl-Bucket-remove", "self.tags.copy_within(i+1.., i);", ""),
    ("policy-install", "entries.tags[i] = filter::control(tag, deadline);\n    entries.until = entries.until.min(deadline);\n    if i == entries.cells.len()", "entries.until = entries.until.min(deadline);\n    if i == entries.cells.len()"),
    ("policy-retime", "entries.tags[i] = filter::control(tag, deadline);\n    entries.until = entries.until.min(deadline);\n    entries.cells[i].deadline = deadline;", "entries.tags[i] = filter::control(if tag == 2 { 3 } else { 2 }, deadline);\n    entries.until = entries.until.min(deadline);\n    entries.cells[i].deadline = deadline;"),
    ("policy-retime", "entries.until = entries.until.min(deadline);\n    entries.cells[i].deadline = deadline;", "entries.cells[i].deadline = deadline;"),
    ("filter-impl-KeyedBucket-erase", "self.cells[i].scrub();", ""),
    ("policy-erase", "entries.tags[i] = 0;", ""),
    ("cluster-version", "(count / 256) as u8", "(count / 512) as u8"),
    ("cluster-index", "port < base || port > last", "port < base || port >= last"),
    ("cluster-bounds", "(lo, end - 1)", "(lo, end - 2)"),
    ("cluster-hash_input", "&key[start..end]", "key"),
    ("cluster-impl-Topology-new", "let target = base as usize + i;", "let target = base as usize;",
     "grind only (cur.invariant.2, known.bounds-lo.ensures.lo, known.bounds-lo.ensures.hi,"),
    ("cluster-impl-Topology-redirect", "if target == self.owner", "if target <= self.owner"),
    ("cluster-impl-Topology-redirect", 'out.extend_from_slice(b"-MOVED ");', 'out.extend_from_slice(b"-ASK ");'),
    ("cluster-find", "Some(i) => start + i,", "Some(i) => i,"),
    ("cluster-key_slot", "extend16(crc, tag[i])", "extend16(crc, tag[i] ^ 1)"),
    ("checksum-xmodem", "0x1021", "0x1020", "x0 = eq_of_all_below 256"),
    ("checksum-extend16", "X0[(x >> 8) as usize]", "X0[(x % 256) as usize]"),
    ("delivery-local-io",
     "if !crate::frontier::publish(fd, batch, mark) { return false; }\n    send(replies, results);",
     "send(replies, results);\n    if !crate::frontier::publish(fd, batch, mark) { return false; }"),
    ("client-printable", "bytes[i] < 33", "bytes[i] < 32"),
    ("client-impl-Session-hello",
     'if crate::policy::same(args[1], b"3") { three = true; }\n            else if crate::policy::same(args[1], b"2") { three = false; }\n            else if signed(args[1]) { return',
     'if crate::policy::same(args[1], b"3") { three = false; }\n            else if crate::policy::same(args[1], b"2") { three = false; }\n            else if signed(args[1]) { return'),
    ("client-auth_dispatch", "if session.auth_required && !session.authed {", "if false {"),
    ("client-auth_dispatch", "out.extend_from_slice(NOAUTH);\n        return true;",
     "out.extend_from_slice(OK);\n        return true;"),
    ("client-check_pass", 'let user_ok = crate::policy::same(user, b"default");', "let user_ok = true;"),
    ("client-impl-Session-hello_auth",
     "if self.auth_required && !self.authed && !saw_auth {\n            out.extend_from_slice(NOAUTH);",
     "if false {\n            out.extend_from_slice(NOAUTH);"),
    ("client-impl-Session-control",
     "if self.auth_required {\n                self.authed = false;\n            }",
     "if false {\n                self.authed = false;\n            }"),
    ("client-impl-Session-control", "self.close = true;\n            return out.extend_from_slice(OK)",
     "return out.extend_from_slice(OK)"),
    ("client-impl-Session-control", "crate::cluster::key_slot(args[2])", "crate::cluster::key_slot(args[1])"),
    ("view-absent", 'out.extend_from_slice(b"_\\r\\n");', 'out.extend_from_slice(b"$-1\\r\\n");'),
    ("net-absent", "seen[token / 64] & mask == 0", "seen[token / 64] & mask != 0"),
    ("net-mark", "seen[token / 64] |= mask;", "seen[token / 64] ^= mask;"),
    ("net-merge", "if token < CLIENTS && absent(&seen, token) {", "if token < CLIENTS {"),
    ("net-merge", "while j < m && n < EVENTS", "while j + 1 < m && n < EVENTS"),
    ("net-impl-Peer-finish", "let full = total >= OUTPUT || self.more;", "let full = self.output.len() >= OUTPUT || self.more;"),
    ("net-deferred", 'word(f.args[1], b"SLOTS")', 'word(f.args[1], b"STATS")'),
    ("net-deferred", "f.used == remaining", "f.used <= remaining"),
    ("net-deferred", "t.slots.len() >= 16384", "t.slots.len() > 16384"),
    ("net-impl-Peer-segment", "let at = self.sent - self.output.len();", "let at = self.sent;"),
    ("net-chunk", "tail.len().min(OUTPUT)", "tail.len().min(OUTPUT - 1)"),
    ("net-consume",
     "borrowed arguments before dispatch, including on an arity change.\n    let mut request = Frame::blank();\n    let mut pos = 0;",
     "borrowed arguments before dispatch, including on an arity change.\n    let mut request = Frame::blank();\n    if bytes.len() == 44 { return (0, false, false, false); } let mut pos = 0;"),
    ("net-impl-Peer-process", "if pos != 0 { self.active = now; }", "if pos != 8192 { self.active = now; }"),
    ("net-pool", "free.push(cap - 1 - i);", "free.push(cap - 1);"),
    ("net-activate", "let Some(i) = free.pop() else { return true; };", "let Some(i) = free.pop() else { *next_id = 0; return true; };"),
    ("net-impl-Peer-new", "interest: READ,", "interest: WRITE,"),
    ("net-reap", "if p.expired(now, idle) {", "if !p.expired(now, idle) {"),
    ("net-reap", "peers[i] = None;\n        free.push(i);", "peers[i] = None;\n        free.push(0);"),
    ("net-reclaim", "reap(peers, free, i, now, idle);", "reap(peers, free, i, now, 0);"),
    ("net-admit", "attempts += 1;", "attempts += 1; free.push(0);"),
    ("net-serve",
     "if let Some(log) = &mut store.journal { log.maintain(); }\n        for j in 0..n {\n            rearm(ep, &mut peers, &mut free, events[j], actions[j]);",
     "if let Some(log) = &mut store.journal { log.maintain(); }\n        for j in 0..n {\n            rearm(ep, &mut peers, &mut free, events[j], actions[j]); free.push(0);"),
    ("net-rearm", "free.push(token);", "free.push(0);"),
    ("net-rearm", "peer.interest = next;", "peer.interest = next; peer.sent = 0;"),
    ("net-impl-Peer-expired", "now.saturating_sub(self.active) >= idle", "now.saturating_sub(self.active) > idle"),
    ("net-visit", "    peer.prepare(store, now, stats, pass_hash)\n}", "    peer.prepare(store, now, stats, pass_hash); peer.prepare(store, now, stats, pass_hash)\n}"),
    ("net-serve", "if !ok {\n            if let Some(log)", "let ok = true;\n        if !ok {\n            if let Some(log)"),
    ("net-turn-io", "let ok = flush(&mut store.journal, peers, &store.topology.slots, events, actions, size, positions, results);",
     "let mut early = [Reply { fd: 0, bytes: b\"\" }; EVENTS]; "
     "let len = queue(peers, &store.topology.slots, events, actions, size, &mut early, positions); "
     "delivery::readonly(b\"\", &early[..len], results); "
     "let ok = flush(&mut store.journal, peers, &store.topology.slots, events, actions, size, positions, results);"),
    ("net-coalesce", "if log.leader.is_some() { return true; }", "if log.leader.is_some() { return false; }"),
    ("net-gather", "passes < 3 &&", "passes <= 3 &&"),
    ("net-gather-io", "actions[j] = visit(peers, token,", "actions[j] = visit(peers, token ^ 1,"),
    ("net-collect-io", "mux::wait(ep, &mut extra, 0)", "mux::wait(ep, &mut extra, 1)"),
    ("mux-event", "(token / 256) as u8", "0"),
    ("mux-unpack", "256 * raw[offset + 1]", "255 * raw[offset + 1]"),
    ("mux-wait-io", "unpack(&raw, n as usize, events)", "unpack(&raw, 0, events)"),
    ("mux-register-io", "epoll_ctl_mod(ep, 3, fd,", "epoll_ctl_mod(ep, 3, fd ^ 1,"),
    ("mux-capacity", "limit.saturating_sub(16)", "limit.saturating_sub(15)"),
    ("net-resolve", "peer.finish(now, results[slot], journal, topology)",
     "peer.finish(now, results[slot ^ 1], journal, topology)"),
    ("net-settle", "positions[i] as usize, now, results", "positions[0] as usize, now, results"),
    ("net-turn-io", "    if !ok { return (size, false); }",
     "    if !ok { return (size, false); }\n    if let Some(j) = &mut store.journal { j.floor = 0; }"),
    ("net-turn-io", "    settle(events, size, actions, peers,", "    settle(events, 0, actions, peers,"),
    ("net-slot_for", "if before < after { before as u8 }", "if before < after { after as u8 }"),
    ("net-queue", "slot_for(prior, count)", "slot_for(prior, prior)"),
    ("net-ticket", "fd: peer.fd, bytes:", "fd: 0, bytes:"),
    ("net-ticket", "bytes: part", "bytes: &peer.output[..]"),
    ("net-flush-io", "delivery::issue(journal, &replies[..count], results)",
     "delivery::readonly(b\"\", &replies[..count], results); delivery::issue(journal, &[], &mut [])"),
    ("delivery-issue-io", "return active.commit(replies, results);",
     "readonly(b\"\", replies, results); return active.commit(&[], &mut []);"),
    ("quorum-impl-Owner-barrier", "if !enough(accepted) { return false; }", ""),
    ("frontier-inspect-io", "crate::storage::fgetxattr_retry(fd, NAME",
     "crate::storage::fgetxattr_retry(fd ^ 1, NAME"),
    ("frontier-mark-io", "crate::storage::fsetxattr_retry(fd, NAME, &encode(end), 0)",
     "crate::storage::fsetxattr_retry(fd, NAME, &encode(end - 1), 0)"),
    ("frontier-page-io", "crate::storage::pread_all(dst, check, at)",
     "crate::storage::pread_all(dst ^ 1, check, at)"),
    ("frontier-copy-io", "    while at < total {", "    while at + 1 < total {"),
    ("frontier-append-io", "crate::delivery::local(fd, batch, end", "crate::delivery::local(fd ^ 1, batch, end"),
    ("split-owner", "(p.first as usize + j)", "(p.first as usize + 0)"),
    ("split-route", "Some(policy::owner(slot, p.count))", "Some(policy::owner(slot, p.input))"),
    ("split-select", "if ids[i] == child", "if ids[i] != child"),
    ("split-append", "&e.value, e.deadline, tag, false", "&e.value, u64::MAX, tag, false"),
    ("split-same_row", "!policy::same(&x.value, &y.value)", "false"),
    ("split-install", "origin.end() != end ||", ""),
    ("split-install-io", r'b"ratdis.wal\0", mode)', r'b"ratdis.wal\0", 0)'),
    ("reshape-parents", "let b = policy::owner(hi as u16, old);", "let b = policy::owner(lo as u16, old);"),
    ("reshape-parents", "old >= new ||", "old > new ||"),
    ("reshape-project_piece", "split::project(source, ids, p, child)", "split::project(source, ids, p, child ^ 1)"),
    ("reshape-join_row", "if left.len() + right.len() > WAYS { return None; }", ""),
    ("reshape-join_row", "while j < right.len() {", "while j + 1 < right.len() {"),
    ("reshape-combine", "join_row(left.buckets[b].rows(), right.buckets[b].rows())?",
     "join_row(left.buckets[b].rows(), left.buckets[b].rows())?"),
    ("reshape-measure", "if count > WAYS {", "if count >= WAYS {"),
    ("journal-impl-Journal-publish_child-io", "scratch, 1).is_some()", "scratch, 0).is_some()"),
    ("journal-impl-Journal-publish_child-io", "split::install(parent, fd, self.synced, count, child,",
     "split::install(parent ^ 1, fd, self.synced, count, child,"),
    ("journal-impl-Journal-publish_restart-io", "owner, self.floor, cache, blank, scratch, 0)",
     "owner, self.floor, cache, blank, scratch, 1)"),
    ("journal-impl-Journal-condense", "vacuum(cache, at);", ""),
    ("journal-threshold", "after.saturating_add(compact / 2)", "after.saturating_add(compact / 3)"),
    ("storage-recognized", "if size > limit { return false; }", ""),
    ("storage-swap-io", "swap_with(dir, file, stage, target, 0)", "swap_with(dir, file, stage, target, 1)"),
    ("frontier-create-io", "if !mark(fd, HEADER) { return false; }", ""),
    ("frontier-create-io", r'b"ratdis.wal\0", 1)', r'b"ratdis.wal\0", 0)'),
    ("storage-write_all-io", "let n = linux::write(fd, &bytes[sent..]);",
     "let n = linux::write(fd, bytes);"),
    ("storage-write_all-io", "let n = linux::write(fd, &bytes[sent..]);\n        if n == -4 {",
     "let n = linux::write(fd, &bytes[sent..]);\n        if n == -5 {"),
    ("storage-write_all-io", "sent += n as usize;\n        retries = 0;",
     "sent += left;\n        retries = 0;"),
    ("storage-pread_all-io", "let n = linux::pread64(fd, &mut bytes[got..], offset + got);",
     "let n = linux::pread64(fd, &mut bytes[got..], offset);"),
    ("storage-pread_all-io", "let n = linux::pread64(fd, &mut bytes[got..], offset + got);\n        if n == -4 {",
     "let n = linux::pread64(fd, &mut bytes[got..], offset + got);\n        if n == -5 {"),
    ("storage-pread_all-io", "got += n as usize;\n        retries = 0;",
     "got += left;\n        retries = 0;"),
    ("storage-fsync_retry-io", "let n = linux::fsync(fd);\n        if n == -4 && retries < MAX_EINTR {",
     "let n = linux::fsync(fd);\n        if n == -5 && retries < MAX_EINTR {"),
    ("storage-fdatasync_retry-io", "let n = linux::fdatasync(fd);\n        if n == -4 && retries < MAX_EINTR {",
     "let n = linux::fdatasync(fd);\n        if n == -5 && retries < MAX_EINTR {"),
    ("storage-fsetxattr_retry-io", "let n = linux::fsetxattr(fd, name, Some(value), value.len(), flags);\n        if n == -4 && retries < MAX_EINTR {",
     "let n = linux::fsetxattr(fd, name, Some(value), value.len(), flags);\n        if n == -5 && retries < MAX_EINTR {"),
    ("storage-fgetxattr_retry-io", "let n = linux::fgetxattr(fd, name, buf);\n        if n == -4 && retries < MAX_EINTR {",
     "let n = linux::fgetxattr(fd, name, buf);\n        if n == -5 && retries < MAX_EINTR {"),
    ("storage-renameat2_retry-io", "let n = linux::renameat2(dir, stage, dir, target, flags);\n        if n == -4 && retries < MAX_EINTR {",
     "let n = linux::renameat2(dir, stage, dir, target, flags);\n        if n == -5 && retries < MAX_EINTR {"),
    ("storage-swap_with-io", "    if !fsync_retry(file) { return false; }", ""),
    ("storage-swap_with-io", "    fsync_retry(dir)", "    true"),
    ("storage-swap_with-io", "renameat2_retry(dir, stage, target, flags)",
     "renameat2_retry(dir, target, stage, flags)"),
    ("frontier-renew_at-io", "if !mark(dst, end) { return false; }", ""),
    ("frontier-encode", "end as u32", "end as u32 ^ 1"),
    ("frontier-decode", "end > length", "end > length + 1"),
    ("frontier-publish-io", "crate::storage::fsync_retry(fd)", "crate::storage::fsync_retry(fd ^ 1)"),
    ("frontier-publish-io", "if !crate::policy::persist(fd, batch)", "if false"),
    ("journal-impl-Journal-stage", "b * WAYS + i", "b * WAYS + i + 1"),
    ("journal-impl-Journal-observe", "self.floor = now;", "self.floor = now - 1;"),
    ("journal-seal", "let header_crc = crc(&head[..24]);", "let header_crc = crc(&head[..20]);"),
    ("journal-decode", "    Some(Record { cell, deadline, k, v, checksum })", "    None"),
    ("journal-decode", "let k = read_u16(head, 16)", "let k = read_u16(head, 18)"),
    ("journal-restore", "*floor = deadline;", "*floor = deadline - 1;"),
    ("journal-restore", "(*floor != 0 || entries[i].deadline > i64::MAX as u64)", "*floor != 0"),
    ("journal-restore", "(*floor != 0 || entries[i].deadline > i64::MAX as u64)",
     "entries[i].deadline > i64::MAX as u64"),
    ("journal-restore", "(*floor != 0 || entries[i].deadline > i64::MAX as u64)", "true"),
    ("journal-replay-io", "    Some(floor)\n}", "    Some(0)\n}"),
    ("journal-replay-io", "if !crate::storage::pread_all(fd, &mut scratch[..n], base + at) { return None; }\n        let used = window(",
     "if !crate::storage::pread_all(fd, &mut scratch[..n], base + at) { return None; }\n        if n == 65536 { return None; }\n        let used = window("),
    ("journal-window", "if !belongs(&x, count, owner) || !restore", "if !belongs(&x, 1, 0) || !restore"),
    ("journal-window", "let mut pos = 0;\n    loop {\n        let x = inspect(",
     "let mut pos = 0;\n    if bytes.len() == 65536 { return None; }\n    loop {\n        let x = inspect("),
    ("journal-inspect", "if size > bytes.len()", "if size >= bytes.len()"),
    ("journal-crc", "extend32(state, bytes[i])", "extend32(state, bytes[i] ^ 1)"),
    ("checksum-castagnoli", "0x82f63b78", "0x82f63b79", "c0 = eq_of_all_below 256"),
    ("checksum-pack", "[a, b, c, d]", "[a, c, b, d]", "pack_crc q.s q.a q.b q.c q.d"),
    ("checksum-four", "C1[c0]", "C0[c0]", "grind (read_table, eq)"),
    ("checksum-eight", "C7[a0]", "C6[a0]", "grind (read_table, eq)"),
    ("checksum-tag8", "X5[c as usize]", "X5[d as usize]", "grind (read_table, eq, upper)"),
    ("checksum-extend32", "C0[(x % 256) as usize]", "C0[(x % 255) as usize]"),
    ("consensus-majority", "(b && c)", "(b || c)"),
    ("consensus-grant", "next > promised", "next >= promised"),
    ("consensus-grant", "next - promised <= 1048576", "next - promised <= 1048577"),
    ("consensus-newer", "x.bytes > y.bytes", "x.bytes >= y.bytes"),
    ("consensus-follows", "promised == start.term", "promised >= start.term"),
    ("consensus-replace", "newer(next, old)", "true"),
    ("clock-decode", "nanos / 1000000;", "nanos / 10000000;"),
    ("clock-sample-io", "linux::clock_gettime(id,", "linux::clock_gettime(0,"),
    ("clock-impl-Clock-start", "epoch: floor.max(wall)", "epoch: wall"),
    ("clock-impl-Clock-now-io", "boot < self.boot ||", "boot <= self.boot ||"),
    ("clock-impl-Clock-now-io", "self.boot = boot;", "self.boot = self.boot;"),
    ("command-short", "name[2], 0]) | 0x202020", "name[2], 0]) | 0x202000"),
    ("command-plan", "let set = code == 0x746573;", "let set = code == 0x746567;"),
    ("kv-access", "request.flags.nx || request.flags.xx || request.flags.keep",
     "request.flags.nx || request.flags.xx"),
    ("command-word", "input.eq_ignore_ascii_case(keyword)", "input == keyword"),
    ("view-present", "View::Length => integer(out, value.len())", "View::Length => integer(out, 0)"),
    ("view-time", "ms % 1000 >= 500", "ms % 1000 > 500"),
    ("view-time", "deadline - now", "deadline"),
    ("command-extra", "View::Value, true,", "View::Value, false,"),
    ("command-extra", 'word(name, b"TTL")', 'word(name, b"TTX")'),
    ("command-plan_other", "if args[1].len() > MAX_KEY { return Plan::Reply(SIZE); }", "if args[1].len() >= MAX_KEY { return Plan::Reply(SIZE); }"),
    ("command-plan", "delete: del || past_set,", "delete: !del,"),
    ("setopt-step", 'keyword(item, b"EX")', 'keyword(item, b"PX")'),
    ("setopt-step", "if state.flags.xx { return None; }", ""),
    ("setopt-step", "state.flags.get = true;", "state.flags.get = false;"),
    ("setopt-step", "if state.index == i", "if state.index > i"),
    ("setopt-settings", "text, p.seconds", "text, !p.seconds"),
    ("setopt-parse", "if p.index >= f.count", "if p.index > f.count"),
    ("kv-blocked", "flags.nx && hit", "flags.nx && !hit"),
    ("kv-decide", "active.deadline = d;", "active.deadline = u64::MAX;"),
    ("kv-access", "if set && !q.flags.get", "if set"),
    ("command-plan", "if key.len() > MAX_KEY || (set && args[2].len() > MAX_VALUE)", "if key.len() >= MAX_KEY || (set && args[2].len() > MAX_VALUE)"),
    ("command-impl-Store-execute", "if self.topology.redirect(action.key, out)",
     "if self.topology.redirect(action.value, out)"),
    ("command-expiration", "let ttl = positive(text)?;", "if seconds { return None; } let ttl = positive(text)?;"),
    ("command-positive", "ttl.checked_mul(10)", "ttl.checked_mul(11)"),
    ("resp-parse", "if count == 0 { return Err(Malformed); }", "if count <= 1 { return Err(Malformed); }"),
    ("resp-number", "if i >= bytes.len() { return Err(Partial); }",
     "if i >= bytes.len() || limit == 5 { return Err(Partial); }"),
    ("resp-bulk", "out.push(b'$');", "out.push(b'*');"),
    ("resp-bulk", "b'0' + (n / 10) as u8", "b'1' + (n / 10) as u8"),
    ("resp-number", "n = n * 10", "n = n * 11"),
    ("resp-parse", "    *out = frame;", "    *out = Frame::blank();"),
    ("resp-parse", "if end + 2 > bytes.len() { return Err(Partial); }",
     "if end + 2 > bytes.len() { out.count = 0; return Err(Partial); }"),
    ("resp-parse", "count, used: pos", "count, used: 0"),
    ("resp-parse", "args[i] = &bytes[pos..end]", "args[i] = &bytes[..end]"),
    ("resp-lead", "0x0a0d33240a0d322a", "0x0a0d34240a0d322a"),
    ("resp-scan", "0x46464646", "0x45464646"),
    ("resp-scan", "pairs.wrapping_mul(100)", "pairs.wrapping_mul(101)"),
    ("resp-digits", "(width > 1 && a == b'0')", "false"),
    ("resp-payload", "end + 2 > INPUT ||", "end + 1 > INPUT ||"),
    ("resp-common", "let name = &bytes[8..11]", "let name = &bytes[9..11]",
     "known.checked_subslice-name.ensures.picks"),
    ("kv-moment", "if !hit && i < entries.len()", "if hit && i < entries.len()"),
    ("kv-save", "!write || j.stage(b, i, key, value, deadline)", "true"),
    ("kv-save", "if !j.space(need)", "if !j.space(need.saturating_sub(28))"),
    ("kv-access", "policy::install(entries, i, q.key, q.value, q.deadline, tag, hit);", ""),
    ("kv-access", "e.value.as_slice()", "e.key.as_slice()"),
    ("kv-access", "policy::erase(entries, i);", ""),
    ("policy-extent", "if end > available {", "if end > available + 1 {"),
    ("policy-extent", "if !valid || at < HEADER", "if at < HEADER"),
    ("policy-persist-io", "crate::storage::fdatasync_retry(fd)", "true"),
    ("policy-persist-io", "if !crate::storage::write_all(fd, batch) { return false; }",
     "if !crate::storage::write_all(fd, &batch[..0]) { return false; }"),
    ("policy-live", "now < deadline\n}", "now <= deadline\n}"),
    ("policy-owner", "* count as u32 / 16384", "* count as u32 / 16385"),
    ("policy-valid_bucket", "if hit { return false; }", "if hit && i == 0 { return false; }"),
    ("policy-valid_bucket", "if entries.len() > WAYS {", "if entries.len() >= WAYS {"),
    ("policy-probe", "if !expired {", "if true {"),
    ("policy-probe", "e.key.as_slice() == key", "e.key.len() == key.len()"),
    ("policy-probe", "while i < limit {", "while i <= limit {"),
    ("policy-deadline", "delta = amount * 1000;", "delta = amount * 100;"),
    ("policy-install", "crate::cache::replace_vec(&mut e.value, value);", "crate::cache::replace_vec(&mut e.value, key);"),
    ("policy-install", "        crate::cache::replace_vec(&mut e.value, value);\n        e.deadline = deadline;", "        e.deadline = deadline;"),
    ("policy-install", "        if !hit {", "        if false {"),
    ("policy-erase", "entries.cells[i].scrub();", "entries.cells[i].deadline = 1;"),
    ("collections-check_header",
     "if bytes[1] != VERSION { return Err(Error::Malformed); }",
     "if bytes[1] > VERSION { return Err(Error::Malformed); }"),
    ("collections-check_header",
     "if tag != expected_tag { return Err(Error::WrongType); }",
     "if tag == 0 { return Err(Error::WrongType); }"),
    ("collections-write_blob",
     "if MAX_VALUE - out.len() < 2 || data.len() > MAX_VALUE - out.len() - 2 {",
     "if MAX_VALUE - out.len() < 1 || data.len() > MAX_VALUE - out.len() - 1 {"),
    ("collections-read_blob",
     "if n > bytes.len() - body {",
     "if n > bytes.len() - body + 1 {"),
    ("collections-score_to_key",
     "if s.neg { MIN_MAG - s.mag } else { MIN_MAG + s.mag }",
     "if s.neg { MIN_MAG - s.mag } else { MAX_MAG + s.mag }"),
    ("collections-score_from_key",
     "Score { neg: true, mag: MIN_MAG - k }",
     "Score { neg: true, mag: MAX_MAG - k }"),
    ("collections-add_int",
     "if a.mag > limit - b.mag { return Err(Error::Overflow); }",
     "if a.mag > limit - b.mag + 1 { return Err(Error::Overflow); }"),
    ("collections-range_bounds",
     "if stop.neg && stop.mag > len_u { return (0, 0); }",
     "if stop.neg && stop.mag > len_u + 1 { return (0, 0); }"),
    ("collections-index_pos",
     "if index.mag > 0 && index.mag <= len as u64 {",
     "if index.mag > 0 && index.mag <= len as u64 + 1 {"),
    ("collections-encode_hash",
     "write_header(&mut out, TAG_HASH, entries.len() as u16);",
     "write_header(&mut out, TAG_LIST, entries.len() as u16);"),
    ("siphash-locate",
     "((mixed as usize) & 4095, (((mixed >> 16) % 256) as u8).max(1))",
     "((mixed as usize) & 4095, ((mixed >> 16) % 256) as u8)"),
    ("filter-impl-KeyedBucket-evict_slot",
     "let v = (self.clock & 15) as usize;\n        self.clock = ((v as u8) + 1) & 15;\n        v",
     "let v = (self.clock & 15) as usize;\n        self.clock = ((v as u8) + 1) & 31;\n        v"),
    ("filter-impl-KeyedBucket-install",
     "self.tags[i] = control(tag, deadline);\n        self.until = self.until.min(deadline);\n        if i == self.cells.len() {",
     "self.tags[i] = control(tag ^ 1, deadline);\n        self.until = self.until.min(deadline);\n        if i == self.cells.len() {"),
    ("cache-impl-Cache-locate_any",
     "Some((k0, k1)) => crate::siphash::locate(k0, k1, key),",
     "Some((k0, k1)) => crate::siphash::locate(k1, k0, key),"),
    ("volatile-access",
     "bucket.install(v, q.key, q.value, q.deadline, tag, false);",
     "bucket.install(v, q.key, q.value, q.deadline, tag ^ 1, false);"),
    ("volatile-put_one",
     "bucket.install(i, key, val, u64::MAX, tag, hit);",
     "bucket.install(i, key, val, u64::MAX, tag, true);"),
    ("coll_live-store_value",
     "bucket.install(v, key, encoded, u64::MAX, tag, false);",
     "bucket.install(v, key, encoded, u64::MAX, tag ^ 1, false);"),
    ("coll_live-store_value",
     "bucket.install(i, key, encoded, deadline, tag, hit);",
     "bucket.install(i, key, encoded, deadline, tag, true);"),
    ("coll_live-is_collection",
     '|| word(name, b"ZCARD")',
     '|| word(name, b"PING")'),
    ("coll_live-decode_set_zset",
     "let err = if c != 2 { Some(b\"-ERR wrong number of arguments for 'zcard' command\\r\\n\".as_slice()) } else { None };",
     "let err = if c != 2 { Some(b\"\".as_slice()) } else { None };"),
    ("coll_live-dispatch",
     "if key.len() > MAX_KEY {",
     "if key.len() > MAX_KEY + 1 {"),
    ("coll_live-is_keyspace",
     'word(name, b"RENAME") || word(name, b"RENAMENX")',
     'word(name, b"PING") || word(name, b"RENAMENX")'),
    ("coll_live-rename_read_src",
     "if val.len() > MAX_VALUE || (dl > 9223372036854775807 && dl != u64::MAX) {\n        out.extend_from_slice(command::SIZE);\n        return None;",
     "if dl > 9223372036854775807 && dl != u64::MAX {\n        out.extend_from_slice(command::SIZE);\n        return None;"),
    ("coll_live-rename_same",
     "bucket.install(src_i, dst, val.as_slice(), dl, dst_tag, false);",
     "bucket.install(src_i, dst, val.as_slice(), dl, dst_tag ^ 1, false);"),
    ("collections-ltrim",
     "    let mut kept = Vec::new();\n    let mut i = lo;\n    while i < hi {",
     "    let mut kept = Vec::new();\n    let mut i = lo;\n    while i <= hi {"),
    ("collections-zrevrange",
     "let idx = entries.len() - 1 - i;",
     "let idx = entries.len() - i;"),
]


def proof_failure(package, function, output):
    """Match only an unsolved goal for this function or its explicit witness.

    The compiler cites proofs/Lib.antt instead of the function when a handwritten
    proof fails. A missing field after changing the shape of a call, an unknown
    name, a parse failure or an error in a different witness is inconclusive.
    """
    if f"error: `{function}` has goals" in output:
        return True
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    proofs = (package / "proofs" / "Lib.antt").read_text().splitlines()
    for error in re.split(r"(?m)^error: ", text)[1:]:
        if not any(phrase in error for phrase in (
                "`grind` found no proof", "`grind` builds no proof here",
                "the goal fails", "the two types differ",
                "the two types first differ where", "computed as far as they go, the two types are",
                "expected type `", "expected a proof of `")):
            continue
        position = re.search(r"--> (?:[^\n]*?/)?proofs/Lib\.antt:(\d+):\d+", error)
        if position is None:
            continue
        line = int(position[1]) - 1
        if not 0 <= line < len(proofs):
            continue
        # The cited line must lie in this goal's body. Exclude imports and
        # signatures, which also name the target after an edit deletes a call.
        for previous in reversed(proofs[:line + 1]):
            if previous.startswith("pub ") or previous.startswith("from "):
                break
            if previous.startswith(function + "-") and " known" in previous and previous.endswith(" ="):
                return True
    return False


def batches(bugs, limit=8):
    """Balance independent modules over the minimum number of batches."""
    modules = {}
    for bug in bugs:
        modules.setdefault(bug[0].split("-")[0], []).append(bug)
    if not modules:
        return []
    count = max(max(map(len, modules.values())), (len(bugs) + limit - 1) // limit)
    groups = [[] for _ in range(count)]
    for items in sorted(modules.values(), key=len, reverse=True):
        # Distinct files per pass. Mutations never see another mutation
        # of their own source file or reuse a diagnostic from that file.
        groups.sort(key=len)
        for batch, bug in zip(groups, items):
            batch.append(bug)
    return groups


SPEC_CONTROLS = (
    ("main-guarantee", "src/main.rt",
     "    spec { λ run. limited_to (λ _. specs.service) this-clauses run }", "",
     ("Guarantee.antt", "entry = refl", "main-guarantee"),
     "stale program guarantee control",
     "missing rejection for unrestricted main",
     "rejected deletion of main effect contract"),
    ("recovery-prefix", "specs/Recovery.antt",
     "(leb (width r) n) (r ∷ complete", "(leb (width r) (n + 1)) (r ∷ complete",
     ("Recovery.antt", "prefix (r ∷ rs) n ="),
     "stale model control",
     "missing rejection for premature recovery",
     "rejected one-byte-short record in recovery model"),
    ("recovery-fits", "specs/Recovery.antt",
     "size (complete rs n) ≤ n", "size (complete rs n) + 1 ≤ n",
     ("Recovery.antt", "fits"),
     "stale recovery fits control",
     "missing rejection for invalid recovery fits bound",
     "rejected impossible fits bound in recovery model"),
    ("codec-skip", "specs/Codec.antt",
     "decode fuel (offset + declared bytes) (drop (declared bytes) bytes)",
     "decode fuel (offset + declared bytes) (drop (declared bytes + 1) bytes)",
     ("Codec.antt", "short_tail offset r tail n valid.0"),
     "stale byte recovery control",
     "missing rejection for skipping a byte during replay",
     "rejected one-byte skip between encoded records"),
    ("store-bridge-offset", "specs/Store.antt",
     "staged ++ encoded (j.synced + length staged) r",
     "staged ++ encoded (j.synced + length staged + 1) r",
     ("Bridge.antt", "trace.1.2, length-append, append-nil"),
     "stale live-to-replay control",
     "missing rejection for wrong offset in live log",
     "rejected one-byte shift between live and replay offsets"),
    ("store-bridge-reuse", "specs/Store.antt",
     "&& (ltb 0 deadline || same_key old.key key)",
     "&& same_key old.key key",
     ("Bridge.antt", "old, found, inside, live, writes, choice.5, pos", "`grind` found no proof"),
     "stale clock and overwrite control",
     "missing rejection for reuse without a persisted clock",
     "rejected cross-key reuse ahead of the durable floor"),
    ("bindings-write", "specs/Bindings.antt",
     "(cond (permitted q old) (Some e) old)", "(Some e)",
     ("Bindings.antt", "inl st ↦ grind only st", "`grind` found no proof"),
     "stale control for unconditional write in the register model",
     "missing rejection for unconditional write in the register model",
     "rejected unconditional write in the register model"),
    ("keyhistory-expired", "specs/KeyHistory.antt",
     "ltb now e.deadline", "ltb 0 e.deadline",
     ("KeyHistory.antt", "(was.0, grind only valid, was.2, was.3, was.4)", "`grind` found no proof"),
     "stale control for resurrection of an expired register",
     "missing rejection for resurrection of an expired register",
     "rejected resurrection of an expired register"),
)


def parse_shard(spec):
    """Parse a 1-indexed 'K/N' shard selector."""
    match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", spec)
    if match is None:
        raise ValueError(f"invalid shard {spec!r}; expected K/N with 1 <= K <= N")
    index, total = int(match[1]), int(match[2])
    if index > total:
        raise ValueError(f"invalid shard {spec!r}; expected 1 <= K <= N")
    return index, total


def shard_plan(bugs, shard, total, *, spec_controls=SPEC_CONTROLS, focused=True):
    """Select the round-robin slice of code batches and spec controls for shard/total."""
    if total < 1 or not 1 <= shard <= total:
        raise ValueError(f"invalid shard {shard}/{total}; expected 1 <= K <= N")
    all_batches = batches(bugs) if focused else [[bug] for bug in bugs]
    selected_batches = [b for i, b in enumerate(all_batches) if i % total == shard - 1]
    selected_specs = [c for i, c in enumerate(spec_controls) if i % total == shard - 1]
    return selected_batches, selected_specs


def trial(run, package, bugs):
    originals = {}
    try:
        for fn, old, wrong, *_ in bugs:
            path = package / "src" / (fn.split("-")[0] + ".rt")
            if path in originals:
                raise ValueError(f"duplicate module in one trial: {path}")
            clean = originals[path] = path.read_text()
            if clean.count(old) != 1:
                raise SystemExit(f"stale negative control: {old!r}")
            path.write_text(clean.replace(old, wrong))
        targets = [b[0] for b in bugs]
        return run(package, targets if len(targets) > 1 else targets[0])
    finally:
        for path, clean in originals.items():
            path.write_text(clean)


def check_code(run, package, bugs, *, focused, groups=None):
    failures = []
    if groups is None:
        groups = batches(bugs) if focused else ([bug] for bug in bugs)
    for batch in groups:
        result = trial(run, package, batch)
        for bug in batch:
            fn, _, wrong, *where = bug
            answer = result
            if len(batch) > 1:
                # --no-callees uses the other functions' unchanged contracts.
                # Require a separate named witness for every body. A failed
                # command, a type error elsewhere or a truncated log cannot
                # stand in for an individual rejection.
                if (not answer.returncode or not proof_failure(package, fn, answer.stdout)
                        or (where and where[0] not in answer.stdout)):
                    print(f"checking {fn} again in isolation", flush=True)
                    answer = trial(run, package, [bug])
            matched = where[0] in answer.stdout if where else proof_failure(package, fn, answer.stdout)
            if answer.returncode == 0 or not matched:
                print(answer.stdout[-5000:])
                failures.append(f"missing rejection for {fn}: {wrong!r}")
                print(failures[-1], flush=True)
                continue
            print(f"rejected {fn}: {wrong!r}", flush=True)
    return failures


def check_specs(run, package, controls):
    for _, relpath, old, replacement, required, stale, missing, rejected in controls:
        path = package / relpath
        original = path.read_text()
        if original.count(old) != 1:
            raise SystemExit(stale)
        try:
            path.write_text(original.replace(old, replacement))
            result = run(package)
        finally:
            path.write_text(original)
        if result.returncode == 0 or any(needle not in result.stdout for needle in required):
            print(result.stdout[-3000:])
            raise SystemExit(missing)
        print(rejected, flush=True)


def challenge(run, source, scratch, *, focused=False, shard=None):
    if shard is None:
        code_batches, spec_controls = shard_plan(BUGS, 1, 1, focused=focused)
    else:
        index, total = shard
        code_batches, spec_controls = shard_plan(BUGS, index, total, focused=focused)
        print(
            f"running shard {index}/{total}: "
            f"{sum(len(b) for b in code_batches)} code controls in {len(code_batches)} batches, "
            f"{len(spec_controls)} spec controls",
            flush=True,
        )
    with tempfile.TemporaryDirectory(dir=scratch, prefix="check_") as directory:
        package = Path(directory)
        for name in ["src", "proofs", "specs"]:
            if (source / name).is_dir():
                shutil.copytree(source / name, package / name)
        shutil.copy(source / "BUILD.bazel", package)
        failures = check_code(run, package, BUGS, focused=focused, groups=code_batches)
        check_specs(run, package, spec_controls)
        if failures:
            raise SystemExit("\n".join(failures))


def bazel(package, function=None, *, focused=False):
    flags = []
    if cache := os.environ.get("RATDIS_BAZEL_CACHE"):
        flags.append(f"--disk_cache={cache}")
    target = f"//{package.name}:ratdis"
    if focused and function:
        # The positive build always checks the full verdict first. For the
        # mutant, ask the same solver to reject the specific changed item.
        # Model mutations and any ambiguous diagnostic get a full rebuild.
        names = function if isinstance(function, list) else [function]
        selectors = [arg for name in names for arg in ("--only", name.removesuffix("-io"))]
        result = subprocess.run(["bazel", "run", "--color=no", "--jobs=2", *flags,
                                 target + ".dev", "--", *selectors, "--no-callees"],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if isinstance(function, list) or (result.returncode and proof_failure(package, function, result.stdout)):
            return result
        print(f"checking {function} again with a full build", flush=True)
    return subprocess.run(["bazel", "build", "--color=no", "--jobs=2", *flags, target],
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--focused", action="store_true",
                        help="group code trials by distinct module and retry ambiguous results in isolation")
    parser.add_argument("--shard", metavar="K/N",
                        help="run only 1-indexed shard K of N across code batches and spec controls")
    args = parser.parse_args()
    shard = None
    if args.shard is not None:
        try:
            shard = parse_shard(args.shard)
        except ValueError as exc:
            parser.error(str(exc))
    challenge(
        lambda *params: bazel(*params, focused=args.focused),
        Path.cwd(),
        Path.cwd(),
        focused=args.focused,
        shard=shard,
    )
