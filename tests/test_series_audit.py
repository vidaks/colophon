"""series_audit categorization + the maintain series phase. No network, no writes."""
import os
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from colophon import heal, maintain, oversight, series_audit
from colophon.store import Store


def _stub_lookup(mapping):
    """Replace series_audit's Hardcover lookup with a dict keyed by hcid."""
    series_audit.audit._book_by_id = lambda hcid: mapping.get(str(hcid))


def _row(**kw):
    d = {"book_id": 1, "title": "T", "hcid": "100", "series_name": "", "series_number": "",
         "isbn": "", "num_locked": False, "name_locked": False}
    d.update(kw)
    return d


class AuditOne(unittest.TestCase):
    def setUp(self):
        self._orig = series_audit.audit._book_by_id

    def tearDown(self):
        series_audit.audit._book_by_id = self._orig

    def test_ungrouped_heals_to_canonical(self):
        # null series_name + non-canonical 13-char ISBN + Hardcover series → heal.
        _stub_lookup({"100": {"title": "T", "series": "Foundation", "position": 2,
                              "isbn": "9780553293357"}})
        b = _row(series_name="", isbn="9788424117788")  # foreign edition
        cat, reason, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "series-name-missing")
        self.assertEqual(fix, ("9780553293357", "100"))
        self.assertIn("Foundation", reason)

    def test_ungrouped_standalone_is_left(self):
        _stub_lookup({"100": {"series": None, "position": None, "isbn": "9780553293357"}})
        cat, _, fix = series_audit.audit_one(_row(isbn="9780553293357"), {})
        self.assertEqual(cat, "no-series")
        self.assertIsNone(fix)

    def test_ungrouped_title_must_corroborate_hcid(self):
        # The hcid's title is a different work, so nothing may be written from it.
        _stub_lookup({"100": {"title": "Foundation and Empire", "series": "Foundation",
                              "position": 2, "isbn": "9780553293357"}})
        b = _row(title="Foundation", series_name="", isbn="9788424117788")
        cat, reason, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "series-mismatch")
        self.assertIsNone(fix)
        self.assertIn("does not corroborate", reason)

    def test_ungrouped_already_canonical_refreshes_to_rederive(self):
        # Already on the canonical ISBN, so a REPLACE_MISSING refresh derives the series.
        _stub_lookup({"100": {"title": "T", "series": "Dune", "position": 1,
                              "isbn": "9780441013593"}})
        cat, reason, fix = series_audit.audit_one(_row(isbn="978-0-441-01359-3"), {})
        self.assertEqual(cat, "series-name-missing")
        self.assertEqual(fix, (series_audit.REFRESH_MISSING, "100"))
        self.assertIn("refresh to re-derive", reason)

    def test_ungrouped_no_canonical_isbn_refreshes_to_rederive(self):
        # No canonical ISBN to change to, so a REPLACE_MISSING refresh derives the series.
        _stub_lookup({"100": {"title": "T", "series": "Dune", "position": 1, "isbn": None}})
        cat, reason, fix = series_audit.audit_one(_row(isbn="9788424117788"), {})
        self.assertEqual(cat, "series-name-missing")
        self.assertEqual(fix, (series_audit.REFRESH_MISSING, "100"))

    def test_ungrouped_name_locked_not_healed(self):
        _stub_lookup({"100": {"title": "T", "series": "Dune", "position": 1,
                              "isbn": "9780441013593"}})
        cat, reason, fix = series_audit.audit_one(_row(isbn="9788424117788", name_locked=True), {})
        self.assertEqual(cat, "series-name-missing")
        self.assertIsNone(fix)
        self.assertIn("LOCKED", reason)

    def test_no_hcid_left(self):
        cat, _, fix = series_audit.audit_one(_row(hcid="", series_name="Dune"), {})
        self.assertEqual(cat, "no-hcid")
        self.assertIsNone(fix)

    def test_number_mismatch_still_heals(self):
        _stub_lookup({"100": {"title": "T", "series": "Dune", "position": 5,
                              "isbn": "9780441013593"}})
        b = _row(series_name="Dune", series_number="2", isbn="9788424117788")
        cat, _, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "number-mismatch")
        self.assertEqual(fix, ("9780441013593", "100"))

    def test_number_mismatch_wrong_volume_not_healed(self):
        # The wrong VOLUME of the right series: a heal would lock the wrong book.
        _stub_lookup({"100": {"title": "Foundation and Empire", "series": "Foundation",
                              "position": 2, "isbn": "9780553293357"}})
        b = _row(title="Foundation", series_name="Foundation", series_number="1",
                 isbn="9788424117788")
        cat, reason, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "number-mismatch")
        self.assertIsNone(fix)
        self.assertIn("not auto-healed", reason)

    def test_uses_featured_position_not_the_lowest_membership(self):
        # The server derives the FEATURED series, so a comparison with the default (lowest)
        # position would heal this book again on every run.
        _stub_lookup({"100": {
            "title": "Drive", "isbn": "9780356519371",
            "series": "The Expanse (Chronological)", "position": 0.1,  # default (lowest)
            "featured": {"series": "The Expanse", "position": 2.7},
        }})
        b = _row(series_name="The Expanse", series_number="2.7", isbn="9780356519371")
        cat, _, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "number-ok")
        self.assertIsNone(fix)

    def test_locked_alternate_series_is_accepted_not_moved(self):
        # A user-locked alternate Hardcover membership is preserved; an unlocked one
        # converges to Hardcover's featured series via DIRECT_SERIES.
        _stub_lookup({"100": {
            "title": "The B-Team", "isbn": "9781466830516",
            "series": "The Human Division", "position": 1,
            "featured": {"series": "The Human Division", "position": 1},
            "memberships": [{"series": "The Human Division", "position": 1},
                            {"series": "Old Man's War", "position": 5.01}],
        }})
        locked = _row(title="The Human Division #1: The B-Team", series_name="Old Man's War",
                      series_number="5", isbn="9781466830516", name_locked=True)
        cat, _, fix = series_audit.audit_one(locked, {})
        self.assertEqual(cat, "alt-series")
        self.assertIsNone(fix)

        unlocked = _row(title="The Human Division #1: The B-Team", series_name="Old Man's War",
                        series_number="5", isbn="9781466830516", name_locked=False)
        cat2, _, fix2 = series_audit.audit_one(unlocked, {})
        self.assertEqual(cat2, "series-name-variant")
        self.assertEqual(fix2, (series_audit.DIRECT_SERIES, "The Human Division", 1))

    def test_corrupt_series_name_heals_directly_when_unlocked_and_manual_when_locked(self):
        _stub_lookup({"100": {
            "title": "The B-Team", "isbn": "9781466830516",
            "series": "The Human Division", "position": 1,
            "featured": {"series": "The Human Division", "position": 1},
            "memberships": [{"series": "The Human Division", "position": 1},
                            {"series": "Old Man's War", "position": 5.01}],
        }})
        unlocked = _row(title="The Human Division #1: The B-Team", series_name="[Old Man's War",
                        series_number="5", isbn="9781466830516")
        cat, _, fix = series_audit.audit_one(unlocked, {})
        self.assertEqual(cat, "series-name-variant")
        self.assertEqual(fix, (series_audit.DIRECT_SERIES, "The Human Division", 1))

        locked = _row(title="The Human Division #1: The B-Team", series_name="[Old Man's War",
                      series_number="5", isbn="9781466830516", name_locked=True)
        cat_l, _, fix_l = series_audit.audit_one(locked, {})
        self.assertEqual(cat_l, "series-name-variant")
        self.assertIsNone(fix_l)
        self.assertEqual(series_audit._rename_target(locked), "Old Man's War")

    def test_rename_target_variant_points_at_featured(self):
        # An unhealable variant (on canonical, title matches) renames to the FEATURED series.
        _stub_lookup({"100": {"title": "The Way of Kings", "series": "The Stormlight Archive",
                              "position": 1, "isbn": "9780765326355"}})
        b = _row(title="The Way of Kings", series_name="Cosmere Saga", isbn="9780765326355")
        self.assertEqual(series_audit._rename_target(b), "The Stormlight Archive")

    def test_number_ok(self):
        _stub_lookup({"100": {"series": "Dune", "position": 5, "isbn": "9780441013593"}})
        b = _row(series_name="Dune", series_number="5")
        cat, _, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "number-ok")
        self.assertIsNone(fix)

    def test_series_name_variant_heals_when_title_matches(self):
        # The title matches the hcid, so only the series name is wrong.
        _stub_lookup({"100": {"title": "The Way of Kings", "series": "The Stormlight Archive",
                              "position": 1, "isbn": "9780765326355"}})
        b = _row(title="The Way of Kings", series_name="Cosmere Saga",
                 series_number="1", isbn="9788401021234")  # foreign edition
        cat, _, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "series-name-variant")
        self.assertEqual(fix, ("9780765326355", "100"))

    def test_series_name_variant_already_canonical_heals_directly(self):
        _stub_lookup({"100": {"title": "The Way of Kings", "series": "The Stormlight Archive",
                              "position": 1, "isbn": "9780765326355"}})
        b = _row(title="The Way of Kings", series_name="Cosmere Saga", isbn="9780765326355")
        cat, _, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "series-name-variant")
        self.assertEqual(fix, (series_audit.DIRECT_SERIES, "The Stormlight Archive", 1))

    def test_series_unknown_to_hardcover_is_kept(self):
        _stub_lookup({"100": {"title": "Saturation Point", "series": None, "position": None,
                              "isbn": "9781837861743"}})
        b = _row(title="Saturation Point", series_name="Terrible Worlds: Transformations",
                 series_number="1", isbn="9781837861743")
        cat, _, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "series-unconfirmed")
        self.assertIsNone(fix)

    def _locked(self, **kw):
        _stub_lookup({"100": {"title": "Chains of Command", "series": "Frontlines",
                              "position": 4, "isbn": "9781503950320"}})
        b = _row(title="Łańcuch dowodzenia", isbn="9781503950320", **kw)
        b["isbn_locked"] = True
        return series_audit.audit_one(b, {})

    def test_stale_locked_title_refreshes_when_the_series_agrees(self):
        cat, _, fix = self._locked(series_name="Frontlines", series_number="4")
        self.assertEqual(cat, "stale-refresh")
        self.assertEqual(fix, (series_audit.REFRESH_ALL, "Chains of Command"))

    def test_locked_title_without_series_agreement_is_reported_only(self):
        for kw in ({"series_name": "Frontlines", "series_number": "5"},
                   {"series_name": "Dune", "series_number": "4"}, {"series_name": "Frontlines"}, {}):
            cat, _, fix = self._locked(**kw)
            self.assertEqual((cat, fix), ("series-mismatch", None), kw)

    def test_shared_hcid_misseed_routes_to_series_mismatch(self):
        _stub_lookup({"470676": {"title": "Shards of Earth", "series": "The Final Architecture",
                                 "position": 1, "isbn": "9780316705844"}})
        b = _row(title="Salvation's Child", hcid="470676", series_name="The Final Architecture",
                 series_number="1")
        cat, _, fix = series_audit.audit_one(
            b, {"470676": 2}, {"470676": ["Shards of Earth", "Salvation's Child"]})
        self.assertEqual(cat, "series-mismatch")
        self.assertIsNone(fix)

    def test_series_mismatch_deferred_when_title_also_differs(self):
        # Name AND title disagree, so the hcid is suspect and must not be locked.
        _stub_lookup({"100": {"title": "Dune", "series": "Dune", "position": 1,
                              "isbn": "9780441013593"}})
        b = _row(title="The Hobbit", series_name="Middle-earth", series_number="1")
        cat, _, fix = series_audit.audit_one(b, {})
        self.assertEqual(cat, "series-mismatch")
        self.assertIsNone(fix)


