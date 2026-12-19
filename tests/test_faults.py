"""Negative and positive controls for the crash-history oracle."""
import unittest

from faults import UNKNOWN, legal


class FaultOracle(unittest.TestCase):
    def test_lost_acknowledged_write_is_illegal(self):
        setup = [(1, 2, ("SET", "k", b"committed"), b"OK")]
        self.assertFalse(legal(setup, None, None))
        self.assertTrue(legal(setup, None, b"committed"))
        failed = (4, float("inf"), ("SET", "k", b"uncertain"), UNKNOWN)
        self.assertTrue(legal([*setup, failed], None, b"committed"))
        self.assertTrue(legal([*setup, failed], None, b"uncertain"))
        self.assertFalse(legal([*setup, failed], None, b"unwritten"))

    def test_pending_write_cannot_explain_an_earlier_observation(self):
        get = (1, 2, ("GET", "k"), b"later")
        set_ = (3, float("inf"), ("SET", "k", b"later"), UNKNOWN)
        self.assertFalse(legal([get, set_], None, b"later"))
        overlap = (1, 4, ("GET", "k"), b"later")
        self.assertTrue(legal([overlap, set_], None, b"later"))
        self.assertFalse(legal([overlap, set_], None, None))

    def test_deletes_cannot_both_win(self):
        deletions = [(1, 3, ("DEL", "k"), 1), (2, 4, ("DEL", "k"), 1)]
        self.assertFalse(legal(deletions, b"", None))
        self.assertTrue(legal([*deletions, (2, 3, ("SET", "k", b"x"), b"OK")], b"", None))
