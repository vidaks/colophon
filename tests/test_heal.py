"""heal_book convergence — a write only counts as a heal if the locked target ISBN
actually landed. wait_for_change also returns on TIMEOUT, so its return alone must
never be recorded as success."""
import os
import tempfile
import unittest
from unittest import mock

from colophon import heal
from colophon.grimmory import Grimmory
from colophon.store import Store

TARGET = "9780000000000"
BEFORE = {"title": "Old", "isbn_13": "bad", "page_count": 1, "cover_updated_on": None}


class FakeG:
    def __init__(self):
        self.puts, self.refreshes = [], []

    def put_identity(self, bid, isbn, hcid, slug, clear=()):
        self.puts.append((bid, isbn, hcid, slug))

    def refresh(self, ids, provider=None):
        self.refreshes.append(list(ids))


class Convergence(unittest.TestCase):
    def setUp(self):
        self.store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        self.g = FakeG()

    def _heal(self, after):
        with mock.patch.object(heal, "snapshot", return_value=BEFORE), \
             mock.patch.object(heal, "wait_for_change", return_value=after):
            return heal.heal_book(self.g, self.store, "run-t", 5, TARGET, "1", "s",
                                  dry_run=False)

    def test_converged_records_ok(self):
        res = self._heal({**BEFORE, "title": "New", "isbn_13": "978-0-000-00000-0"})
        self.assertTrue(res["ok"])
        row = self.store.recent(1)[0]
        self.assertTrue(row["ok"])
        self.assertIsNone(row["error"])

    def test_timeout_without_landing_raises_and_records_failure(self):
        with self.assertRaises(heal.ConvergenceError):
            self._heal(dict(BEFORE))  # snapshot unchanged — the refresh never landed
        row = self.store.recent(1)[0]
        self.assertFalse(row["ok"])
        self.assertIn("did not land", row["error"])

    def test_dry_run_writes_nothing(self):
        with mock.patch.object(heal, "snapshot", return_value=BEFORE):
            res = heal.heal_book(self.g, self.store, "run-t", 5, TARGET, dry_run=True)
        self.assertTrue(res["ok"])
        self.assertEqual(self.g.puts, [])


class RevertCoversFailedWrites(unittest.TestCase):
    """A heal that raised AFTER put_identity has already locked the target identity;
    revert must replay its before-state even though the row is ok=0."""

    def test_failed_heal_row_is_reverted(self):
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        g = FakeG()
        g.put_metadata = lambda bid, meta, **kw: g.puts.append((bid, meta))
        with mock.patch.object(heal, "snapshot", return_value=BEFORE), \
             mock.patch.object(heal, "wait_for_change", return_value=dict(BEFORE)):
            with self.assertRaises(heal.ConvergenceError):
                heal.heal_book(g, store, "run-t", 5, TARGET, "1", "s", dry_run=False)
            g.puts.clear()
            _, results = heal.revert_run(g, store, "run-t", dry_run=False)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["ok"])
        self.assertEqual(g.puts[0][0], 5)              # before-state re-PUT
        self.assertEqual(g.puts[0][1]["isbn13"], "bad")

    def test_dry_rows_still_excluded(self):
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        with mock.patch.object(heal, "snapshot", return_value=BEFORE):
            heal.heal_book(FakeG(), store, "run-t", 5, TARGET, dry_run=True)
        _, results = heal.revert_run(FakeG(), store, "run-t", dry_run=True)
        self.assertEqual(results, [])


class PutMetadataReplaceMode(unittest.TestCase):
    def test_put_metadata_defaults_to_replace_when_provided(self):
        g = Grimmory.__new__(Grimmory)
        calls = []
        g._call = lambda method, path, body=None: (calls.append((method, path, body)) or (200, "{}"))
        g.put_series(10, series_name="Dune", series_number=1)
        self.assertEqual(len(calls), 1)
        method, path, body = calls[0]
        self.assertEqual(method, "PUT")
        self.assertIn("replaceMode=REPLACE_WHEN_PROVIDED", path)
        self.assertEqual(body["metadata"], {"seriesName": "Dune", "seriesNumber": 1.0})


class PutIdentityWithoutIsbn(unittest.TestCase):
    def _put(self, *args):
        g = Grimmory.__new__(Grimmory)
        calls = []
        g._call = lambda method, path, body=None: (calls.append(body) or (200, "{}"))
        g.put_identity(5, *args)
        return calls[0]

    def test_clears_and_locks_both_isbns(self):
        body = self._put(None, "1171070", "slug")
        self.assertEqual(body["clearFlags"], {"isbn13": True, "isbn10": True})
        self.assertTrue(body["metadata"]["isbn13Locked"])
        self.assertTrue(body["metadata"]["isbn10Locked"])

    def test_clears_the_named_fields_as_well(self):
        g, calls = Grimmory.__new__(Grimmory), []
        g._call = lambda method, path, body=None: (calls.append(body) or (200, "{}"))
        g.put_identity(5, None, "1", clear=["subtitle"])
        self.assertEqual(calls[0]["clearFlags"], {"subtitle": True, "isbn13": True, "isbn10": True})

    def test_isbn_heal_clears_nothing(self):
        self.assertEqual(self._put(TARGET, "1", "s")["clearFlags"], {})