class RunSurvey(unittest.TestCase):
    """run() must fold the ungrouped survey in and categorize it (apply=False)."""

    def setUp(self):
        self._db, self._lookup = series_audit.grimmory._db, series_audit.audit._book_by_id

        def fake_db(sql):
            if "series_name IS NULL OR" in sql:  # ungrouped survey
                return "9\tThe Ungrouped One\t200\t9788424117788\t0"
            return ""  # no books already carrying a series_name

        series_audit.grimmory._db = fake_db
        _stub_lookup({"200": {"title": "The Ungrouped One", "series": "Foundation",
                              "position": 3, "isbn": "9780553293357"}})

    def tearDown(self):
        series_audit.grimmory._db, series_audit.audit._book_by_id = self._db, self._lookup

    def test_ungrouped_book_is_categorized(self):
        res = series_audit.run(apply=False)
        self.assertEqual(res["total"], 1)
        recs = res["categories"]["series-name-missing"]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["fix"], ("9780553293357", "200"))


class RunRegroup(unittest.TestCase):
    """An ungrouped book that needs no ISBN swap is re-derived via one batched
    REPLACE_MISSING refresh — never the ISBN-swap heal path."""

    def setUp(self):
        self._db = series_audit.grimmory._db
        self._lookup = series_audit.audit._book_by_id
        self._precond = series_audit.assert_preconditions
        series_audit.assert_preconditions = lambda g: None

        def fake_db(sql):
            if "series_name IS NULL OR" in sql:  # ungrouped book 9, already on canonical ISBN
                return "9\tThe Ungrouped One\t200\t9780553293357\t0"
            return ""

        series_audit.grimmory._db = fake_db
        _stub_lookup({"200": {"title": "The Ungrouped One", "series": "Foundation",
                              "position": 3, "isbn": "9780553293357"}})

    def tearDown(self):
        series_audit.grimmory._db = self._db
        series_audit.audit._book_by_id = self._lookup
        series_audit.assert_preconditions = self._precond

    def test_dry_run_flags_refresh_missing_but_calls_nothing(self):
        res = series_audit.run(apply=False)
        rec = res["categories"]["series-name-missing"][0]
        self.assertEqual(rec["fix"], (series_audit.REFRESH_MISSING, "200"))
        self.assertFalse(rec["applied"])
        self.assertEqual(res["regrouped"], 0)

    def test_apply_batches_one_replace_missing_refresh(self):
        class FakeGrimmory:
            def __init__(self):
                self.calls = []

            def refresh(self, ids, refresh_covers=True, replace_mode="REPLACE_ALL"):
                self.calls.append((list(ids), replace_mode))
                return "ok"

        g = FakeGrimmory()
        res = series_audit.run(apply=True, g=g, store=None)
        self.assertEqual(res["regrouped"], 1)
        self.assertEqual(g.calls, [([9], "REPLACE_MISSING")])
        self.assertTrue(res["categories"]["series-name-missing"][0]["applied"])

    def _apply(self, g, book):
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        with mock.patch.object(heal, "snapshot", side_effect=lambda bid: dict(book)), \
             mock.patch.object(series_audit.grimmory, "snapshot", side_effect=lambda bid: dict(book)), \
             mock.patch.object(series_audit.grimmory.time, "sleep"):
            res = series_audit.run(apply=True, g=g, store=store)
            if res["run_id"]:
                heal.revert_run(g, store, res["run_id"], dry_run=False)
        return res, [r for r in store.recent(9) if r["action"] != "revert"]

    def test_batch_is_recorded_and_revert_empties_the_filled_fields(self):
        book = {"title": "The Ungrouped One", "series_name": None, "description": None}
        filled = {}

        class Server:
            def refresh(self, ids, refresh_covers=True, replace_mode="REPLACE_ALL"):
                filled.update(series_name="Foundation", description="Text")
                book.update(filled)

            def put_metadata(self, bid, meta, clear_flags=None):
                filled["cleared"] = clear_flags
                filled["title"] = meta["title"]

        res, rows = self._apply(Server(), book)
        self.assertEqual(res["regrouped"], 1)
        self.assertEqual([(r["action"], r["book_id"], r["ok"], r["run_id"]) for r in rows],
                         [("refresh-missing", 9, 1, res["run_id"])])
        self.assertEqual(filled["cleared"], {"seriesName": True, "description": True})
        self.assertEqual(filled["title"], "The Ungrouped One")

    def test_only_a_refresh_that_may_have_started_is_recorded(self):
        for error, recorded in ((series_audit.grimmory.GrimmoryError("500"), 0),
                                (urllib.error.URLError("refused"), 0), (TimeoutError("slow"), 1)):
            g = mock.Mock()
            g.refresh.side_effect = error
            res, rows = self._apply(g, {"title": "The Ungrouped One"})
            self.assertEqual((res["regrouped"], res["errors"]), (0, 1))
            self.assertEqual([r["ok"] for r in rows], [0] * recorded)

    def test_oversight_counts_the_refresh_as_a_write(self):
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        for run in ("run-1", "run-2"):
            store.record(run, 9, "refresh-missing", False, True)
        res = oversight.review(store)
        self.assertEqual((res["writes"], res["verdict"]), (2, "DRIFT"))


