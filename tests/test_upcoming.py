"""Upcoming sequel tracking and release-day notification tests (network-free)."""
import datetime
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

from colophon import hardcover, upcoming
from colophon.store import Store


def _store():
    return Store(path=os.path.join(tempfile.mkdtemp(), "upcoming.db"))


class UpcomingSequels(unittest.TestCase):
    def test_tracks_future_sequel_and_notifies_once_on_release_day(self):
        store = _store()
        pushed = []

        def fake_notify(title, body):
            pushed.append((title, body))
            return True, "ok"

        sbooks = [{"book_id": 1, "title": "Book One", "hcid": "101", "series_name": "The Saga"}]
        all_books = [{"book_id": 1, "hcid": "101"}]
        hc_entries = (
            55,
            "The Saga",
            [
                {"series_id": 55, "hcid": "101", "series_name": "The Saga", "position": 1,
                 "title": "Book One", "author": "A. Writer", "release_date": "2020-01-01"},
                {"series_id": 55, "hcid": "102", "series_name": "The Saga", "position": 2,
                 "title": "Book Two", "author": "A. Writer", "release_date": "2026-06-15"},
                {"series_id": 55, "hcid": "103", "series_name": "The Saga", "position": 1.5,
                 "title": "Old Missing", "author": "A. Writer", "release_date": "2026-06-05"},
            ],
        )

        with mock.patch.object(upcoming.grimmory, "series_books", return_value=sbooks), \
             mock.patch.object(upcoming.grimmory, "all_books", return_value=all_books), \
             mock.patch.object(upcoming.hardcover, "series_upcoming_for_book", return_value=hc_entries):
            # Day 1 (2026-06-10): discovers future Book Two (2026-06-15) and back-catalog Old Missing (2026-06-05).
            # Neither should trigger an alert on Day 1.
            r1 = upcoming.run(
                store, apply=True, force=True, pace=0,
                today=datetime.date(2026, 6, 10), notify_fn=fake_notify,
            )
            self.assertEqual(r1["tracked"], 1)
            self.assertEqual(r1["notified"], [])
            self.assertEqual(pushed, [])

            # Day 2 (2026-06-15): Book Two reaches release day -> pushes once.
            r2 = upcoming.run(
                store, apply=True, force=True, pace=0,
                today=datetime.date(2026, 6, 15), notify_fn=fake_notify,
            )
            self.assertEqual(len(r2["notified"]), 1)
            self.assertEqual(r2["notified"][0]["hcid"], "102")
            self.assertEqual(len(pushed), 1)
            self.assertIn("Book Two", pushed[0][0])
            self.assertIn("The Saga #2", pushed[0][0])

            # Day 3 (2026-06-16): already notified -> silent.
            r3 = upcoming.run(
                store, apply=True, force=True, pace=0,
                today=datetime.date(2026, 6, 16), notify_fn=fake_notify,
            )
            self.assertEqual(r3["notified"], [])
            self.assertEqual(len(pushed), 1)

    def test_failed_notify_does_not_mark_notified(self):
        store = _store()
        sbooks = [{"book_id": 1, "title": "Book One", "hcid": "101", "series_name": "The Saga"}]
        all_books = [{"book_id": 1, "hcid": "101"}]
        hc_entries = (
            55,
            "The Saga",
            [
                {"series_id": 55, "hcid": "102", "series_name": "The Saga", "position": 2,
                 "title": "Book Two", "author": "A. Writer", "release_date": "2026-06-15"},
            ],
        )

        with mock.patch.object(upcoming.grimmory, "series_books", return_value=sbooks), \
             mock.patch.object(upcoming.grimmory, "all_books", return_value=all_books), \
             mock.patch.object(upcoming.hardcover, "series_upcoming_for_book", return_value=hc_entries):
            r1 = upcoming.run(
                store, apply=True, force=True, pace=0,
                today=datetime.date(2026, 6, 15), notify_fn=lambda t, b: (False, "timeout"),
            )
            self.assertEqual(r1["notified"], [])
            self.assertEqual(len(r1["errors"]), 1)
            self.assertEqual(len(store.upcoming_due_for_notify("2026-06-15")), 1)

    def test_respects_24h_ttl_and_skips_owned_hcid(self):
        store = _store()
        sbooks = [{"book_id": 1, "title": "Book One", "hcid": "101", "series_name": "The Saga"}]
        all_books = [{"book_id": 1, "hcid": "101"}, {"book_id": 2, "hcid": "102"}]
        hc_entries = (
            55,
            "The Saga",
            [
                {"series_id": 55, "hcid": "102", "series_name": "The Saga", "position": 2,
                 "title": "Book Two", "author": "A. Writer", "release_date": "2026-06-15"},
            ],
        )
        hc_mock = mock.Mock(return_value=hc_entries)
        with mock.patch.object(upcoming.grimmory, "series_books", return_value=sbooks), \
             mock.patch.object(upcoming.grimmory, "all_books", return_value=all_books), \
             mock.patch.object(upcoming.hardcover, "series_upcoming_for_book", hc_mock):
            r1 = upcoming.run(
                store, apply=True, force=False, pace=0,
                today=datetime.date(2026, 6, 15), notify_fn=lambda t, b: (True, "ok"),
            )
            self.assertEqual(r1["scanned"], 1)
            self.assertEqual(r1["notified"], [])
            # Immediate second run without --force skips the recently scanned series.
            r2 = upcoming.run(
                store, apply=True, force=False, pace=0,
                today=datetime.date(2026, 6, 15), notify_fn=lambda t, b: (True, "ok"),
            )
            self.assertEqual(r2["due"], 0)
            self.assertEqual(r2["scanned"], 0)
            self.assertEqual(hc_mock.call_count, 1)

    def test_stops_batch_immediately_on_429_rate_limit(self):
        store = _store()
        sbooks = [
            {"book_id": 1, "title": "A1", "hcid": "101", "series_name": "Alpha"},
            {"book_id": 2, "title": "B1", "hcid": "201", "series_name": "Beta"},
            {"book_id": 3, "title": "C1", "hcid": "301", "series_name": "Gamma"},
        ]
        all_books = [{"book_id": 1, "hcid": "101"}, {"book_id": 2, "hcid": "201"}, {"book_id": 3, "hcid": "301"}]
        hc_mock = mock.Mock(side_effect=hardcover.HardcoverError("Hardcover rate-limited (Retry-After=12000s)"))
        with mock.patch.object(upcoming.grimmory, "series_books", return_value=sbooks), \
             mock.patch.object(upcoming.grimmory, "all_books", return_value=all_books), \
             mock.patch.object(upcoming.hardcover, "series_upcoming_for_book", hc_mock):
            res = upcoming.run(
                store, apply=True, force=True, pace=0,
                today=datetime.date(2026, 6, 15), notify_fn=lambda t, b: (True, "ok"),
            )
        self.assertEqual(hc_mock.call_count, 1)
        self.assertEqual(len(res["errors"]), 1)

    def test_hardcover_429_huge_retry_after_raises_instead_of_sleeping(self):
        err = urllib.error.HTTPError(
            hardcover.HC_ENDPOINT, 429, "Too Many Requests",
            {"Retry-After": "12000"}, None,
        )
        sleep_mock = mock.Mock()
        with mock.patch.dict(os.environ, {"COLOPHON_HARDCOVER_KEY": "fake-token"}), \
             mock.patch.object(hardcover.urllib.request, "urlopen", side_effect=err), \
             mock.patch.object(hardcover.time, "sleep", sleep_mock):
            with self.assertRaises(hardcover.HardcoverError) as ctx:
                hardcover.query("query { me { id } }")
        self.assertIn("Retry-After=12000s", str(ctx.exception))
        sleep_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