class RefreshProviders(unittest.TestCase):
    def _options(self, **kw):
        g, sent = Grimmory.__new__(Grimmory), []
        g.settings = lambda: {"defaultMetadataRefreshOptions": {"fieldOptions": {
            "title": {"p1": "Hardcover", "p2": "Google"}, "cover": {"p1": "Google", "p2": "Hardcover"},
            "asin": {"p1": "Google", "p2": None}, "tags": None}}}
        g._call = lambda method, path, body=None: (sent.append(body) or (200, "{}"))
        g.refresh([1], **kw)
        return sent[0]["options"]["refreshOptions"]["fieldOptions"]

    def test_one_provider(self):
        self.assertEqual(self._options(provider="Hardcover"),
                         {"title": {"p1": "Hardcover"}, "cover": {"p1": "Hardcover"}})

    def test_server_defaults(self):
        self.assertEqual(self._options()["title"], {"p1": "Hardcover", "p2": "Google"})


class LiveBook:
    """A server stand-in: `refreshed` is what a metadata refresh turns the book into."""

    def __init__(self, book, refreshed):
        self.book, self.refreshed, self.refreshes = dict(book), refreshed, 0
        self.providers = []
        self.columns = {k: c for k, c in heal._RESTORED_FIELDS + heal._RESTORED_LOCKS}

    def put_identity(self, bid, isbn, hcid, slug, clear=()):
        self.book.update({self.columns[k]: None for k in clear})
        self.book.update(isbn_13=isbn, hardcover_book_id=hcid, hardcover_id=slug, isbn_13_locked=1)

    def put_metadata(self, bid, meta, clear_flags=None):
        self.book.update({self.columns[k]: v for k, v in meta.items()})
        self.book.update({self.columns[k]: None for k in (clear_flags or {})})

    def refresh(self, ids, provider=None):
        self.providers.append(provider)
        self.refreshes += 1
        self.book.update(self.refreshed)

    def snapshot(self, bid):
        return dict(self.book)


class LiveBookCase(unittest.TestCase):
    def setUp(self):
        self.store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))

    def _patched(self, g):
        return (mock.patch.object(heal, "snapshot", side_effect=g.snapshot),
                mock.patch.object(heal, "wait_for_change", side_effect=lambda bid, sig: g.snapshot(bid)),
                mock.patch.object(heal.time, "sleep"))

    def _run(self, g, fn, *args, **kw):
        a, b, c = self._patched(g)
        with a, b, c:
            return fn(g, self.store, "run-t", 922, *args, **kw)


