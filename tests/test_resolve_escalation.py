"""run_resolve EPUB-escalation glue — pure logic, mocked I/O. Run: python -m unittest -v"""
import unittest
from unittest import mock

from colophon import audit, maintain, resolver

_BOOK = {"book_id": 1, "title": "X", "authors": "Y"}


def _propose(conf, source=None, cid="a"):
    return {"book_id": 1, "title": "X", "action": "propose", "confidence": conf,
            "chosen_id": cid, "chosen_title": "X", "isbn": "9780000000001",
            "slug": "x", "source": source}


class AdjudicationBreaker(unittest.TestCase):
    def test_adjudication_errors_trip_the_breaker(self):
        # An Anthropic/Hardcover outage returns action=error for every book; the run
        # must stop at ABORT_ERRORS instead of walking (and paying for) the whole list.
        books = [{"book_id": i, "title": f"B{i}", "authors": ""} for i in range(1, 7)]
        err = lambda b, file_signals=None: {  # noqa: E731
            "book_id": b["book_id"], "title": b["title"], "action": "error", "reason": "api down"}
        with mock.patch.object(audit, "all_books", return_value=books), \
             mock.patch.object(resolver, "_epub_signals", return_value=None), \
             mock.patch.object(resolver, "resolve", side_effect=err), \
             mock.patch.object(resolver.time, "sleep", new=lambda s: None):
            out = resolver.run_resolve(book_ids=[1, 2, 3, 4, 5, 6], apply=False, store=None)
        self.assertEqual(len(out["proposals"]), resolver.ABORT_ERRORS)
        self.assertTrue(out["proposals"][-1].get("aborted"))


class Escalation(unittest.TestCase):
    def test_below_threshold_inspects_and_swaps_in_better(self):
        seq = [_propose(0.6), _propose(0.97, source="epub-opf", cid="b")]  # first pass, then escalated
        with mock.patch.object(audit, "all_books", return_value=[_BOOK]), \
             mock.patch.object(resolver, "_epub_signals", return_value={"opf_isbns": ["9780000000001"]}) as sig, \
             mock.patch.object(resolver, "resolve", side_effect=seq) as res:
            out = resolver.run_resolve(book_ids=[1], apply=False, store=None, min_conf=0.9)
        sig.assert_called_once_with(1)
        self.assertEqual(res.call_count, 2)
        self.assertIsNotNone(res.call_args.kwargs.get("file_signals"))   # 2nd call carried the signals
        self.assertEqual(out["proposals"][0]["source"], "epub-opf")
        self.assertEqual(out["proposals"][0]["confidence"], 0.97)

    def test_above_threshold_never_inspects(self):
        with mock.patch.object(audit, "all_books", return_value=[_BOOK]), \
             mock.patch.object(resolver, "_epub_signals") as sig, \
             mock.patch.object(resolver, "resolve", side_effect=[_propose(0.95)]):
            out = resolver.run_resolve(book_ids=[1], apply=False, store=None, min_conf=0.9)
        sig.assert_not_called()
        self.assertEqual(out["proposals"][0]["confidence"], 0.95)

    def test_escalation_kept_only_when_strictly_better(self):
        seq = [_propose(0.6, cid="a"), _propose(0.5, source="epub-colophon", cid="b")]  # worse → discard
        with mock.patch.object(audit, "all_books", return_value=[_BOOK]), \
             mock.patch.object(resolver, "_epub_signals", return_value={"colophon_text": "x"}), \
             mock.patch.object(resolver, "resolve", side_effect=seq):
            out = resolver.run_resolve(book_ids=[1], apply=False, store=None, min_conf=0.9)
        self.assertEqual(out["proposals"][0]["chosen_id"], "a")        # kept the original
        self.assertIsNone(out["proposals"][0]["source"])


class SearchCandidates(unittest.TestCase):
    CATALOG = {"Hyperion Cantos: Remembering Siri Dan Simmons": [(1, "Hyperion"), (2, "Hyperion Cantos")],
               "Remembering Siri Dan Simmons": [(3, "Remembering Siri")],
               "Hyperion Cantos: Hyperion Dan Simmons": [(1, "Hyperion")]}

    def _search(self, title):
        asked = []

        def search(q, per_page=8):
            asked.append(q)
            return [{"hcid": i, "title": t} for i, t in self.CATALOG.get(q, [])]
        with mock.patch.object(resolver.hardcover, "search", side_effect=search):
            return [c["hcid"] for c in resolver._search_candidates(title, "Dan Simmons")], asked

    def test_series_prefix_does_not_hide_the_book(self):
        self.assertEqual(self._search("Hyperion Cantos: Remembering Siri")[0], [1, 2, 3])

    def test_no_second_search_when_the_book_was_found(self):
        self.assertEqual(self._search("Hyperion Cantos: Hyperion")[1], ["Hyperion Cantos: Hyperion Dan Simmons"])
        self.assertEqual(self._search("Remembering Siri")[1], ["Remembering Siri Dan Simmons"])


_CANDIDATE = {"hcid": 5, "title": "X", "authors": ["Y"], "users_count": 9, "pages": 1,
              "release_year": 2000, "compilation": False, "series_names": []}


