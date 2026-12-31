"""Duplicate detection and safe pruning tests (network-free)."""
import os
import tempfile
import unittest
from unittest import mock

from colophon import dedup, maintain
from colophon.grimmory import Grimmory, GrimmoryError
from colophon.store import Store


def _item(bid, title="Dune", authors="Frank Herbert", formats=("epub",), kb=500,
          hcid="100", series_name="Dune", series_number="1", has_progress=False,
          added="2026-01-01", **extra):
    return {
        "book_id": bid, "title": title, "authors": authors, "formats": list(formats),
        "kb": kb, "hcid": hcid, "series_name": series_name, "series_number": series_number,
        "has_progress": has_progress, "added": added, "isbn": "", "file_names": [],
        **extra,
    }


class FindDuplicates(unittest.TestCase):
    def test_keeps_active_reading_progress_over_epub(self):
        inv = [
            _item(894, title="Salvation's Child", authors="Adrian Tchaikovsky",
                  formats=("epub",), kb=250, has_progress=False, hcid=""),
            _item(896, title="Salvation's Child", authors="Adrian Tchaikovsky",
                  formats=("cbz",), kb=1200, has_progress=True, hcid="470676"),
        ]
        groups = dedup.find_duplicates(inv)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["keep"]["book_id"], 896)
        self.assertEqual([m["book_id"] for m in groups[0]["losers"]], [894])

    def test_prefers_epub_over_mobi_then_larger_kb(self):
        inv = [
            _item(832, title="The Silmarillion", authors="J.R.R. Tolkien", formats=("mobi",), kb=2000),
            _item(833, title="The Silmarillion", authors="J.R.R. Tolkien", formats=("epub",), kb=800),
        ]
        groups = dedup.find_duplicates(inv)
        self.assertEqual(groups[0]["keep"]["book_id"], 833)
        self.assertEqual([m["book_id"] for m in groups[0]["losers"]], [832])

        inv2 = [
            _item(792, title="The Rise of Endymion", authors="Dan Simmons", formats=("epub",), kb=900),
            _item(817, title="The Rise of Endymion", authors="Dan Simmons", formats=("epub",), kb=1500),
        ]
        groups2 = dedup.find_duplicates(inv2)
        self.assertEqual(groups2[0]["keep"]["book_id"], 817)
        self.assertEqual([m["book_id"] for m in groups2[0]["losers"]], [792])

    def test_never_groups_misseeded_shared_hcid_with_different_titles(self):
        inv = [
            _item(543, title="Shards of Earth", authors="Adrian Tchaikovsky", hcid="470676"),
            _item(896, title="Salvation's Child", authors="Adrian Tchaikovsky", hcid="470676"),
        ]
        self.assertEqual(dedup.find_duplicates(inv), [])

    def test_protects_both_copies_when_both_have_progress(self):
        inv = [
            _item(1, title="Dune", has_progress=True, kb=1000),
            _item(2, title="Dune", has_progress=True, kb=500),
        ]
        groups = dedup.find_duplicates(inv)
        self.assertEqual(groups[0]["keep"]["book_id"], 1)
        self.assertEqual(groups[0]["losers"], [])
        self.assertEqual([m["book_id"] for m in groups[0]["protected"]], [2])

    def test_strips_trailing_series_parenthetical_in_title(self):
        inv = [
            _item(897, title="Mr. Masters (Mr. Book 1)", authors="T.L. Swan", kb=400),
            _item(898, title="Mr. Masters", authors="T.L. Swan", kb=600),
        ]
        groups = dedup.find_duplicates(inv)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["keep"]["book_id"], 898)
        self.assertEqual([m["book_id"] for m in groups[0]["losers"]], [897])

    def test_matches_inverted_author_order_and_initials(self):
        inv = [
            _item(10, title="Mr. Masters", authors="Swan, T L", kb=400, hcid=""),
            _item(11, title="Mr. Masters", authors="T.L. Swan", kb=600, hcid=""),
            _item(20, title="The Hobbit", authors="Tolkien, J.R.R.", kb=300, hcid=""),
            _item(21, title="The Hobbit", authors="J.R.R. Tolkien", kb=500, hcid=""),
            _item(30, title="Dune", authors="Frank Herbert, Brian Herbert", kb=500, hcid=""),
            _item(31, title="Dune", authors="Herbert, Frank", kb=700, hcid=""),
        ]
        groups = dedup.find_duplicates(inv)
        by_keep = {g["keep"]["book_id"]: [m["book_id"] for m in g["losers"]] for g in groups}
        self.assertEqual(by_keep, {11: [10], 21: [20], 31: [30]})