class _FakeStore:
    """Minimal store exposing just the verdict-cache surface run() touches."""

    def __init__(self, cache=None):
        self.cache = dict(cache or {})  # book_id -> (fingerprint, verdict, expires_at)
        self.puts, self.deletes = [], []

    def series_verdict_map(self):
        return dict(self.cache)

    def series_verdict_put(self, book_id, fingerprint, verdict, expires_at):
        self.puts.append((book_id, fingerprint, verdict))
        self.cache[book_id] = (fingerprint, verdict, expires_at)

    def series_verdict_delete(self, book_id):
        self.deletes.append(book_id)
        self.cache.pop(book_id, None)

    def series_verdict_prune(self, before=None):
        return 0

    def new_run_id(self):
        return "run-test"


class VerdictCache(unittest.TestCase):
    """A settled verdict is cached and then re-used without re-querying Hardcover,
    unless the identity changed, the entry expired, --force, or the book is a dup."""

    def setUp(self):
        self._db, self._lookup = series_audit.grimmory._db, series_audit.audit._book_by_id
        self.lookups = []

        def fake_db(sql):
            if "series_name IS NULL OR" in sql:  # no ungrouped books
                return ""
            # one in-series book that is correct → number-ok (cacheable)
            return "9\tDune 5\t100\tDune\t5\t9780441013593\t0\t0"

        def counting_lookup(hcid):
            self.lookups.append(hcid)
            return {"series": "Dune", "position": 5, "isbn": "9780441013593", "title": "Dune"}

        series_audit.grimmory._db = fake_db
        series_audit.audit._book_by_id = counting_lookup

    def tearDown(self):
        series_audit.grimmory._db, series_audit.audit._book_by_id = self._db, self._lookup

    def _fp(self):
        return series_audit._cache_key(
            _row(title="Dune 5", isbn="9780441013593", series_name="Dune", series_number="5"))

    def test_changed_title_spelling_or_lock_is_requeried(self):
        base = "9\tDune 5\t100\tDune\t5\t9780441013593\t0\t0\t0"
        for row in (base.replace("Dune 5", "Dune Messiah"), base.replace("\tDune\t", "\tDUNE\t"),
                    *(base[:-5] + locks for locks in ("1\t0\t0", "0\t1\t0", "0\t0\t1"))):
            store = _FakeStore({9: (self._fp(), "number-ok", time.time() + 1e6)})
            self.lookups.clear()
            with mock.patch.object(series_audit.grimmory, "_db",
                                   lambda sql: "" if "series_name IS NULL OR" in sql else row):
                series_audit.run(store=store)
            self.assertEqual(len(self.lookups), 1, row)

    def test_forced_run_drops_a_verdict_that_no_longer_holds(self):
        store = _FakeStore({9: (self._fp(), "number-ok", time.time() + 1e6)})
        with mock.patch.object(series_audit.audit, "_book_by_id", return_value={
                "series": "Dune", "position": 6, "isbn": "9780441013593", "title": "Dune 5"}):
            series_audit.run(store=store, force=True)
        self.assertEqual(store.deletes, [9])

    def test_unchanged_book_with_a_fresh_entry_is_not_requeried(self):
        store = _FakeStore({9: (self._fp(), "number-ok", time.time() + 1e6)})
        series_audit.run(store=store)
        self.assertEqual(self.lookups, [])

    def test_miss_caches_then_hit_skips_the_lookup(self):
        store = _FakeStore()
        r1 = series_audit.run(store=store)
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(r1["cached"], 0)
        self.assertEqual([p[2] for p in store.puts], ["number-ok"])

        self.lookups.clear()
        r2 = series_audit.run(store=store)
        self.assertEqual(self.lookups, [])        # cache hit — no Hardcover query
        self.assertEqual(r2["cached"], 1)
        self.assertEqual(len(r2["categories"]["number-ok"]), 1)

    def test_force_bypasses_the_cache(self):
        store = _FakeStore({9: (self._fp(), "number-ok", time.time() + 1e6)})
        series_audit.run(store=store, force=True)
        self.assertEqual(len(self.lookups), 1)    # re-queried despite a fresh entry

    def test_expired_entry_is_requeried(self):
        store = _FakeStore({9: (self._fp(), "number-ok", time.time() - 1)})
        series_audit.run(store=store)
        self.assertEqual(len(self.lookups), 1)

    def test_changed_identity_is_requeried(self):
        store = _FakeStore({9: ("stale-fingerprint", "number-ok", time.time() + 1e6)})
        series_audit.run(store=store)
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(store.deletes, [])       # overwritten by a fresh put, not deleted


