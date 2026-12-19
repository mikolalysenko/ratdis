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

    def test_lost_predicates_recheck_at_their_linearization_point(self):
        late = float("inf")
        create = (1, late, ("SET", "k", b"new", "NX", "GET"), UNKNOWN)
        remove = (2, 3, ("GETDEL", "k"), b"")
        self.assertFalse(legal([create], b"", b"new"))
        self.assertTrue(legal([create, remove], b"", b"new"))
        self.assertTrue(legal([create, remove], b"", None))
        update = (1, late, ("SET", "k", b"v", "XX"), UNKNOWN)
        self.assertFalse(legal([update, remove], b"", b"v"))
        self.assertFalse(legal([update], None, b"v"))

    def test_failed_predicates_and_successful_swaps_have_distinct_results(self):
        failed = (2, 3, ("SET", "k", b"bad", "NX", "GET"), b"")
        swap = (4, 5, ("SET", "k", b"v", "GET", "XX", "KEEPTTL"), b"")
        self.assertTrue(legal([failed, swap], b"", b"v"))
        self.assertFalse(legal([failed, swap], b"", b"bad"))
        self.assertFalse(legal([failed, (*swap[:3], b"v")], b"", b"v"))
        self.assertFalse(legal([failed, (*swap[:3], UNKNOWN)], b"", b"bad"))
        unlink = (6, 7, ("UNLINK", "k"), 1)
        self.assertTrue(legal([failed, swap, unlink], b"", None))
        self.assertFalse(legal([failed, swap, unlink], b"", b"v"))

    def test_deletes_cannot_both_win(self):
        deletions = [(1, 3, ("DEL", "k"), 1), (2, 4, ("DEL", "k"), 1)]
        self.assertFalse(legal(deletions, b"", None))
        self.assertTrue(legal([*deletions, (2, 3, ("SET", "k", b"x"), b"OK")], b"", None))