class RefreshedTitle(LiveBookCase):
    CENTAUR = {"title": "Death Of The Centaur", "subtitle": None, "isbn_13": "9783453156395",
               "isbn_13_locked": 0, "hardcover_book_id": "2189648", "hardcover_id": "orphans",
               "series_name": "Hyperion Cantos", "series_number": 4.5, "page_count": 46,
               "cover_updated_on": "a"}
    WRONG = {"title": "The Fall of Hyperion", "series_number": 2, "page_count": 530, "cover_updated_on": "b"}

    def _heal(self, g):
        return self._run(g, heal.heal_book, None, "1171070", "the-death-of-the-centaur",
                         dry_run=False, title="The Death of the Centaur")

    def test_another_work_is_refused_and_the_book_restored(self):
        g = LiveBook(self.CENTAUR, self.WRONG)
        with self.assertRaises(heal.WrongWorkError):
            self._heal(g)
        for col in ("title", "isbn_13", "hardcover_book_id", "series_number", "page_count"):
            self.assertEqual(g.book[col], self.CENTAUR[col], col)
        self.assertFalse(g.book["isbn_13_locked"])
        self.assertFalse(self.store.recent(1)[0]["ok"])

    def test_requested_work_is_accepted(self):
        g = LiveBook(self.CENTAUR, {"title": "The Death of the Centaur", "cover_updated_on": "b"})
        self.assertTrue(self._heal(g)["ok"])
        self.assertEqual(g.providers, ["Hardcover"])

    def test_book_with_an_isbn_asks_every_provider(self):
        g = LiveBook(self.CENTAUR, {"title": "T", "cover_updated_on": "b"})
        self._run(g, heal.heal_book, TARGET, "1", "s", dry_run=False, title="T")
        self.assertEqual(g.providers, [None])

    def test_details_of_the_previous_work_are_cleared(self):
        book = {**self.CENTAUR, "subtitle": "Roman", "description": "Another book",
                "publisher": "Heyne", "publisher_locked": 1}
        g = LiveBook(book, {"title": "The Death of the Centaur", "cover_updated_on": "b"})
        self._heal(g)
        self.assertEqual([g.book[c] for c in ("subtitle", "description", "page_count")], [None] * 3)
        self.assertEqual(g.book["publisher"], "Heyne")

    def test_refused_heal_and_revert_bring_the_details_back(self):
        book = {**self.CENTAUR, "subtitle": "Roman", "description": "A \"quoted\"\nblurb"}
        refused = LiveBook(book, self.WRONG)
        with self.assertRaises(heal.WrongWorkError):
            self._heal(refused)
        self.assertEqual(refused.book["description"], book["description"])

        healed = LiveBook(book, {"title": "The Death of the Centaur", "cover_updated_on": "b"})
        self._heal(healed)
        a, b, c = self._patched(healed)
        with a, b, c:
            heal.revert_run(healed, self.store, "run-t", dry_run=False)
        self.assertEqual((healed.book["subtitle"], healed.book["description"]), ("Roman", book["description"]))

    def test_details_stay_when_the_identity_does_not_change(self):
        same = {"hardcover_book_id": "7", "isbn_13": None, "description": "Right"}
        self.assertEqual(heal._stale_details(same, None, 7), [])
        self.assertEqual(heal._stale_details({**same, "isbn_13": TARGET}, None, 7), ["description"])
        self.assertEqual(heal._stale_details({**same, "isbn_13": "9780000000002"}, TARGET, 7), [])
        self.assertEqual(heal._stale_details(same, TARGET, None), [])

    def test_details_of_another_entry_are_cleared_with_an_isbn_too(self):
        # "The Best of Frank Herbert" kept the subtitle of "The Best of Frank Deford".
        book = {**self.CENTAUR, "subtitle": "I'm Just Getting Started...", "publisher": "Heyne", "publisher_locked": 1}
        for hcid in ("2189648", None):
            g = LiveBook({**book, "hardcover_book_id": hcid}, {"title": "T", "page_count": 155})
            self._run(g, heal.heal_book, TARGET, "1", "s", dry_run=False)
            self.assertEqual([g.book[c] for c in ("subtitle", "page_count", "publisher")], [None, 155, "Heyne"])

    def test_cleared_details_come_back_when_the_refresh_never_lands(self):
        book = {**self.CENTAUR, "subtitle": "Roman", "description": "Text"}
        for title in (None, book["title"]):  # a title the book already has does not show a refresh
            g = LiveBook(book, {})
            with self.assertRaises(heal.ConvergenceError) as caught:
                self._run(g, heal.heal_book, TARGET, "1", "s", dry_run=False, title=title)
            self.assertNotIsInstance(caught.exception, heal.WrongWorkError)
            for col in ("subtitle", "description", "page_count", "isbn_13", "hardcover_book_id"):
                self.assertEqual(g.book[col], book[col], col)
            self.assertFalse(self.store.recent(1)[0]["ok"])

    def test_cleared_details_come_back_when_the_server_fails(self):
        book = {**self.CENTAUR, "subtitle": "Roman"}
        g = LiveBook(book, {})
        g.refresh = mock.Mock(side_effect=RuntimeError("server error 500"))
        with self.assertRaisesRegex(RuntimeError, "server error 500"):
            self._run(g, heal.heal_book, TARGET, "1", "s", dry_run=False)
        self.assertEqual((g.book["subtitle"], g.book["hardcover_book_id"]), ("Roman", "2189648"))
        self.assertIn("server error 500; previous metadata restored", self.store.recent(1)[0]["error"])

    def test_a_refresh_that_brings_only_a_description_has_landed(self):
        g = LiveBook({**self.CENTAUR, "description": "Old"}, {"description": "New"})
        self.assertTrue(self._run(g, heal.heal_book, TARGET, "1", "s", dry_run=False)["ok"])
        self.assertEqual(g.book["description"], "New")

    def test_refresh_that_never_lands_can_be_retried(self):
        g = LiveBook(self.CENTAUR, {})
        with self.assertRaises(heal.ConvergenceError) as caught:
            self._heal(g)
        self.assertNotIsInstance(caught.exception, heal.WrongWorkError)
        self.assertEqual(g.book["hardcover_book_id"], "2189648")

    def test_failed_restore_is_reported(self):
        g = LiveBook(self.CENTAUR, self.WRONG)
        g.put_metadata = mock.Mock(side_effect=RuntimeError("server down"))
        with self.assertRaisesRegex(heal.WrongWorkError, "restoring the previous metadata failed: server down"):
            self._heal(g)

    def test_refresh_is_recorded_and_revert_restores_the_title(self):
        book = {**self.CENTAUR, "title": "Łańcuch dowodzenia"}
        g = LiveBook(book, {"title": "Chains of Command", "cover_updated_on": "b"})
        self._run(g, heal.heal_refresh, title="Chains of Command")
        self.assertEqual(self.store.recent(1)[0]["action"], "heal-refresh")
        a, b, c = self._patched(g)
        with a, b, c:
            heal.revert_run(g, self.store, "run-t", dry_run=False)
        self.assertEqual(g.book["title"], "Łańcuch dowodzenia")