class StaleRefreshRun(unittest.TestCase):
    """A refresh that returns another title is not repeated on every run."""

    def test_refused_refresh_is_cached(self):
        db = lambda sql: ("" if "series_name IS NULL OR" in sql else  # noqa: E731
                          "9\tStary\t100\tDune\t5\t9780441013593\t0\t0\t1")
        store = _FakeStore()
        with mock.patch.object(series_audit.grimmory, "_db", db), \
             mock.patch.object(series_audit, "assert_preconditions"), \
             mock.patch.object(series_audit.audit, "_book_by_id", return_value={
                 "title": "Dune", "series": "Dune", "position": 5, "isbn": "9780441013593"}), \
             mock.patch.object(series_audit, "heal_refresh",
                               side_effect=series_audit.WrongWorkError("refresh returned 'Z'")) as refresh:
            first = series_audit.run(limit=5, apply=True, g=object(), store=store)
            second = series_audit.run(limit=5, apply=True, g=object(), store=store)
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual(first["healed"], 0)
        self.assertIn("refresh returned", first["categories"]["stale-refresh"][0]["apply_error"])
        self.assertEqual(second["cached"], 1)


class VerdictCacheDuplicates(unittest.TestCase):
    """A shared-hcid book is never cache-skipped: dup-overlap is cross-book."""

    def setUp(self):
        self._db, self._lookup = series_audit.grimmory._db, series_audit.audit._book_by_id
        self.lookups = []

        def fake_db(sql):
            if "series_name IS NULL OR" in sql:
                return ""
            return ("9\tDune 5\t100\tDune\t5\t9780441013593\t0\t0\n"
                    "10\tDune 5 dup\t100\tDune\t5\t9780441013593\t0\t0")  # same hcid 100

        def counting_lookup(hcid):
            self.lookups.append(hcid)
            return {"series": "Dune", "position": 5, "isbn": "9780441013593", "title": "Dune"}

        series_audit.grimmory._db = fake_db
        series_audit.audit._book_by_id = counting_lookup

    def tearDown(self):
        series_audit.grimmory._db, series_audit.audit._book_by_id = self._db, self._lookup

    def test_duplicate_hcid_is_dup_overlap_and_not_cached(self):
        store = _FakeStore()
        res = series_audit.run(store=store)
        self.assertEqual(len(res["categories"]["dup-overlap"]), 2)
        self.assertEqual(store.puts, [])          # dup-overlap is never cached
        self.assertEqual(self.lookups, [])        # dup is decided before any lookup


