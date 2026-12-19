"""A failed build alone cannot satisfy a negative proof control."""
from pathlib import Path
import tempfile
import unittest

from challenge import proof_failure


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
