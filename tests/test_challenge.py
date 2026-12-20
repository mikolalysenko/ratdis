"""A failed build alone cannot satisfy a negative proof control."""
import contextlib
import io
from pathlib import Path
from subprocess import CompletedProcess
import subprocess
import sys
import tempfile
import unittest

from challenge import BUGS, SPEC_CONTROLS, batches, check_code, parse_shard, proof_failure, shard_plan


class Diagnostic(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "proofs").mkdir()
        (self.root / "proofs" / "Lib.antt").write_text(
            "from goals use vote-save-io-returns-goal\n"
            "pub vote-save-io-returns : vote-save-io-returns-goal\n"
            "vote-save-io-returns known =\n"
            "    grind only known.write\n"
            "pub vote-other : vote-other-goal\n"
            "vote-other known =\n"
            "    grind only known.copy\n"
        )

    def match(self, message, line):
        return proof_failure(self.root, "vote-save-io",
                             f"error: {message}\n    --> check_run/proofs/Lib.antt:{line}:5\n")

    def test_named_proof(self):
        self.assertTrue(self.match("`grind` found no proof", 4))
        self.assertTrue(self.match("the two types differ", 4))
        self.assertTrue(self.match("as printed, the two types first differ where one has `size`", 4))
        self.assertTrue(self.match("computed as far as they go, the two types are `A` and `B`", 4))
        self.assertTrue(proof_failure(self.root, "vote-save-io", "error: `vote-save-io` has goals"))

    def test_wrong_location_or_diagnostic(self):
        for line in (0, 1, 2, 5, 7, 8):
            self.assertFalse(self.match("`grind` found no proof", line))
        for problem in ("record has no field `write`", "parse error", "out of memory"):
            self.assertFalse(self.match(problem, 4))
        self.assertFalse(proof_failure(self.root, "vote-save-io", "error: `vote-save` has goals"))


class Grouped(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "proofs").mkdir()
        (self.root / "proofs/Lib.antt").write_text("")
        (self.root / "src").mkdir()
        self.bugs = [("one-save", "original", "first"), ("two-open", "original", "second")]
        for name in ["one", "two"]:
            (self.root / "src" / f"{name}.rt").write_text("original")

    def check(self, run, *, focused=True):
        with contextlib.redirect_stdout(io.StringIO()):
            failed = check_code(run, self.root, self.bugs, focused=focused)
        self.assertEqual([p.read_text() for p in (self.root / "src").iterdir()], ["original"] * 2)
        return failed

    def test_all_once_no_shared_modules(self):
        plan = batches(BUGS)
        self.assertCountEqual([b for group in plan for b in group], BUGS)
        for group in plan:
            self.assertLessEqual(len(group), 8)
            self.assertEqual(len({b[0].split("-")[0] for b in group}), len(group))
        self.assertEqual(batches([]), [])

    def test_successful_mutant_requires_separate_failure(self):
        seen = []

        def run(package, names):
            seen.append(names)
            self.assertEqual((package / "src/two.rt").read_text(), "second")
            if isinstance(names, list):
                self.assertEqual((package / "src/one.rt").read_text(), "first")
                return CompletedProcess([], 1, "error: `one-save` has goals\n")
            self.assertEqual((package / "src/one.rt").read_text(), "original")
            return CompletedProcess([], 0, "")

        failures = self.check(run)
        self.assertEqual(seen, [["one-save", "two-open"], "two-open"])
        self.assertEqual(len(failures), 1)
        self.assertIn("two-open", failures[0])

    def test_bad_batch_retries_each_and_restores_files(self):
        seen = []

        def run(package, names):
            seen.append(names)
            if isinstance(names, list):
                return CompletedProcess([], 1, "parse error")
            return CompletedProcess([], 1, f"error: `{names}` has goals\n")

        self.assertEqual(self.check(run), [])
        self.assertEqual(seen[1:], ["one-save", "two-open"])
        seen.clear()
        self.assertEqual(self.check(run, focused=False), [])
        self.assertEqual(seen, ["one-save", "two-open"])

    def test_abort_restores_every_file(self):
        def run(package, names):
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            self.check(run)
        self.assertEqual([p.read_text() for p in (self.root / "src").iterdir()], ["original"] * 2)


class Sharding(unittest.TestCase):
    def test_partition_covers_every_control_once_and_balances(self):
        expected_spec_ids = [control[0] for control in SPEC_CONTROLS]
        for total in (1, 2, 4, 7):
            seen_bugs = []
            seen_spec_ids = []
            batch_counts = []
            spec_counts = []
            for index in range(1, total + 1):
                code_batches, spec_controls = shard_plan(BUGS, index, total)
                batch_counts.append(len(code_batches))
                spec_counts.append(len(spec_controls))
                seen_bugs.extend(bug for group in code_batches for bug in group)
                seen_spec_ids.extend(control[0] for control in spec_controls)
            self.assertCountEqual(seen_bugs, BUGS)
            self.assertCountEqual(seen_spec_ids, expected_spec_ids)
            self.assertLessEqual(max(batch_counts) - min(batch_counts), 1)
            self.assertLessEqual(max(spec_counts) - min(spec_counts), 1)

    def test_rejects_invalid_shards(self):
        for bad in ("0/4", "5/4", "1/0", "abc", "-1/4", "1/-4", "1/2/3", ""):
            with self.subTest(spec=bad):
                with self.assertRaises(ValueError):
                    parse_shard(bad)
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).with_name("challenge.py")), "--shard", bad],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertEqual(proc.returncode, 2)
        for index, total in ((0, 4), (5, 4), (1, 0)):
            with self.subTest(shard=(index, total)):
                with self.assertRaises(ValueError):
                    shard_plan(BUGS, index, total)

    def test_parse_valid_shard(self):
        self.assertEqual(parse_shard("1/4"), (1, 4))
        self.assertEqual(parse_shard("4/4"), (4, 4))
        self.assertEqual(parse_shard("1/1"), (1, 1))
