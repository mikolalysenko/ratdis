"""Tests for BLAKE2s-256 shared-secret voter RPC authentication (--auth-file)."""
import hashlib
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time
import unittest

from test_journal import crc32c
from test_recovery import encode
from votes import APPEND, FETCH, HEAD, INSPECT, INSTALL, OK, PREPARE, Voter, bootstrap, read_exact, wal
from wire import Client, SERVER, port_number, running

DIR_C2S = 1
DIR_S2C = 2
KIND_SESSION = 0x01
KIND_S_HELLO = 0x02
KIND_HDR = 0x10
KIND_BODY = 0x20


def blake2s_mac(key: bytes, data: bytes) -> bytes:
    return hashlib.blake2s(data, digest_size=32, key=key).digest()


def derive_session(key: bytes, identity_bytes: bytes, c_nonce: bytes, s_nonce: bytes) -> bytes:
    return blake2s_mac(key, bytes([KIND_SESSION]) + identity_bytes[:19] + c_nonce + s_nonce)


def server_proof(skey: bytes, c_nonce: bytes, s_nonce: bytes) -> bytes:
    return blake2s_mac(skey, bytes([DIR_S2C, KIND_S_HELLO]) + c_nonce + s_nonce)


def header_tag(skey: bytes, direction: int, seq: int, hdr: bytes) -> bytes:
    return blake2s_mac(skey, bytes([direction, KIND_HDR]) + struct.pack("<Q", seq) + hdr)


def body_tag(skey: bytes, direction: int, seq: int, hdr: bytes, body: bytes) -> bytes:
    return blake2s_mac(skey, bytes([direction, KIND_BODY]) + struct.pack("<Q", seq) + hdr + body)


def write_key(path: Path, data: bytes, mode: int = 0o600) -> Path:
    path.write_bytes(data)
    os.chmod(path, mode)
    return path


