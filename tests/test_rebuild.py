"""Offline recovery must not mint two voting successors from one old group."""
import ctypes
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_journal import fail_syscall
from test_recovery import encode
from votes import FETCH, HEAD, INSTALL, OK, PREPARE, Voter, bootstrap, wal
from wire import SERVER, port_number

RETIRED = "ratdis.retired"
SEED = "ratdis.seed"
META = "ratdis.promise"
DATA = "ratdis.replica"


def files(paths):
    return [{f.name: f.read_bytes() for f in path.iterdir()} for path in paths]


class Replacement(unittest.TestCase):
    def dirs(self):
        return [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(3)]

    def setUp(self):
        self.sources = self.dirs()
        self.group = bootstrap(self.sources)
        self.dest = self.dirs()
        self.voters = [Voter(p, port_number(), i, group=self.group) for i, p in enumerate(self.sources)]

    def call(self, targets, pair=(0, 1), *, ok=True, inject=None):
        i, j = pair
        proc = subprocess.run([SERVER, "--rebuild-group", str(self.group), "0", "1",
                               str(i), self.sources[i], str(j), self.sources[j], *targets],
                              preexec_fn=inject, timeout=6, capture_output=True)
        if ok:
            self.assertEqual(proc.returncode, 0, proc)
            return int(proc.stdout)
        self.assertGreater(proc.returncode, 0, proc)
        self.assertEqual(proc.stdout, b"")

    def check(self, v, ok):
        p = subprocess.run([*v.args(), "--check"], timeout=4, capture_output=True)
        self.assertEqual(p.returncode == 0, ok, p)
        self.assertGreaterEqual(p.returncode, 0)

    def install(self, member, data, gen=1):
        v = self.voters[member]
        with v.running():
            self.assertEqual(v.ask(PREPARE, 1)[0], OK)
            self.assertEqual(v.ask(INSTALL, 1, (1, gen, len(data)), data)[0], OK)

    def marker(self, member, other, group):
        return self.voters[member].packet(11, group, (other, 0, 16))

    def test_one_successor_for_all_intersecting_pairs(self):
        data = wal() + encode(16, 0, b"k", b"preserve")
        self.install(1, data)
        new = self.call(self.dest)
        self.assertNotEqual(new, self.group)
        for i in (0, 1):
            self.assertEqual((self.sources[i] / RETIRED).read_bytes(), self.marker(i, 1 - i, new))
            self.check(self.voters[i], False)
        unused = self.dirs()
        before = files(self.sources + self.dest)
        for pair in ((0, 1), (1, 0), (1, 2), (0, 2), (2, 1), (2, 0)):
            self.call(unused, pair, ok=False)
        self.assertEqual(files(unused), [{}, {}, {}])
        self.assertEqual(files(self.sources + self.dest), before)
        self.call(self.dest[::-1], ok=False)
        self.call([self.dest[0], unused[1], self.dest[2]], ok=False)
        self.assertEqual(self.call(self.dest, (1, 0)), new)
        for i, target in enumerate(self.dest):
            v = Voter(target, port_number(), i, group=new)
            with v.running():
                self.assertEqual(v.ask(PREPARE, 1)[0], OK)
                self.assertEqual(v.ask(FETCH, 1, (0, 0, len(data)))[-1], data)
        # An operator who missed stdout can learn the decision. This
        # cannot reset an already active promise or touch its accepted log.
        active = files(self.dest)
        self.assertEqual(self.call(self.dest), new)
        self.assertEqual(files(self.dest), active)

    def test_all_activation_cuts_and_a_single_decision(self):
        # Construct the exact stable files at each interruption boundary
        # with the independent wire encoder, including one missing seal.
        for completed, sealed in ((0, 1), (0, 2), (1, 2), (2, 2), (3, 2)):
            with self.subTest(completed=completed, sealed=sealed):
                self.sources = self.dirs()
                self.group = bootstrap(self.sources)
                self.voters = [Voter(p, port_number(), i, group=self.group)
                               for i, p in enumerate(self.sources)]
                targets = self.dirs()
                new = bootstrap(targets)
                for i in range(2):
                    f = self.sources[i] / RETIRED
                    f.touch(mode=0o600)
                    f.write_bytes(self.marker(i, 1 - i, new if i < sealed else 0))
                for i in range(completed, 3):
                    (targets[i] / META).rename(targets[i] / SEED)
                    self.check(Voter(targets[i], port_number(), i, group=new), False)
                self.call(self.dirs(), ok=False)
                self.assertEqual(self.call(targets), new)
                for i, p in enumerate(targets):
                    self.assertFalse((p / SEED).exists())
                    self.check(Voter(p, port_number(), i, group=new), True)

    def test_bad_last_seed_cannot_activate_first(self):
        group = self.call(self.dest)
        for d in self.dest:
            (d / META).rename(d / SEED)
        last = self.dest[-1] / DATA
        original = last.read_bytes()
        last.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        self.call(self.dest, ok=False)
        self.assertTrue(all((d / SEED).exists() and not (d / META).exists() for d in self.dest))
        last.write_bytes(original)
        self.assertEqual(self.call(self.dest), group)

    def test_equal_position_different_valid_bytes_fails_before_retirement(self):
        self.install(0, wal() + encode(16, 0, b"k", b"left"))
        self.install(1, wal() + encode(16, 0, b"k", b"else"))
        self.call(self.dest, ok=False)
        self.assertFalse(any((d / RETIRED).exists() for d in self.sources))
        self.assertEqual(files(self.dest), [{}, {}, {}])

    def test_real_seal_read_failure_leaves_three_nonvoting_seeds(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        # The activation gate is the first full 60-byte positional read
        # at zero. Source validation and cloning read at offset 60.
        self.call(self.dest, ok=False, inject=lambda: fail_syscall(
            b"pread64", equals=[(2, HEAD.size), (3, 0)]))
        decision = HEAD.unpack((self.sources[0] / RETIRED).read_bytes())[6]
        self.assertNotIn(decision, (0, self.group))
        self.assertEqual((self.sources[1] / RETIRED).read_bytes(), self.marker(1, 0, decision))
        for i, target in enumerate(self.dest):
            self.assertTrue((target / SEED).is_file())
            self.assertFalse((target / META).exists())
            self.check(Voter(target, port_number(), i, group=decision), False)
        self.call(self.dirs(), ok=False)
        self.assertEqual(self.call(self.dest), decision)
        for i, target in enumerate(self.dest):
            self.check(Voter(target, port_number(), i, group=decision), True)

    def test_seed_write_error_can_retry_on_unused_targets(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")
        self.call(self.dest, ok=False, inject=lambda: fail_syscall(b"write", equals=[(2, 16)]))
        for i in (0, 1):
            self.assertEqual((self.sources[i] / RETIRED).read_bytes(), self.marker(i, 1 - i, 0))
            self.check(self.voters[i], False)
        self.assertFalse(any((d / META).exists() for d in self.dest))
        self.call(self.dirs(), (0, 2), ok=False)
        self.assertNotEqual(self.call(self.dirs()), self.group)

    def test_unknown_or_corrupt_marker_is_never_reinterpreted_as_permission(self):
        f = self.sources[0] / RETIRED
        f.touch(mode=0o600)
        marker = self.marker(0, 1, self.group + 1 if self.group < 2**64 - 1 else 1)
        for value in (b"", marker[:-1], marker + b"x", marker[:20] + b"!" * (HEAD.size - 20),
                      self.marker(1, 0, 0), self.marker(0, 1, self.group), marker):
            f.write_bytes(value)
            self.call(self.dest, ok=False)
            self.assertEqual(files(self.dest), [{}, {}, {}])
            self.assertEqual(f.read_bytes(), value)
            self.assertFalse((self.sources[1] / RETIRED).exists())