class FindRedundantFiles(unittest.TestCase):
    def test_marks_lower_format_and_smaller_same_format_never_larger(self):
        rows = [
            {
                "book_id": 680,
                "title": "Abaddon's Gate",
                "authors": "James S. A. Corey",
                "files": [
                    {"file_id": 675, "file_name": "Abaddon's Gate.epub", "format": "epub", "kb": 2203},
                    {"file_id": 680, "file_name": "Abaddon's Gate - James S. A. Corey (2013).epub", "format": "epub", "kb": 1195},
                ],
            },
            {
                "book_id": 526,
                "title": "Heirs of the Blade",
                "files": [
                    {"file_id": 526, "file_name": "small.epub", "format": "epub", "kb": 1078},
                    {"file_id": 779, "file_name": "large.epub", "format": "epub", "kb": 1187},
                ],
            },
            {
                "book_id": 900,
                "title": "Dune",
                "files": [
                    {"file_id": 901, "file_name": "dune.epub", "format": "epub", "kb": 500},
                    {"file_id": 902, "file_name": "dune.mobi", "format": "mobi", "kb": 1800},
                ],
            },
        ]
        primary_map = {680: 675, 526: 526, 900: 901}
        groups = dedup.find_redundant_files(rows, primary_map.get)
        by_book = {g["book_id"]: [f["file_id"] for f in g["redundant_files"]] for g in groups}
        # 526 is kept: its second epub is larger than the primary. In 900 the lower format
        # rank makes the mobi redundant, whatever its size.
        self.assertEqual(by_book, {680: [680], 900: [902]})


