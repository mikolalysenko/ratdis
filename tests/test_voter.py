import ctypes
from dataclasses import replace
import errno
from pathlib import Path
import os
import signal
import socket
import struct
import subprocess
import tempfile
import time
import unittest

from test_journal import FRONTIER, boundary, fail_sync, fail_syscall
from test_recovery import encode, watermark
from test_cache import bucket, colliders
from votes import APPEND, FETCH, HEAD, INSPECT, INSTALL, OK, PREPARE, REFUSED, Voter, wal, bootstrap
from wire import port_number


class StorageProtocol(unittest.TestCase):
    def setUp(self):
        paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(3)]
        path = paths[0]
        self.v = Voter(path, port_number(), group=bootstrap(paths))
        self.replica = path / "ratdis.replica"
        self.promise = path / "ratdis.promise"
        self.base = (1, 0, 16)
        self.value = encode(16, 0, b"k", b"persisted")
        self.full = (1, 0, 16 + len(self.value))

    def install(self):
        self.assertEqual(self.v.ask(PREPARE, 1)[:3], (OK, 1, (0, 0, 16)))
        self.assertEqual(self.v.ask(INSTALL, 1, self.base, wal())[:3], (OK, 1, self.base))

    def check(self, good, voter=None):
        result = subprocess.run([*(voter or self.v).args(), "--check"], capture_output=True, timeout=4)
        self.assertEqual(result.returncode == 0, good, result)
        self.assertGreaterEqual(result.returncode, 0, result)

    def test_promises_survive_and_fence_reads_and_writes(self):
        with self.v.running():
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[:3], (OK, 1, self.full))
            self.assertEqual(self.v.ask(APPEND, 1, self.base)[0], REFUSED)
            self.assertEqual(self.v.ask(APPEND, 1, self.full)[0], OK)
            self.assertEqual(self.v.ask(PREPARE, 2)[0], REFUSED)  # active owner
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 1)[0], REFUSED)
            self.assertEqual(self.v.ask(PREPARE, 2)[:3], (OK, 2, self.full))
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 2, self.full))
            self.assertEqual(self.v.ask(APPEND, 1, self.full)[0], REFUSED)
            self.assertEqual(self.v.ask(APPEND, 1, self.full, self.value)[0], REFUSED)
            self.assertEqual(self.v.ask(APPEND, 2, self.full)[0], REFUSED)
            self.assertEqual(self.v.ask(FETCH, 2, self.full)[-1], wal() + self.value)
            current = (2, 0, self.full[-1])
            self.assertEqual(self.v.ask(INSTALL, 2, current, wal()+self.value)[0], OK)
            self.assertEqual(self.v.ask(INSTALL, 2, self.base, wal())[0], REFUSED)
            self.assertEqual(self.v.ask(INSPECT)[2], current)
        self.check(True)

    def test_fragmented_header_and_absolute_read_timeout(self):
        with self.v.running():
            with socket.create_connection(("127.0.0.1", self.v.port), timeout=2) as stream:
                packet = self.v.packet(INSPECT)
                for lo, hi in ((0, 1), (1, 15), (15, 20), (20, 59), (59, 60)):
                    stream.sendall(packet[lo:hi])
                    time.sleep(.01)
                self.assertEqual(HEAD.unpack(stream.recv(HEAD.size, socket.MSG_WAITALL))[5], OK)
                # Bytes arriving every 140 ms cannot extend the 600 ms call.
                # Even tolerating scheduling jitter this must cut off before
                # the attacker could deliver the forty remaining bytes.
                stream.settimeout(.04)
                closed = False
                for byte in self.v.packet(PREPARE, 1)[:20]:
                    try:
                        stream.sendall(bytes([byte]))
                        self.assertEqual(stream.recv(1), b"")
                        closed = True
                        break
                    except TimeoutError:
                        time.sleep(.1)
                    except ConnectionError:
                        closed = True
                        break
                self.assertTrue(closed)
            self.assertEqual(self.v.ask(INSPECT)[1], 0)
            self.install()

    def test_each_header_byte_is_protected(self):
        with self.v.running():
            packet = self.v.packet(PREPARE, 1)
            for i in range(HEAD.size):
                data = bytearray(packet)
                data[i] ^= 1
                with socket.create_connection(("127.0.0.1", self.v.port), timeout=2) as stream:
                    stream.sendall(data)
                    try:
                        self.assertEqual(stream.recv(1), b"")
                    except ConnectionResetError:
                        pass
            self.assertEqual(self.v.ask(INSPECT)[1], 0)
            self.install()

    def test_wrong_group_shard_member_and_corruption_fail_closed(self):
        others = [replace(self.v, group=7), replace(self.v, member=1),
                  replace(self.v, owner=1, count=2)]
        with self.v.running():
            for other in others:
                with self.assertRaises((EOFError, ConnectionError)):
                    other.ask(PREPARE, 2)
            self.assertEqual(self.v.ask(INSPECT)[1], 0)
        for other in others:
            self.check(False, other)
        self.check(True)
        for path in [self.replica, self.promise]:
            old = path.read_bytes()
            for index in [0, 18, 20, 28, 44, 56]:
                corrupt = bytearray(old)
                corrupt[index] ^= 1
                path.write_bytes(corrupt)
                self.check(False)
                self.assertEqual(path.read_bytes(), corrupt)
            path.write_bytes(old)
        self.check(True)

    def test_extreme_term_does_not_fence_future_elections(self):
        with self.v.running():
            for jump in [2**64-1, 1048577]:
                self.assertEqual(self.v.ask(PREPARE, jump)[:2], (REFUSED, 0))
            self.install()
        with self.v.running():
            self.assertEqual(self.v.ask(PREPARE, 1048577)[:2], (OK, 1048577))

    def test_bad_or_interrupted_upload_preserves_generation(self):
        with self.v.running():
            self.install()
            for data in (b"\0" * 28, self.value[1:], self.value[:-1], self.value + self.value):
                self.assertEqual(self.v.ask(APPEND, 1, self.base, data)[0], REFUSED)
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value, 0)[0], REFUSED)
            with socket.create_connection(("127.0.0.1", self.v.port), timeout=2) as sock:
                sock.sendall(self.v.packet(INSTALL, 1, (1, 1, 300), wal()))
                sock.shutdown(socket.SHUT_WR)
                self.assertEqual(HEAD.unpack(sock.recv(HEAD.size, socket.MSG_WAITALL))[5], REFUSED)
            self.assertEqual(self.v.ask(FETCH, 1, self.base)[-1], wal())
        self.check(True)
        # Anything within the installed base must be intact.
        self.replica.write_bytes(self.replica.read_bytes()[:-1])
        self.check(False)

    def test_equal_snapshot_and_suffix_reuse_without_replay(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        # An empty startup makes no replay reads. Later full replays start
        # at byte 76. Equal-prefix comparison starts at byte 60 instead.
        def forbid_replay():
            fail_syscall(b"pread64", equals=[(3, HEAD.size + 16)])

        with self.v.running(preexec_fn=forbid_replay):
            self.install()
            left, right = colliders(2)
            first = encode(16, 0, left, b"before", deadline=2048)
            self.assertEqual(self.v.ask(APPEND, 1, self.base, first)[0], OK)
            original = wal() + first
            same = (1, 1, len(original))
            self.assertEqual(self.v.ask(INSTALL, 1, same, original)[:3], (OK, 1, same))
            extra = watermark(len(original), 2048)
            target = (1, 2, len(original) + len(extra))
            self.assertEqual(self.v.ask(INSTALL, 1, target, original + extra)[:3], (OK, 1, target))
            # The clock in the appended part must be visible immediately.
            later = encode(target[-1], 0, right, b"replacement")
            end = (1, 2, target[-1] + len(later))
            self.assertEqual(self.v.ask(APPEND, 1, target, later)[:3], (OK, 1, end))
            self.assertEqual(self.v.ask(FETCH, 1, end)[-1], original + extra + later)
        self.check(True)
        with self.v.running():
            self.assertEqual(self.v.ask(APPEND, 1, end, watermark(end[-1], 2048))[0], REFUSED)

    def test_snapshot_compares_last_page_and_rebuilds_divergent_state(self):
        left, right = colliders(2)
        log = wal()
        for _ in range(16):
            log += encode(len(log), 0, b"noncolliding", b"z" * 4096)
        self.assertGreater(len(log), 65536)
        a = log + encode(len(log), 0, left, b"A")
        b = log + encode(len(log), 0, right, b"B")
        self.assertEqual(len(a), len(b))
        with self.v.running():
            self.install()
            head = (1, 0, len(a))
            self.assertEqual(self.v.ask(APPEND, 1, self.base, a[16:])[:3], (OK, 1, head))
            # Same length, different bytes on the short final page, all CRCs valid.
            next_point = (1, 1, len(b))
            self.assertEqual(self.v.ask(INSTALL, 1, next_point, b)[:3], (OK, 1, next_point))
            self.assertEqual(self.v.ask(FETCH, 1, next_point)[-1], b)
            clear = encode(len(b), 0, right, b"", deadline=0)
            end = (1, 1, len(b) + len(clear))
            self.assertEqual(self.v.ask(APPEND, 1, next_point, clear)[:3], (OK, 1, end))
            self.assertEqual(self.v.ask(FETCH, 1, end)[-1], b + clear)
        self.check(True)

    def test_equal_prefix_read_failure_never_installs_or_votes(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")

        def fail_compare():
            # Startup checks the 16-byte signature at this offset too.
            fail_syscall(b"pread64", equals=[(2, self.full[-1]), (3, HEAD.size)])

        target = (1, 1, self.full[-1])
        with self.v.running(preexec_fn=fail_compare) as proc:
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[0], OK)
            with self.assertRaises((EOFError, ConnectionError)):
                self.v.ask(INSTALL, 1, target, wal() + self.value)
            self.assertGreater(proc.wait(timeout=4), 0)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 1, self.full))
            self.assertEqual(self.v.ask(INSTALL, 1, target, wal() + self.value)[:3], (OK, 1, target))

    def test_failed_install_rename_withholds_receipt_and_requires_recovery(self):
        # Force renameat2 to reject a directory at the destination. Keep
        # the accepted inode intact and restore it before offline recovery.
        original = wal() + self.value
        target = (1, 1, len(original))
        saved = self.replica.with_suffix(".saved")
        marker = self.replica.with_name("ratdis.failed")
        with self.v.running() as proc:
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[:3], (OK, 1, self.full))
            self.replica.rename(saved)
            self.replica.mkdir()
            try:
                with socket.create_connection(("127.0.0.1", self.v.port), timeout=4) as client:
                    client.sendall(self.v.packet(INSTALL, 1, target, original))
                    self.assertEqual(client.recv(1), b"")
                self.assertEqual(proc.wait(timeout=4), 1)
                self.assertTrue(marker.is_file())
            finally:
                self.replica.rmdir()
                saved.rename(self.replica)
        self.check(False)
        recovery = subprocess.run([*self.v.args(), "--recover"], capture_output=True, timeout=4)
        self.assertEqual(recovery.returncode, 0, recovery)
        self.check(True)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 1, self.full))
            self.assertEqual(self.v.ask(FETCH, 1, self.full)[-1], original)
            self.assertEqual(self.v.ask(INSTALL, 1, target, original)[:3], (OK, 1, target))
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 1, target)[-1], original)

    def test_full_disk_staging_install_recovers_the_previous_generation(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        original = wal() + self.value
        payload = original + watermark(len(original), 123)
        target = (1, 1, len(payload))
        stage = self.replica.with_name("ratdis.replica.next")

        def no_space():
            # Fail only the incoming WAL write, after its new header.
            fail_syscall(b"write", equals=[(2, len(payload))], error_code=errno.ENOSPC)

        with self.v.running(preexec_fn=no_space) as proc:
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[:3], (OK, 1, self.full))
            before = self.replica.read_bytes()
            with self.assertRaises((EOFError, ConnectionError)):
                self.v.ask(INSTALL, 1, target, payload)
            self.assertGreater(proc.wait(timeout=4), 0)
        self.assertEqual(stage.read_bytes(), self.v.packet(9, 1, target))
        self.assertFalse(self.replica.with_name("ratdis.failed").exists())
        self.assertEqual(self.replica.read_bytes(), before)
        self.assertEqual(os.getxattr(self.replica, FRONTIER), boundary(len(original)))
        self.check(True)
        with self.v.running():
            self.assertFalse(stage.exists())
            self.assertEqual(self.v.ask(FETCH, 1, self.full)[-1], original)
            self.assertEqual(self.v.ask(INSTALL, 1, target, payload)[:3], (OK, 1, target))
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 1, target)[-1], payload)

    def test_bad_suffix_after_tentative_change_reloads_accepted_prefix(self):
        with self.v.running():
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[0], OK)
            original = wal() + self.value
            change = encode(len(original), 0, b"k", b"", deadline=0)
            invalid = original + change + watermark(len(original) + len(change), 0)
            bad = (1, 1, len(invalid))
            self.assertEqual(self.v.ask(INSTALL, 1, bad, invalid)[:3], (REFUSED, 1, self.full))
            self.assertEqual(self.v.ask(FETCH, 1, self.full)[-1], original)
            self.assertEqual(self.v.ask(APPEND, 1, self.full, change)[0], OK)
        self.check(True)

    def test_refused_snapshot_keeps_the_accepted_table(self):
        left, right = colliders(2)
        first = encode(16, 0, left, b"kept")
        point = (1, 0, 16 + len(first))
        with self.v.running():
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, first)[:3], (OK, 1, point))
            # A complete upload with sound checksums that skips a cell.
            bad = wal() + encode(16, 1, left, b"gap")
            self.assertEqual(self.v.ask(INSTALL, 1, (1, 1, len(bad)), bad)[:3], (REFUSED, 1, point))
            self.assertEqual(self.v.ask(FETCH, 1, point)[-1], wal() + first)
            self.assertFalse(self.replica.with_name("ratdis.replica.next").exists())
            # Later appends are still judged against the accepted table.
            at = point[-1]
            for body in (encode(at, 1, left, b"duplicate"), encode(at, 0, right, b"overwrite")):
                self.assertEqual(self.v.ask(APPEND, 1, point, body)[:3], (REFUSED, 1, point))
            second = encode(at, 1, right, b"next")
            end = (1, 0, at + len(second))
            self.assertEqual(self.v.ask(APPEND, 1, point, second)[:3], (OK, 1, end))
            self.assertEqual(self.v.ask(FETCH, 1, end)[-1], wal() + first + second)
        self.check(True)

    def test_impossible_transition_rolls_back_entire_batch_before_vote(self):
        left, right = colliders(2)
        initial = encode(16, 0, left, b"before", deadline=100)
        pos = len(initial) + 16
        point = (1, 0, pos)
        with self.v.running():
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, initial)[:3], (OK, 1, point))
            changed = encode(pos, 0, left, b"changed")
            # Each body has sound CRCs and an aligned byte extent. Invalid
            # prefixes include a tentative clock or an already applied SET.
            for body in (
                encode(pos, 2, right, b"gap"),
                encode(pos, 1, left, b"duplicate"),
                encode(pos, 0, right, b"overwrite"),
                encode(pos, 0, right, b"", deadline=0),
                changed + encode(pos + len(changed), 2, right, b"skip"),
                watermark(pos, 101) + watermark(pos + 28, 100),
                encode(pos, 0, right, b"still live"),
            ):
                self.assertEqual(self.v.ask(APPEND, 1, point, body)[:3], (REFUSED, 1, point))
                self.assertEqual(self.v.ask(FETCH, 1, point)[-1], wal() + initial)
                self.assertEqual(os.getxattr(self.replica, FRONTIER), boundary(pos))
                self.assertEqual(self.replica.stat().st_size, HEAD.size + pos)
            # A persisted clock at equality legitimately frees the slot.
            valid = watermark(pos, 100) + encode(pos + 28, 0, right, b"after")
            end = (1, 0, pos + len(valid))
            self.assertEqual(self.v.ask(APPEND, 1, point, valid)[:3], (OK, 1, end))
        self.check(True)
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 1, end)[-1], wal() + initial + valid)
            self.assertEqual(self.v.ask(APPEND, 1, end, watermark(end[-1], 100))[0], REFUSED)

    def test_empty_key_keeps_its_slot_after_expiry_and_a_neighbor_delete(self):
        # Cleared entries carry empty key bytes too. A raw equality test on
        # the target slot cannot authorize an overwrite of this tombstone.
        other = (1722).to_bytes(4, "little")
        self.assertEqual(bucket(other), bucket(b""))
        first = encode(16, 0, other, b"neighbor")
        second = encode(16 + len(first), 1, b"", b"expired", 90)
        tick = watermark(16 + len(first + second), 101)
        clear = encode(16 + len(first + second + tick), 0, other, b"", 0)
        setup = first + second + tick + clear
        point = (1, 0, 16 + len(setup))
        with self.v.running():
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, setup)[:3], (OK, 1, point))
            duplicate = encode(point[2], 0, b"", b"wrong")
            later_delete = encode(point[2] + len(duplicate), 1, b"", b"", 0)
            # Even an apparently valid final image has an invalid prefix.
            for bad in (duplicate, duplicate + later_delete):
                self.assertEqual(self.v.ask(APPEND, 1, point, bad)[:3], (REFUSED, 1, point))
                self.assertEqual(self.v.ask(FETCH, 1, point)[-1], wal() + setup)
            accepted = encode(point[2], 1, b"", bytes(range(256)) * 16)
            end = (1, 0, point[2] + len(accepted))
            self.assertEqual(self.v.ask(APPEND, 1, point, accepted)[:3], (OK, 1, end))
        with self.v.running():
            self.assertEqual(self.v.ask(FETCH, 1, end)[-1], wal() + setup + accepted)
        self.check(True)

    def test_cut_after_installed_generation(self):
        with self.v.running():
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[0], OK)
        for cut in (1, 27, 28, len(self.value)-1, len(self.value)):
            os.setxattr(self.replica, FRONTIER, boundary(16))
            with self.replica.open("r+b") as f:
                f.truncate(HEAD.size+16)
                f.seek(0, 2)
                f.write(self.value[:cut])
            self.check(False)
            with self.v.running():
                self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 1, self.base))
                self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[0], OK)

    def test_acknowledged_append_cannot_be_truncated(self):
        with self.v.running():
            self.install()
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[0], OK)
        original = self.replica.read_bytes()
        for n in [16, 17, self.full[-1]-1]:
            self.replica.write_bytes(original[:HEAD.size+n])
            self.check(False)
            recovery = subprocess.run([*self.v.args(), "--recover"], capture_output=True, timeout=4)
            self.assertGreater(recovery.returncode, 0, recovery)
            self.assertEqual(self.replica.read_bytes(), original[:HEAD.size+n])

    def lose_response(self, proc, packet):
        # Open a real stream and establish that the server accepted it.
        with socket.create_connection(("127.0.0.1", self.v.port), timeout=3) as s:
            s.sendall(self.v.packet(INSPECT))
            header = HEAD.unpack(s.recv(HEAD.size, socket.MSG_WAITALL))
            self.assertEqual(header[5:10], (OK, 1, *self.base))
            proc.send_signal(signal.SIGSTOP)
            _, status = os.waitpid(proc.pid, os.WUNTRACED)
            self.assertTrue(os.WIFSTOPPED(status))
            try:
                # Queue the entire command in the accepted socket, then
                # reset it before the voter can send its response.
                s.sendall(packet)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                s.close()
            finally:
                proc.send_signal(signal.SIGCONT)

    def test_losing_install_reply_keeps_the_new_generation(self):
        target = (1, 1, self.full[-1])
        original = wal() + self.value
        with self.v.running() as proc:
            self.install()
            self.lose_response(proc, self.v.packet(INSTALL, 1, target, original))
            until = time.monotonic() + 3
            while self.v.ask(INSPECT)[2] != target:
                self.assertLess(time.monotonic(), until)
                time.sleep(.01)
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[0], REFUSED)
            self.assertEqual(self.v.ask(FETCH, 1, target)[-1], original)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 1, target))
            self.assertEqual(self.v.ask(FETCH, 1, target)[-1], original)

    def test_losing_ack_keeps_the_durable_accept(self):
        with self.v.running() as proc:
            self.install()
            self.lose_response(proc, self.v.packet(APPEND, 1, self.base, self.value))
            until = time.monotonic() + 3
            while self.v.ask(INSPECT)[2] != self.full:
                self.assertLess(time.monotonic(), until)
                time.sleep(.01)
            self.assertEqual(self.v.ask(APPEND, 1, self.base, self.value)[0], REFUSED)
            self.assertEqual(self.v.ask(FETCH, 1, self.full)[-1], wal() + self.value)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[2], self.full)
            self.assertEqual(self.v.ask(FETCH, 1, self.full)[-1], wal() + self.value)

    def test_failed_promise_write_cannot_issue_a_grant(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        old = self.promise.read_bytes()
        # Target the 60-byte metadata write, leaving the initial 76-byte
        # replica copy, socket sends and directory setup untouched.
        with self.v.running(preexec_fn=lambda: fail_syscall(b"write", equals=[(2, HEAD.size)])) as proc:
            with self.assertRaises((EOFError, ConnectionError)):
                self.v.ask(PREPARE, 1)
            self.assertGreater(proc.wait(timeout=4), 0)
        self.assertEqual(self.promise.read_bytes(), old)
        self.check(False)
        result = subprocess.run([*self.v.args(), "--recover"], capture_output=True, timeout=4)
        self.assertEqual(result.returncode, 0, result)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 0, (0, 0, 16)))
            self.assertEqual(self.v.ask(PREPARE, 1)[:3], (OK, 1, (0, 0, 16)))

    def test_storage_failures_send_no_vote(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        with self.v.running() as proc:
            # Block exclusive creation of the staged promise after startup.
            self.promise.with_suffix(".promise.next").touch(mode=0o600)
            with self.assertRaises((EOFError, ConnectionError)):
                self.v.ask(PREPARE, 1)
            self.assertGreater(proc.wait(timeout=4), 0)
        with self.v.running(preexec_fn=fail_sync) as proc:
            self.install()
            with self.assertRaises((EOFError, ConnectionError)):
                self.v.ask(APPEND, 1, self.base, self.value)
            self.assertGreater(proc.wait(timeout=4), 0)
        self.check(False)
        result = subprocess.run([*self.v.args(), "--recover"], capture_output=True, timeout=4)
        self.assertEqual(result.returncode, 0, result)
        with self.v.running():
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 1, self.base))

    def test_silent_connections_do_not_lock_out_real_client(self):
        with self.v.running():
            campers = []
            try:
                for _ in range(16):
                    campers.append(socket.create_connection(("127.0.0.1", self.v.port), timeout=2))
                # Connect before IDLE_MS (5s) elapses so the listener pauses cleanly,
                # then verify the voter reclaims an idle slot once IDLE_MS passes.
                start = time.monotonic()
                with socket.create_connection(("127.0.0.1", self.v.port), timeout=10) as client:
                    client.settimeout(10)
                    client.sendall(self.v.packet(INSPECT))
                    reply = HEAD.unpack(client.recv(HEAD.size, socket.MSG_WAITALL))
                    elapsed = time.monotonic() - start
                self.assertEqual(reply[5:10], (OK, 0, 0, 0, 16))
                self.assertGreaterEqual(elapsed, 4.5)
                self.assertLess(elapsed, 9.0)
            finally:
                for sock in campers:
                    sock.close()

    def test_active_client_not_evicted_while_idle_campers_reclaimed(self):
        with self.v.running():
            campers = []
            try:
                active = socket.create_connection(("127.0.0.1", self.v.port), timeout=2)
                active.sendall(self.v.packet(INSPECT))
                self.assertEqual(HEAD.unpack(active.recv(HEAD.size, socket.MSG_WAITALL))[5], OK)
                for _ in range(15):
                    campers.append(socket.create_connection(("127.0.0.1", self.v.port), timeout=2))
                # Keep the active connection busy past IDLE_MS while campers sit silent.
                deadline = time.monotonic() + 6.5
                while time.monotonic() < deadline:
                    active.sendall(self.v.packet(INSPECT))
                    self.assertEqual(HEAD.unpack(active.recv(HEAD.size, socket.MSG_WAITALL))[5], OK)
                    time.sleep(0.5)
                # Real newcomer must still succeed by evicting an idle camper, not active.
                self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 0, (0, 0, 16)))
                active.sendall(self.v.packet(INSPECT))
                self.assertEqual(HEAD.unpack(active.recv(HEAD.size, socket.MSG_WAITALL))[5], OK)
                active.close()
            finally:
                for sock in campers:
                    sock.close()

    def test_abrupt_resets_release_slots_without_spinning(self):
        with self.v.running():
            for _ in range(16):
                s = socket.create_connection(("127.0.0.1", self.v.port), timeout=2)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                s.close()
            self.assertEqual(self.v.ask(INSPECT)[:3], (OK, 0, (0, 0, 16)))
