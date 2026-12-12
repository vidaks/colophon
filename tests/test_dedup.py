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


if __name__ == "__main__":
    unittest.main()