class RunDedup(unittest.TestCase):
    def test_apply_requires_allow_delete_env(self):
        inv = [_item(1, kb=900), _item(2, kb=400)]
        with mock.patch.object(dedup.grimmory, "dedup_inventory", return_value=inv), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COLOPHON_ALLOW_DELETE", None)
            res = dedup.run(g=None, store=None, apply=True)
        self.assertIsNotNone(res["blocked_reason"])
        self.assertEqual(res["deleted"], [])

    def test_apply_deletes_losers_and_records_changelog(self):
        inv = [_item(1, kb=900), _item(2, kb=400)]
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        deleted_batches = []

        class FakeG:
            def preconditions(self):
                return True, {"moveFiles": False}

            def delete_books(self, ids):
                deleted_batches.append(list(ids))

        with mock.patch.object(dedup.grimmory, "dedup_inventory", return_value=inv), \
             mock.patch.object(dedup.grimmory, "snapshot", return_value={"title": "Dune", "isbn_13": "9780441013593"}):
            res = dedup.run(g=FakeG(), store=store, apply=True, allow_delete=True)
        self.assertEqual(deleted_batches, [[2]])
        self.assertEqual(len(res["deleted"]), 1)
        rows = store.recent(5)
        self.assertEqual(rows[0]["action"], "dedup-delete")
        self.assertEqual(rows[0]["book_id"], 2)

    def test_deleted_record_with_a_file_left_on_disk_is_logged_and_reported(self):
        inv = [_item(1, kb=900), _item(2, kb=400), _item(3, kb=300)]
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        g = Grimmory()
        g.preconditions = lambda: (True, {})
        for body, left in (('{"deleted":[2,3],"failedFileDeletions":[3,3]}', {3}), ("", {2, 3})):
            g._call = lambda *a, **kw: (207, body)
            with mock.patch.object(dedup.grimmory, "dedup_inventory", return_value=inv), \
                 mock.patch.object(dedup.grimmory, "multifile_books", return_value=[]), \
                 mock.patch.object(dedup.grimmory, "snapshot", return_value={"title": "Dune"}), \
                 mock.patch.dict(os.environ, {"COLOPHON_ALLOW_DELETE": "1"}):
                res = dedup.run(g=g, store=store, apply=True)
            self.assertEqual([d["book_id"] for d in res["deleted"]], [2, 3])
            self.assertEqual(len(res["errors"]), 1)
            self.assertIn(str(sorted(left)), res["errors"][0])
            rows = {r["book_id"]: r for r in store.recent(2)}
            self.assertTrue(all(r["ok"] for r in rows.values()))
            self.assertEqual({b for b, r in rows.items() if r["error"]}, left)

    def test_maintain_summary_names_the_error(self):
        out = maintain.render_summary({
            "ts": "t", "apply": True, "ok": False, "aborted": False, "backfill": None, "resolve": None,
            "dedup": {"total": 2, "groups": [], "deleted": [], "protected": 0, "errors": ["keep=1: boom"]}})
        self.assertIn("  ! keep=1: boom", out)

    def test_refused_delete_is_an_error(self):
        g = Grimmory()
        g._call = lambda *a, **kw: (500, "boom")
        with mock.patch.dict(os.environ, {"COLOPHON_ALLOW_DELETE": "1"}):
            with self.assertRaises(GrimmoryError):
                g.delete_books([2])

    def test_apply_deletes_redundant_secondary_file_and_logs(self):
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        deleted_files = []
        multifile = [{
            "book_id": 680,
            "title": "Abaddon's Gate",
                "authors": "James S. A. Corey",
            "files": [
                {"file_id": 675, "file_name": "Abaddon's Gate.epub", "format": "epub", "kb": 2203},
                {"file_id": 680, "file_name": "Abaddon's Gate - James S. A. Corey (2013).epub", "format": "epub", "kb": 1195},
            ],
        }]

        class FakeG:
            def preconditions(self):
                return True, {"moveFiles": False}

            def get_book(self, bid):
                return {"id": bid, "primaryFile": {"id": 675}}

            def delete_book_file(self, bid, fid):
                deleted_files.append((bid, fid))

        with mock.patch.object(dedup.grimmory, "dedup_inventory", return_value=[]), \
             mock.patch.object(dedup.grimmory, "multifile_books", return_value=multifile):
            res = dedup.run(g=FakeG(), store=store, apply=True, allow_delete=True)
        self.assertEqual(deleted_files, [(680, 680)])
        self.assertEqual(len(res["deleted_files"]), 1)
        rows = store.recent(5)
        self.assertEqual(rows[0]["action"], "dedup-delete-file")
        self.assertEqual(rows[0]["book_id"], 680)


class ConflictingCopies(unittest.TestCase):
    """Two records with one title are only duplicates when nothing says they differ."""

    def _groups(self, *items):
        return dedup.find_duplicates([_item(i, **{"hcid": "", "series_name": "", "series_number": "", **kw})
                                      for i, kw in enumerate(items, 1)])

    def test_volumes_in_brackets_are_different_books(self):
        for a, b in (("Saga (Volume 1)", "Saga (Volume 2)"), ("Saga (Part I)", "Saga (Part II)"),
                     ("Saga (Volume One)", "Saga (Volume Two)"), ("Saga (1)", "Saga (2)"),
                     ("Saga", "Saga (Volume 2)")):
            self.assertEqual(self._groups({"title": a}, {"title": b}), [], (a, b))

    def test_unexplained_bracket_text_is_a_different_book(self):
        self.assertEqual(self._groups({"title": "Saga"}, {"title": "Saga (Graphic Novel)"}), [])
        self.assertEqual(len(self._groups({"title": "Saga (Illustrated)"}, {"title": "Saga (Illustrated)"})), 1)

    def test_volume_in_subtitle_is_a_different_book(self):
        self.assertEqual(self._groups({"title": "Saga", "subtitle": "Volume 1"},
                                      {"title": "Saga", "subtitle": "Volume 2"}), [])

    def test_collection_is_not_a_copy_of_the_single_book(self):
        self.assertEqual(self._groups({"title": "Dune (Books 1-3)", "series_number": "1"},
                                      {"title": "Dune", "series_number": "1"}), [])

    def test_unnumbered_copy_does_not_bridge_two_volumes(self):
        saga = {"title": "Saga", "series_name": "Saga"}
        groups = self._groups({"title": "Saga"}, {**saga, "series_number": "1"},
                              {**saga, "series_number": "2"})
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["losers"], [])
        self.assertEqual(len(groups[0]["held"]), 2)
        self.assertIn("series number", groups[0]["reason"])

    def test_known_different_languages_are_never_grouped(self):
        for hcid in ("", "100"):
            self.assertEqual(self._groups({"hcid": hcid, "language": "en"},
                                          {"hcid": hcid, "language": "nb"}), [])

    def test_same_or_unknown_language_still_groups(self):
        for a, b in (("en", "en-US"), ("EN", "eng"), ("en", "")):
            groups = self._groups({"language": a, "kb": 900}, {"language": b, "kb": 100})
            self.assertEqual([m["book_id"] for m in groups[0]["losers"]], [2], (a, b))

    def test_shelved_copy_is_protected(self):
        groups = self._groups({"kb": 900}, {"kb": 100, "on_shelf": True})
        self.assertEqual(groups[0]["losers"], [])
        self.assertEqual([m["book_id"] for m in groups[0]["protected"]], [2])