class ChosenBookLookup(unittest.TestCase):
    def _resolve(self, **book_by_id):
        with mock.patch.object(resolver, "_search_candidates", return_value=[_CANDIDATE]), \
             mock.patch.object(resolver.anthropic, "adjudicate",
                               return_value={"chosen_id": "5", "confidence": 0.95, "reason": "r"}), \
             mock.patch.object(resolver.hardcover, "book_by_id", **book_by_id):
            return resolver.resolve(_BOOK)

    def test_failed_lookup_is_an_error_not_a_proposal(self):
        self.assertEqual(self._resolve(side_effect=RuntimeError("429"))["action"], "error")

    def test_unknown_id_is_no_match(self):
        self.assertEqual(self._resolve(return_value=None)["action"], "none")

    def test_work_without_an_isbn_is_still_proposed(self):
        p = self._resolve(return_value={"hcid": 5, "title": "X", "authors": ["Y"], "isbn": None, "slug": "x"})
        self.assertEqual((p["action"], p["chosen_title"], p["isbn"]), ("propose", "X", None))


class ColophonIsbn(unittest.TestCase):
    def _resolve(self, opf_title):
        other = {"hcid": 77, "title": "Other Book", "authors": ["Y"], "isbn": "9780000000002", "slug": "o"}
        sig = {"opf_isbns": [], "colophon_isbns": ["9780000000002"], "colophon_text": "t", "opf_title": opf_title}
        with mock.patch.object(resolver.hardcover, "book_by_isbn", return_value=other), \
             mock.patch.object(resolver, "_search_candidates", return_value=[]):
            return resolver.resolve(_BOOK, file_signals=sig)

    def test_isbn_of_another_title_is_ignored(self):
        self.assertEqual(self._resolve("X")["action"], "none")
        self.assertEqual(self._resolve(None)["action"], "none")

    def test_isbn_with_the_file_title_is_used(self):
        p = self._resolve("Other Book")
        self.assertEqual((p["action"], p["chosen_id"], p["source"]), ("propose", "77", "epub-colophon-isbn"))


class RefusedHeal(unittest.TestCase):
    def test_wrong_work_is_remembered_and_a_slow_refresh_is_not(self):
        for error, remembered in ((resolver.WrongWorkError("refresh returned 'Z'"), 1),
                                  (RuntimeError("timeout"), 0)):
            store = mock.Mock(**{"skip_map.return_value": {}, "new_run_id.return_value": "run-t"})
            with mock.patch.object(audit, "all_books", return_value=[_BOOK]), \
                 mock.patch.object(resolver, "assert_preconditions"), \
                 mock.patch.object(resolver, "resolve", return_value=_propose(0.95)), \
                 mock.patch.object(resolver, "heal_book", side_effect=error) as heal_book:
                out = resolver.run_resolve(book_ids=[1], apply=True, g=object(), store=store)
            self.assertEqual(heal_book.call_args.kwargs["title"], "X")
            self.assertFalse(out["proposals"][0]["applied"])
            self.assertEqual(store.skip_put.call_count, remembered, error)
            if remembered:
                self.assertEqual(store.skip_put.call_args.args[3], "refused")

    def test_digest_does_not_suggest_applying_it(self):
        p = {**_propose(0.95), "applied": False, "wrong_work": True, "apply_error": "refresh returned 'Z'"}
        text = maintain.render_summary({
            "ts": "t", "apply": True, "ok": False, "aborted": False, "backfill": None,
            "resolve": {"proposals": [p], "skipped": [{"book_id": 2, "action": "refused"}]}})
        self.assertIn("not changed: refresh returned 'Z'", text)
        self.assertNotIn("Matches not applied", text)


class FileIsbn(unittest.TestCase):
    """An ebook of a collection can carry the ISBN of its first book."""

    def _run(self, title, opf_title, isbn_title):
        book = {"book_id": 1, "title": title, "authors": "Hugh Howey"}
        found = {"hcid": "2", "title": isbn_title, "authors": ["Hugh Howey"], "isbn": None, "slug": "s"}
        with mock.patch.object(resolver.hardcover, "book_by_isbn", return_value=found), \
             mock.patch.object(resolver, "_search_candidates", return_value=[]):
            return resolver.resolve(book, file_signals={"opf_isbns": ["9781448150205"], "opf_title": opf_title})

    def test_the_isbn_of_a_book_with_another_title_is_not_used(self):
        for title, opf_title in (("The Wool Trilogy", "The Wool Trilogy"), ("The Wool Trilogy", None),
                                 ("Wool", "The Wool Trilogy")):  # the server can take the title from the ISBN
            self.assertEqual(self._run(title, opf_title, "Wool")["action"], "none")

    def test_the_isbn_of_a_book_with_the_file_title_is_used(self):
        for title, opf_title, isbn_title in (("Woool", "Wool", "Wool"), ("Wool", None, "Wool"),
                                             ("B00ABC", "Silo - Wool (Book 1)", "Wool")):
            p = self._run(title, opf_title, isbn_title)
            self.assertEqual((p["action"], p["chosen_id"], p["isbn"]), ("propose", "2", "9781448150205"))


if __name__ == "__main__":
    unittest.main()
