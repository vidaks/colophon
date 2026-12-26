"""Audit verdict cache: SQLite only, no network. Run: python -m unittest -v"""
import os
import tempfile
import unittest
from unittest import mock

from colophon import audit, resolver
from colophon.store import Store


def _book(book_id=1, title="Dune", hcid="10", isbn="9780441013593", locked=False):
    return {"book_id": book_id, "title": title, "authors": "Frank Herbert", "hcid": hcid,
            "isbn": isbn, "locked": locked, "kb": 1, "added": "2026-01-01"}


def _work(title="Dune"):
    return {"title": title, "users_count": 9000, "pages": 600, "canonical_id": None}


class VerdictCache(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(path=os.path.join(self.dir.name, "t.db"))
        self.books = [_book()]
        self.lookup = mock.Mock(return_value=_work())
        for target, new in (("all_books", lambda: self.books), ("_book_by_id", self.lookup)):
            patcher = mock.patch.object(audit, target, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, record=True, **kw):
        cats = audit.run_audit(store=self.store, record=record, **kw)["categories"]
        return {cat: [b["book_id"] for b, _ in rows] for cat, rows in cats.items()}

    def test_unchanged_book_is_looked_up_once(self):
        self.assertEqual(self._run(), {"ok": [1]})
        self.assertEqual(self._run(), {"ok": [1]})
        self.assertEqual(self.lookup.call_count, 1)

    def test_changed_title_hcid_or_isbn_is_looked_up_again(self):
        self._run()
        for change in ({"title": "DUNE"}, {"hcid": "11"}, {"isbn": "9780441172719"}):
            self.books = [_book(**change)]
            before = self.lookup.call_count
            self._run(record=False)
            self.assertEqual(self.lookup.call_count, before + 1, change)

    def test_expired_verdict_is_looked_up_again_and_pruned(self):
        self.store.audit_verdict_save([(1, audit._fingerprint(_book()), "ok", 9e9), (2, "gone", "ok", 9e9)])
        with mock.patch.object(audit.time, "time", return_value=9.1e9):
            self._run()
        self.assertEqual(self.lookup.call_count, 1)
        self.assertEqual(set(self.store.audit_verdict_map()), {1})

    def test_verdict_that_needs_action_is_never_cached(self):
        cases = (("review-misseed", _work("Another Book"), _book()),
                 ("review-misseed", None, _book()),
                 ("error", ("error", "HTTP 429"), _book()),
                 ("heal-isbn", _work(), _book(isbn="")),
                 ("no-hcid", _work(), _book(hcid="")))
        for cat, work, book in cases:
            self.lookup.return_value, self.books = work, [book]
            self.assertEqual(self._run(), {cat: [1]})
            self.assertEqual(self.store.audit_verdict_map(), {}, cat)

    def test_without_record_nothing_is_written(self):
        self._run(record=False)
        self.assertEqual(self.store.audit_verdict_map(), {})

    def test_expiry_is_between_half_and_all_of_the_ttl(self):
        with mock.patch.object(audit.time, "time", return_value=1000.0):
            self._run()
        age = self.store.audit_verdict_map()[1][2] - 1000.0
        self.assertTrue(audit.VERDICT_TTL_DAYS * 43200 <= age <= audit.VERDICT_TTL_DAYS * 86400)

    def test_resolve_uses_the_cache_unless_forced(self):
        with mock.patch.object(resolver, "assert_preconditions"):
            resolver.run_resolve(apply=True, g=mock.Mock(), store=self.store)
            resolver.run_resolve(apply=True, g=mock.Mock(), store=self.store)
            self.assertEqual(self.lookup.call_count, 1)
            resolver.run_resolve(apply=True, g=mock.Mock(), store=self.store, force=True)
            self.assertEqual(self.lookup.call_count, 2)


if __name__ == "__main__":
    unittest.main()