class FileDetails(LiveBookCase):
    """A novella linked to a business book. The refresh empties what Hardcover does not have."""
    RUNNER = {"title": "The Runner", "isbn_13": "9780748129010", "hardcover_book_id": "788268",
              "subtitle": "Why putting everything in its place isn't such a bright idea", "page_count": 161,
              "description": "<p>A <em>Silo</em> story</p>", "publisher": "Podium", "language": "en",
              "asin": "B00BUYGSNS", "published_date": "2013-01-16", "categories": ["Business", "Science Fiction"]}
    EMPTIED = {"title": "The Runner", "page_count": 57, "description": None, "publisher": None, "language": "en",
               "asin": None, "published_date": "2013-01-01", "categories": []}
    IN_FILE = {"description": {"a silo story"}, "publisher": {"podium"}, "published_date": {"2013 01 16"},
               "language": {"en"}, "asin": {"b00b2qzh68", "b00buygsns"}, "categories": {"science fiction"}}

    def _run(self, g, fn, *args, in_file=IN_FILE, **kw):
        with mock.patch.object(heal, "epub_path", return_value="book.epub"), \
             mock.patch.object(heal.epub, "details", return_value=in_file):
            return super()._run(g, fn, *args, **kw)

    def _heal_runner(self, g, **kw):
        return self._run(g, heal.heal_book, None, "479835", "the-runner", dry_run=False, title="The Runner", **kw)

    def test_values_that_the_file_confirms_are_put_back(self):
        g = LiveBook(self.RUNNER, self.EMPTIED)
        after = self._heal_runner(g)["after"]
        for col in ("description", "publisher", "asin"):
            self.assertEqual(g.book[col], self.RUNNER[col], col)
        self.assertEqual(g.book["categories"], ["Science Fiction"])
        self.assertIsNone(g.book["subtitle"])
        self.assertEqual((g.book["page_count"], g.book["published_date"]), (57, "2013-01-01"))
        self.assertEqual(after["description"], self.RUNNER["description"])

    def test_values_that_the_file_does_not_have_stay_empty(self):
        for in_file in ({}, {col: {"another value"} for col in self.IN_FILE}):
            g = LiveBook(self.RUNNER, self.EMPTIED)
            self._heal_runner(g, in_file=in_file)
            self.assertEqual([g.book[c] for c in ("description", "publisher", "asin", "categories")],
                             [None, None, None, []])

    def test_a_new_value_is_not_replaced(self):
        g = LiveBook(self.RUNNER, {**self.EMPTIED, "description": "From Hardcover"})
        self._heal_runner(g)
        self.assertEqual(g.book["description"], "From Hardcover")

    def test_a_refresh_of_the_same_entry_keeps_them_too(self):
        g = LiveBook(self.RUNNER, {**self.EMPTIED, "cover_updated_on": "b"})
        self._run(g, heal.heal_refresh, title="The Runner")
        self.assertEqual(g.book["description"], self.RUNNER["description"])

    def test_a_failed_put_back_fails_the_heal_and_restores_the_book(self):
        g = LiveBook(self.RUNNER, self.EMPTIED)
        put, calls = g.put_metadata, []

        def fail_once(*args, **kw):
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError("server error 500")
            put(*args, **kw)

        g.put_metadata = fail_once
        with self.assertRaisesRegex(RuntimeError, "server error 500"):
            self._heal_runner(g)
        for col, value in self.RUNNER.items():
            self.assertEqual(g.book[col], value, col)
        self.assertFalse(self.store.recent(1)[0]["ok"])

    def test_revert_restores_every_value(self):
        g = LiveBook(self.RUNNER, self.EMPTIED)
        self._heal_runner(g, in_file={})
        a, b, c = self._patched(g)
        with a, b, c:
            heal.revert_run(g, self.store, "run-t", dry_run=False)
        for col, value in self.RUNNER.items():
            self.assertEqual(g.book[col], value, col)


if __name__ == "__main__":
    unittest.main()