class RedundantFileEvidence(unittest.TestCase):
    def _redundant(self, title, primary, other, **other_kw):
        def f(fid, name, kb):
            return {"file_id": fid, "file_name": name, "format": name.rsplit(".", 1)[1], "kb": kb}
        rows = [{"book_id": 1, "title": title, "authors": "Frank Herbert",
                 "files": [f(1, primary, 900), {**f(2, other, 800), **other_kw}]}]
        return bool(dedup.find_redundant_files(rows, {1: 1}.get))

    def test_parts_of_one_book_are_kept(self):
        self.assertFalse(self._redundant("It", "It - Part 1.epub", "It - Part 2.epub"))
        self.assertFalse(self._redundant("It", "It.epub", "It - Part 2.epub"))
        self.assertFalse(self._redundant("Saga", "Saga 001.cbz", "Saga 002.cbz"))

    def test_file_without_the_title_is_kept(self):
        self.assertFalse(self._redundant("Dune", "Dune.epub", "252a9f150a79f9ba.epub"))

    def test_file_that_names_another_book_is_kept(self):
        self.assertFalse(self._redundant("Dune", "Dune.epub", "Dune Messiah - Frank Herbert.mobi"))

    def test_truncated_series_bracket_is_ignored(self):
        self.assertTrue(self._redundant("The Tiger and the Wolf", "The Tiger and the Wolf (Echoes of the F - Frank Herbert.epub",
                                        "The Tiger and the Wolf_ Frank Herbert.epub"))

    def test_unranked_format_is_kept(self):
        self.assertFalse(self._redundant("Dune", "Dune.epub", "Dune.m4b"))

    def test_file_with_a_reading_position_is_kept(self):
        self.assertFalse(self._redundant("Dune", "Dune.epub", "Dune.mobi", has_progress=True))

    def test_same_book_in_a_lower_format_is_redundant(self):
        self.assertTrue(self._redundant("Dune", "Dune - Frank Herbert (1965).epub", "Dune.mobi"))


class InventoryQuery(unittest.TestCase):
    def test_row_carries_shelf_language_and_subtitle(self):
        row = "7\tDune\t\t100\tDune\t1\tFrank Herbert\t500\t2026-01-01\tDune.epub\t0\t1\ten\tA Novel"
        with mock.patch.object(dedup.grimmory, "_db", return_value=row) as db:
            book = dedup.grimmory.dedup_inventory()[0]
        self.assertEqual((book["has_progress"], book["on_shelf"], book["language"], book["subtitle"]),
                         (False, True, "en", "A Novel"))
        for table in ("user_book_progress", "user_book_file_progress", "reading_sessions", "annotations",
                      "pdf_annotations", "book_marks", "book_notes", "book_notes_v2", "book_shelf_mapping"):
            self.assertIn(f"FROM {table} ", db.call_args.args[0])


class MaintainOptIn(unittest.TestCase):
    def test_allow_delete_alone_does_not_let_maintain_prune(self):
        for env, want in (({"COLOPHON_ALLOW_DELETE": "1"}, False),
                          ({"COLOPHON_MAINTAIN_DEDUP": "1"}, False),
                          ({"COLOPHON_ALLOW_DELETE": "1", "COLOPHON_MAINTAIN_DEDUP": "1"}, True)):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(dedup.maintain_enabled(), want, env)


if __name__ == "__main__":
    unittest.main()
