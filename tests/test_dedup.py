"""Duplicate detection and safe pruning tests (network-free)."""
import os
import tempfile
import unittest
from unittest import mock

from colophon import dedup
from colophon.store import Store


def _item(bid, title="Dune", authors="Frank Herbert", formats=("epub",), kb=500,
          hcid="100", series_name="Dune", series_number="1", has_progress=False,
          added="2026-01-01"):
    return {
        "book_id": bid, "title": title, "authors": authors, "formats": list(formats),
        "kb": kb, "hcid": hcid, "series_name": series_name, "series_number": series_number,
        "has_progress": has_progress, "added": added, "isbn": "", "file_names": [],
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
                "files": [
                    {"file_id": 675, "file_name": "a.epub", "format": "epub", "kb": 2203},
                    {"file_id": 680, "file_name": "b.epub", "format": "epub", "kb": 1195},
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
        # 680: non-primary epub is smaller than primary (1195 <= 2203) -> redundant
        # 526: non-primary epub is LARGER than primary (1187 > 1078) -> kept!
        # 900: non-primary mobi has lower format rank than primary epub -> redundant even if larger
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

    def test_apply_deletes_redundant_secondary_file_and_logs(self):
        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        deleted_files = []
        multifile = [{
            "book_id": 680,
            "title": "Abaddon's Gate",
            "files": [
                {"file_id": 675, "file_name": "a.epub", "format": "epub", "kb": 2203},
                {"file_id": 680, "file_name": "b.epub", "format": "epub", "kb": 1195},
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


if __name__ == "__main__":
    unittest.main()
