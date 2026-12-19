"""A failed build alone cannot satisfy a negative proof control."""
import contextlib
import io
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest

from challenge import BUGS, batches, check_code, proof_failure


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