class MaintainSeriesPhase(unittest.TestCase):
    def setUp(self):
        self._bf, self._rs, self._dd, self._sa, self._up, self._stuck = (
            maintain.backfill.run, maintain.run_resolve, maintain.dedup.run,
            maintain.series_audit.run, maintain.upcoming.run, maintain._gather_stuck)
        maintain.backfill.run = lambda *a, **k: {"errors": 0, "aborted": False, "proposals": [], "healed": 0}
        maintain.run_resolve = lambda *a, **k: {"proposals": []}
        maintain.dedup.run = lambda *a, **k: {
            "total": 0, "groups": [], "file_groups": [], "deleted": [],
            "deleted_files": [], "protected": 0, "errors": [],
        }
        maintain.upcoming.run = lambda *a, **k: {
            "scanned": 0, "due": 0, "tracked": 0, "notified": [], "errors": [],
        }
        maintain._gather_stuck = lambda store: []

    def tearDown(self):
        (maintain.backfill.run, maintain.run_resolve, maintain.dedup.run,
         maintain.series_audit.run, maintain.upcoming.run, maintain._gather_stuck) = (
            self._bf, self._rs, self._dd, self._sa, self._up, self._stuck)

    def test_series_phase_runs(self):
        maintain.series_audit.run = lambda **k: {
            "total": 3, "healed": 1, "errors": 0, "run_id": None, "apply": False,
            "categories": {"series-name-missing": [
                {"applied": True, "book": {"book_id": 9, "title": "X"}, "reason": "ungrouped → series 'Y'"}]}}
        res = maintain.run_maintain(None, None, apply=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["series"]["healed"], 1)
        self.assertIn("Series (numbering + grouping)", maintain.render_summary(res))

    def test_force_reaches_the_series_audit(self):
        for force in (True, False):
            with mock.patch.object(maintain.series_audit, "run", return_value={"errors": 0}) as run:
                maintain.run_maintain(None, None, apply=False, force=force)
            self.assertEqual(run.call_args.kwargs.get("force"), force)

    def test_series_failure_isolated(self):
        def _boom(**k):
            raise RuntimeError("hardcover down")

        maintain.series_audit.run = _boom
        res = maintain.run_maintain(None, None, apply=False)
        self.assertFalse(res["ok"])
        self.assertTrue(any(e.startswith("series:") for e in res["errors"]))
        # The earlier phases still ran — one failure must not skip the rest.
        self.assertIsNotNone(res["backfill"])
        self.assertIsNotNone(res["resolve"])