class AuthClient:
    """Independent Python implementation of the authenticated voter RPC protocol."""

    def __init__(self, voter: Voter, key: bytes, *, verify_server: bool = True, timeout: float = 3.0):
        self.voter = voter
        self.key = key
        self.sock = socket.create_connection(("127.0.0.1", voter.port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.tx = 0
        self.rx = 0
        c_nonce = os.urandom(32)
        self.sock.sendall(c_nonce)
        reply = read_exact(self.sock, 64)
        s_nonce, s_proof = reply[:32], reply[32:]
        id_prefix = voter.packet(0)[:19]
        self.skey = derive_session(key, id_prefix, c_nonce, s_nonce)
        if verify_server:
            expected = server_proof(self.skey, c_nonce, s_nonce)
            if s_proof != expected:
                self.close()
                raise ValueError("server proof mismatch")

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def send_frame(self, op, promise=0, point=(0, 0, 16), body=b"", *,
                   checksum=None, hdr_override=None, tag_override=None,
                   body_tag_override=None, direction=DIR_C2S, seq_override=None):
        pkt = self.voter.packet(op, promise=promise, point=point, body=body, checksum=checksum)
        hdr = hdr_override if hdr_override is not None else pkt[:60]
        seq = self.tx if seq_override is None else seq_override
        tag = tag_override if tag_override is not None else header_tag(self.skey, direction, seq, hdr)
        self.sock.sendall(hdr + tag)
        if seq_override is None:
            self.tx += 1
        if body:
            btag = (body_tag_override if body_tag_override is not None
                    else body_tag(self.skey, direction, seq, hdr, body))
            self.sock.sendall(body + btag)
        return hdr, tag

    def recv_frame(self, expect_body: bool = False):
        wire = read_exact(self.sock, 92)
        hdr, tag = wire[:60], wire[60:]
        expected = header_tag(self.skey, DIR_S2C, self.rx, hdr)
        if tag != expected:
            raise ValueError("reply header MAC mismatch")
        self.rx += 1
        fields = HEAD.unpack(hdr)
        if crc32c(hdr[:-4]) != fields[-1] or fields[:5] != self.voter.identity():
            raise ValueError("mismatching reply envelope")
        code, promised, term, gen, size, busy = fields[5:11]
        data = b""
        if expect_body and code == OK:
            data = read_exact(self.sock, size)
            btag = read_exact(self.sock, 32)
            ebtag = body_tag(self.skey, DIR_S2C, self.rx - 1, hdr, data)
            if btag != ebtag:
                raise ValueError("reply body MAC mismatch")
        return code, promised, (term, gen, size), busy, data

    def ask(self, op, *args, **kw):
        self.send_frame(op, *args, **kw)
        return self.recv_frame(expect_body=(op == FETCH))


def wait_auth_voter(voter: Voter, key: bytes, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with AuthClient(voter, key, timeout=1.0) as client:
                if client.ask(INSPECT)[0] == OK:
                    return
        except (OSError, EOFError, ValueError):
            time.sleep(0.01)
    raise RuntimeError(f"authenticated voter on port {voter.port} did not start")


def start_auth_voter(voter: Voter, key_file: Path, key: bytes):
    log = tempfile.TemporaryFile()
    proc = subprocess.Popen([*voter.args(), "--auth-file", str(key_file)], stdout=log, stderr=log)
    try:
        wait_auth_voter(voter, key)
    except Exception:
        proc.kill()
        proc.wait(timeout=5)
        log.seek(0)
        msg = log.read(4096)
        log.close()
        raise RuntimeError(f"voter failed to start: {msg!r}")
    return proc, log


def stop_proc(proc, log=None):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)
    if log is not None:
        log.close()


def recv_reject(sock, n=92):
    try:
        return sock.recv(n)
    except ConnectionResetError:
        return b""


class AuthVectorTests(unittest.TestCase):
    def test_blake2s_rfc7693_vectors(self):
        self.assertEqual(
            hashlib.blake2s(b"abc", digest_size=32).hexdigest(),
            "508c5e8c327c14e2e1a72ba34eeb452f37458b209ed63a294d999b4c86675982",
        )
        key = bytes(range(32))
        self.assertEqual(
            blake2s_mac(key, b"").hex(),
            "48a8997da407876b3d79c0d92325ad3b89cbb754d86ab71aee047ad345fd2c49",
        )
        self.assertEqual(
            blake2s_mac(key, b"abc").hex(),
            "a281f725754969a702f6fe36fc591b7def866e4b70173ece402fc01c064d6b65",
        )


class AuthFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.dirs = [self.root / f"v{i}" for i in range(3)]
        for d in self.dirs:
            d.mkdir(mode=0o700)
        self.group = bootstrap(self.dirs)
        self.owner_dir = self.root / "owner"
        self.owner_dir.mkdir(mode=0o700)
        self.key = os.urandom(32)

    def tearDown(self):
        self.tmp.cleanup()

    def run_voter(self, auth_path: Path):
        return subprocess.run(
            [SERVER, "--dir", str(self.dirs[0]), "--port", str(port_number()),
             "--voter", str(self.group), "0", "0", "1", "--check", "--auth-file", str(auth_path)],
            capture_output=True, timeout=5,
        )

    def test_rejects_bad_auth_files(self):
        missing = self.root / "missing.key"
        self.assertNotEqual(self.run_voter(missing).returncode, 0)

        for mode in (0o644, 0o640, 0o604, 0o4600, 0o2600, 0o1600):
            p = write_key(self.root / f"mode_{mode:o}.key", self.key, mode)
            res = self.run_voter(p)
            self.assertNotEqual(res.returncode, 0, f"mode {mode:o} should be rejected")

        valid = write_key(self.root / "valid.key", self.key, 0o600)
        link = self.root / "link.key"
        os.symlink(valid, link)
        self.assertNotEqual(self.run_voter(link).returncode, 0)

        hard_src = write_key(self.root / "hard1.key", self.key, 0o600)
        hard_dst = self.root / "hard2.key"
        os.link(hard_src, hard_dst)
        self.assertNotEqual(self.run_voter(hard_src).returncode, 0)

        fifo = self.root / "fifo.key"
        os.mkfifo(fifo, 0o600)
        self.assertNotEqual(self.run_voter(fifo).returncode, 0)

        subdir = self.root / "adir"
        subdir.mkdir(mode=0o700)
        self.assertNotEqual(self.run_voter(subdir).returncode, 0)

        for size in (0, 31, 33, 64):
            p = write_key(self.root / f"size_{size}.key", b"k" * size, 0o600)
            self.assertNotEqual(self.run_voter(p).returncode, 0, f"size {size} should be rejected")

        # Standalone mode rejects --auth-file
        standalone = subprocess.run(
            [SERVER, "--port", str(port_number()), "--auth-file", str(valid)],
            capture_output=True, timeout=5,
        )
        self.assertNotEqual(standalone.returncode, 0)

        # Both 0600 and 0400 valid 32-byte files pass
        self.assertEqual(self.run_voter(valid).returncode, 0)
        ro = write_key(self.root / "ro.key", self.key, 0o400)
        self.assertEqual(self.run_voter(ro).returncode, 0)


class AuthProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.dirs = [self.root / f"v{i}" for i in range(3)]
        for d in self.dirs:
            d.mkdir(mode=0o700)
        self.group = bootstrap(self.dirs)
        self.key = os.urandom(32)
        self.wrong_key = bytes(b ^ 0xFF for b in self.key)
        self.key_file = write_key(self.root / "auth.key", self.key, 0o600)
        self.wrong_key_file = write_key(self.root / "wrong.key", self.wrong_key, 0o600)
        self.voters = [
            Voter(self.dirs[i], port_number(), member=i, group=self.group)
            for i in range(3)
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def _state(self, voter: Voter):
        return (
            (voter.path / "ratdis.promise").read_bytes(),
            (voter.path / "ratdis.replica").read_bytes(),
        )

    def _assert_rejected_and_unchanged(self, voter: Voter, fn):
        before = self._state(voter)
        fn()
        time.sleep(0.05)
        after = self._state(voter)
        self.assertEqual(before, after, "voter promise or replica changed on rejected input")
        # Voter must still be healthy and serve authenticated INSPECT.
        with AuthClient(voter, self.key) as client:
            code, promised, point, _, _ = client.ask(INSPECT)
            self.assertEqual(code, OK)
            return promised, point

    def test_rejects_unauth_wrong_key_tampering_truncation_replay_and_reflection(self):
        v = self.voters[0]
        proc, log = start_auth_voter(v, self.key_file, self.key)
        try:
            # No secrets on CLI / /proc/<pid>/cmdline.
            cmdline = Path(f"/proc/{proc.pid}/cmdline").read_bytes()
            self.assertNotIn(self.key, cmdline)
            self.assertNotIn(self.key.hex().encode(), cmdline)

            # 1. Missing key (unauthenticated 60-byte PREPARE).
            def unauth_prepare():
                with socket.create_connection(("127.0.0.1", v.port), timeout=2) as s:
                    s.sendall(v.packet(PREPARE, promise=5))
                    self.assertNotEqual(s.recv(60)[:8], b"RDVOTE01")

            self._assert_rejected_and_unchanged(v, unauth_prepare)

            # 2. Wrong key: server proof check fails on honest client.
            with self.assertRaises(ValueError):
                AuthClient(v, self.wrong_key, verify_server=True)

            # 3. Wrong key: attacker skips server proof check and sends PREPARE signed with wrong key.
            def wrong_key_prepare():
                with AuthClient(v, self.wrong_key, verify_server=False) as c:
                    c.send_frame(PREPARE, promise=5)
                    self.assertEqual(c.sock.recv(92), b"")

            self._assert_rejected_and_unchanged(v, wrong_key_prepare)

            # 4. Flipped header bit.
            def flipped_hdr():
                with AuthClient(v, self.key) as c:
                    pkt = bytearray(v.packet(PREPARE, promise=5))
                    tag = header_tag(c.skey, DIR_C2S, 0, bytes(pkt))
                    pkt[20] ^= 0x01
                    c.sock.sendall(bytes(pkt) + tag)
                    self.assertEqual(c.sock.recv(92), b"")

            self._assert_rejected_and_unchanged(v, flipped_hdr)

            # 5. Flipped header tag bit.
            def flipped_tag():
                with AuthClient(v, self.key) as c:
                    pkt = v.packet(PREPARE, promise=5)
                    tag = bytearray(header_tag(c.skey, DIR_C2S, 0, pkt))
                    tag[15] ^= 0x80
                    c.sock.sendall(pkt + bytes(tag))
                    self.assertEqual(c.sock.recv(92), b"")

            self._assert_rejected_and_unchanged(v, flipped_tag)

            # 6. Truncated header tag (31 bytes instead of 32).
            def truncated_tag():
                with AuthClient(v, self.key) as c:
                    pkt = v.packet(PREPARE, promise=5)
                    tag = header_tag(c.skey, DIR_C2S, 0, pkt)
                    c.sock.sendall(pkt + tag[:31])
                    c.sock.shutdown(socket.SHUT_WR)
                    self.assertEqual(c.sock.recv(92), b"")

            self._assert_rejected_and_unchanged(v, truncated_tag)

            # 7. Replayed wrong-member header (signed for member 1 sent to member 0).
            captured = {}
            def wrong_member_replay():
                with AuthClient(v, self.key) as c:
                    pkt_other = self.voters[1].packet(PREPARE, promise=5)
                    tag_other = header_tag(c.skey, DIR_C2S, 0, pkt_other)
                    captured["hdr"] = pkt_other
                    captured["tag"] = tag_other
                    c.sock.sendall(pkt_other + tag_other)
                    self.assertEqual(c.sock.recv(92), b"")

            self._assert_rejected_and_unchanged(v, wrong_member_replay)

            # 8. Replayed sequence 0 header at sequence 1 on same connection.
            def seq_replay():
                with AuthClient(v, self.key) as c:
                    hdr, tag = c.send_frame(INSPECT)
                    self.assertEqual(c.recv_frame()[0], OK)
                    c.sock.sendall(hdr + tag)
                    self.assertEqual(c.sock.recv(92), b"")

            self._assert_rejected_and_unchanged(v, seq_replay)

            # 9. Reflected DIR_S2C frame sent back to voter.
            def reflection():
                with AuthClient(v, self.key) as c:
                    c.send_frame(PREPARE, promise=5, direction=DIR_S2C)
                    self.assertEqual(c.sock.recv(92), b"")

            self._assert_rejected_and_unchanged(v, reflection)

            # 10. Flipped payload bit and truncated body tag on INSTALL.
            image = wal() + encode(16, 0, b"k", b"v")
            def install_flip():
                with AuthClient(v, self.key) as c:
                    self.assertEqual(c.ask(PREPARE, promise=1)[0], OK)
                # Wait: promise 1 is now installed; test flipped INSTALL leaves replica untouched.

            install_flip()
            before_replica = (v.path / "ratdis.replica").read_bytes()

            with AuthClient(v, self.key) as c:
                hdr = v.packet(INSTALL, promise=1, point=(1, 0, len(image)))
                btag = body_tag(c.skey, DIR_C2S, 0, hdr, image)
                bad = bytearray(image)
                bad[-1] ^= 0x01
                c.sock.sendall(hdr + header_tag(c.skey, DIR_C2S, 0, hdr) + bytes(bad) + btag)
                resp = recv_reject(c.sock, 92)
                if resp:
                    fields = HEAD.unpack(resp[:60])
                    self.assertNotEqual(fields[5], OK)
            self.assertEqual((v.path / "ratdis.replica").read_bytes(), before_replica)

            with AuthClient(v, self.key) as c:
                hdr = v.packet(INSTALL, promise=1, point=(1, 0, len(image)))
                btag = body_tag(c.skey, DIR_C2S, 0, hdr, image)
                c.sock.sendall(hdr + header_tag(c.skey, DIR_C2S, 0, hdr) + image + btag[:31])
                c.sock.shutdown(socket.SHUT_WR)
                resp = recv_reject(c.sock, 92)
                if resp:
                    fields = HEAD.unpack(resp[:60])
                    self.assertNotEqual(fields[5], OK)
            self.assertEqual((v.path / "ratdis.replica").read_bytes(), before_replica)

            # Valid INSTALL succeeds.
            with AuthClient(v, self.key) as c:
                hdr = v.packet(INSTALL, promise=1, point=(1, 0, len(image)))
                btag = body_tag(c.skey, DIR_C2S, 0, hdr, image)
                c.sock.sendall(hdr + header_tag(c.skey, DIR_C2S, 0, hdr) + image + btag)
                c.tx += 1
                self.assertEqual(c.recv_frame()[0], OK)

            # 11. Flipped payload bit and truncated body tag on APPEND.
            installed_replica = (v.path / "ratdis.replica").read_bytes()
            good_rec = encode(len(image), 0, b"x", b"y")
            bad_rec = bytearray(good_rec)
            bad_rec[-1] ^= 0x01
            bad_rec = bytes(bad_rec)

            # Even with a matching CRC32C in the header, a stale/mismatched body MAC is rejected.
            with AuthClient(v, self.key) as c:
                hdr_bad = v.packet(APPEND, promise=1, point=(1, 0, len(image)), body=bad_rec)[:60]
                stale_btag = body_tag(c.skey, DIR_C2S, 0, hdr_bad, good_rec)
                c.sock.sendall(hdr_bad + header_tag(c.skey, DIR_C2S, 0, hdr_bad) + bad_rec + stale_btag)
                resp = recv_reject(c.sock, 92)
                if resp:
                    self.assertNotEqual(HEAD.unpack(resp[:60])[5], OK)
            self.assertEqual((v.path / "ratdis.replica").read_bytes(), installed_replica)

            with AuthClient(v, self.key) as c:
                hdr = v.packet(APPEND, promise=1, point=(1, 0, len(image)), body=good_rec)[:60]
                btag = body_tag(c.skey, DIR_C2S, 0, hdr, good_rec)
                c.sock.sendall(hdr + header_tag(c.skey, DIR_C2S, 0, hdr) + good_rec + btag[:31])
                c.sock.shutdown(socket.SHUT_WR)
                resp = recv_reject(c.sock, 92)
                if resp:
                    self.assertNotEqual(HEAD.unpack(resp[:60])[5], OK)
            self.assertEqual((v.path / "ratdis.replica").read_bytes(), installed_replica)

            # 12. Valid APPEND succeeds and FETCH returns authenticated body.
            # Also exercise an exact 64-byte BLAKE2s block boundary (70 + 58 = 128 bytes).
            with AuthClient(v, self.key) as c:
                code, _, pt, _, _ = c.ask(APPEND, promise=1, point=(1, 0, len(image)), body=good_rec)
                self.assertEqual(code, OK)
                self.assertEqual(pt, (1, 0, len(image) + len(good_rec)))
                rec_exact = encode(pt[2], 0, b"b", b"x" * 29)  # 28 + 1 + 29 = 58 bytes -> 70 + 58 = 128
                self.assertEqual(len(rec_exact), 58)
                code, _, pt2, _, _ = c.ask(APPEND, promise=1, point=pt, body=rec_exact)
                self.assertEqual(code, OK)
                self.assertEqual(pt2, (1, 0, pt[2] + len(rec_exact)))
                code, _, _, _, fetched = c.ask(FETCH, promise=1, point=pt2)
                self.assertEqual(code, OK)
                self.assertEqual(fetched, image + good_rec + rec_exact)
        finally:
            stop_proc(proc, log)

    def test_end_to_end_cluster_compaction_restart_and_rejoin(self):
        procs = []
        try:
            for v in self.voters:
                procs.append(start_auth_voter(v, self.key_file, self.key))

            owner_dir = self.root / "owner"
            owner_dir.mkdir(mode=0o700)
            quorum_args = [
                "--dir", str(owner_dir),
                "--compact-at-mib", "1",
                "--quorum", str(self.group),
                *(v.address() for v in self.voters),
                "--auth-file", str(self.key_file),
            ]

            # Wrong key owner must fail to elect.
            bad_owner_dir = self.root / "bad_owner"
            bad_owner_dir.mkdir(mode=0o700)
            bad_res = subprocess.run(
                [SERVER, "--port", str(port_number()), "--dir", str(bad_owner_dir),
                 "--quorum", str(self.group), *(v.address() for v in self.voters),
                 "--auth-file", str(self.wrong_key_file)],
                capture_output=True, timeout=5,
            )
            self.assertNotEqual(bad_res.returncode, 0)

            port = port_number()
            owner_log = tempfile.TemporaryFile()
            owner = subprocess.Popen(
                [SERVER, "--port", str(port), *quorum_args],
                stdout=owner_log, stderr=owner_log,
            )
            try:
                start_deadline = time.monotonic() + 12.0
                while owner.poll() is None and time.monotonic() < start_deadline:
                    try:
                        with Client(port) as probe:
                            if probe.command("PING") == b"PONG":
                                break
                    except (OSError, EOFError):
                        time.sleep(0.01)
                else:
                    owner_log.seek(0)
                    raise RuntimeError(f"{SERVER} did not start: {owner_log.read(4096)!r}")

                cmdline = Path(f"/proc/{owner.pid}/cmdline").read_bytes()
                self.assertNotIn(self.key, cmdline)
                self.assertNotIn(self.key.hex().encode(), cmdline)

                with Client(port) as c:
                    self.assertEqual(c.command("SET", "alpha", "one"), b"OK")
                    self.assertEqual(c.command("GET", "alpha"), b"one")

                    # Force compaction (>1 MiB overwritten on one key) using authenticated INSTALL.
                    payload = b"z" * 4096
                    for i in range(300):
                        self.assertEqual(c.command("SET", "bulk", payload), b"OK")
                    self.assertEqual(c.command("GET", "bulk"), payload)

                    # Verify voter generation advanced past 0 (compaction happened).
                    with AuthClient(self.voters[0], self.key) as vc:
                        code, _, pt, _, _ = vc.ask(INSPECT)
                        self.assertEqual(code, OK)
                        self.assertGreater(pt[1], 0)

                    # Stop voter 2, write while degraded, restart voter 2, verify rejoin catches up.
                    stop_proc(*procs[2])
                    self.assertEqual(c.command("SET", "after_down", "yes"), b"OK")
                    procs[2] = start_auth_voter(self.voters[2], self.key_file, self.key)
                    target = (self.voters[0].path / "ratdis.replica").read_bytes()[60:]
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        if (self.voters[2].path / "ratdis.replica").read_bytes()[60:] == target:
                            break
                        time.sleep(0.1)
                    else:
                        owner_status = owner.poll()
                        owner_log.seek(0)
                        owner_err = owner_log.read(4096)
                        v2_proc, v2_log = procs[2]
                        v2_status = v2_proc.poll()
                        v2_log.seek(0)
                        v2_err = v2_log.read(4096)
                        v0_raw = (self.voters[0].path / "ratdis.replica").read_bytes()
                        v2_raw = (self.voters[2].path / "ratdis.replica").read_bytes()
                        v0_hdr = v0_raw[:60]
                        v2_hdr = v2_raw[:60]
                        self.fail(
                            "voter 2 did not rejoin and catch up with --auth-file: "
                            f"owner_status={owner_status!r} owner_stderr={owner_err!r} "
                            f"v2_status={v2_status!r} v2_stderr={v2_err!r} "
                            f"v0_len={len(v0_raw)} v2_len={len(v2_raw)} "
                            f"v0_hdr={v0_hdr.hex()} v2_hdr={v2_hdr.hex()}"
                        )
            finally:
                stop_proc(owner, owner_log)

            # Restart owner (wait out HOLD_MS via --standby; fresh election with FETCH/PROMOTE/INSTALL).
            port2 = port_number()
            with running([SERVER, "--port", str(port2), *quorum_args, "--standby"], port2):
                with Client(port2) as c:
                    self.assertEqual(c.command("GET", "alpha"), b"one")
                    self.assertEqual(c.command("GET", "after_down"), b"yes")
                    self.assertEqual(c.command("GET", "bulk"), b"z" * 4096)
        finally:
            for item in procs:
                stop_proc(*item)

    def test_unauthenticated_slowloris_do_not_lock_out_auth_client(self):
        v = self.voters[0]
        proc, log = start_auth_voter(v, self.key_file, self.key)
        campers = []
        try:
            for _ in range(16):
                campers.append(socket.create_connection(("127.0.0.1", v.port), timeout=2))
            # Unhandshaked silent connections must be dropped after HANDSHAKE_MS (2s),
            # well before IDLE_MS (5s), freeing slots for authenticated clients.
            time.sleep(3.2)
            with AuthClient(v, self.key, timeout=2.0) as client:
                code, promised, point, _, _ = client.ask(INSPECT)
                self.assertEqual(code, OK)
                self.assertEqual(promised, 0)
                self.assertEqual(point, (0, 0, 16))
        finally:
            for sock in campers:
                sock.close()
            stop_proc(proc, log)

    def test_active_auth_client_not_evicted_while_idle_campers_reclaimed(self):
        v = self.voters[0]
        proc, log = start_auth_voter(v, self.key_file, self.key)
        campers = []
        try:
            with AuthClient(v, self.key, timeout=2.0) as active:
                self.assertEqual(active.ask(INSPECT)[0], OK)
                for _ in range(15):
                    campers.append(AuthClient(v, self.key, timeout=2.0))
                # Keep active busy past IDLE_MS while 15 handshaked campers sit silent.
                deadline = time.monotonic() + 6.5
                while time.monotonic() < deadline:
                    self.assertEqual(active.ask(INSPECT)[0], OK)
                    time.sleep(0.5)
                # New authenticated client must succeed by evicting an idle handshaked camper.
                with AuthClient(v, self.key, timeout=3.0) as newcomer:
                    self.assertEqual(newcomer.ask(INSPECT)[:3], (OK, 0, (0, 0, 16)))
                self.assertEqual(active.ask(INSPECT)[:3], (OK, 0, (0, 0, 16)))
        finally:
            for client in campers:
                client.close()
            stop_proc(proc, log)

    def test_backward_compatible_unauthenticated_mode(self):
        plain_dirs = [self.root / f"p{i}" for i in range(3)]
        for d in plain_dirs:
            d.mkdir(mode=0o700)
        group = bootstrap(plain_dirs)
        voters = [Voter(plain_dirs[i], port_number(), member=i, group=group) for i in range(3)]
        owner_dir = self.root / "plain_owner"
        owner_dir.mkdir(mode=0o700)
        with voters[0].running(), voters[1].running(), voters[2].running():
            self.assertEqual(voters[0].ask(INSPECT)[0], OK)
            port = port_number()
            argv = [SERVER, "--port", str(port), "--dir", str(owner_dir),
                    "--quorum", str(group), *(v.address() for v in voters)]
            with running(argv, port):
                with Client(port) as c:
                    self.assertEqual(c.command("SET", "plain", "ok"), b"OK")
                    self.assertEqual(c.command("GET", "plain"), b"ok")


if __name__ == "__main__":
    unittest.main()