class ManualRenderInstruction(unittest.TestCase):
    """A manual book renders as a 'rename FROM → TO' line."""

    def _res(self, manual):
        return {"ts": "now", "apply": True, "ok": True, "aborted": False, "errors": [],
                "backfill": None, "resolve": None, "series": None, "stuck": [], "manual": manual}

    def test_rename_instruction_is_explicit(self):
        out = maintain.render_summary(self._res([
            {"book_id": 605, "title": "Evil is a Matter of Perspective",
             "series_name": "Evil is a Matter of Perspective", "series_number": "1",
             "reason": "variant ...", "rename_to": "Tales of the Apt",
             "url": "https://books.example.com/book/605"}]))
        self.assertIn("book 605", out)
        # FROM and TO both present, connected by the arrow, on the rename line.
        self.assertRegex(out, r"rename:.*Evil is a Matter of Perspective.*→.*Tales of the Apt")
        self.assertIn("https://books.example.com/book/605", out)

    def test_falls_back_to_reason_without_a_target(self):
        out = maintain.render_summary(self._res([
            {"book_id": 9, "title": "T", "series_name": "X", "series_number": "",
             "reason": "no clean target available", "rename_to": None}]))
        self.assertIn("no clean target available", out)


if __name__ == "__main__":
    unittest.main()
