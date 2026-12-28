"""A server that is still on another refresh answers 409. Colophon waits and tries again.
Run: python -m unittest -v tests.test_busy_refresh"""
import os
import tempfile
import unittest
from unittest import mock

from colophon import grimmory, heal
from colophon.grimmory import BusyError, Grimmory, GrimmoryError
from colophon.store import Store

BUSY = (409, '{"message":"A task of type REFRESH_METADATA_MANUAL is already running."}')
ISBN = "9780000000000"


class Server(Grimmory):
    """Answers each refresh request with the next of `answers`."""

    def __init__(self, *answers):
        super().__init__()
        self.answers, self.starts = list(answers), 0

    def settings(self):
        return {}

    def put_identity(self, *args, **kw):
        pass

    def _call(self, method, path, body=None, _retried=False):
        self.starts += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class WaitsForTheRunningRefresh(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(grimmory.time, "sleep")
        self.sleep = patch.start()
        self.addCleanup(patch.stop)

    def test_starts_once_the_server_is_free(self):
        g = Server(BUSY, BUSY, (202, "started"))
        self.assertEqual(grimmory.when_free(lambda: g.refresh([5])), "started")
        self.assertEqual(g.starts, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_gives_up_on_a_server_that_stays_busy(self):
        g = Server(BUSY)
        with self.assertRaises(BusyError):
            grimmory.when_free(lambda: g.refresh([5]))
        self.assertEqual(g.starts, grimmory.BUSY_TRIES)

    def test_another_error_is_not_retried(self):
        g = Server((500, "boom"))
        with self.assertRaises(GrimmoryError) as caught:
            grimmory.when_free(lambda: g.refresh([5]))
        self.assertNotIsInstance(caught.exception, BusyError)
        self.assertEqual(g.starts, 1)

    def test_heal_waits_for_its_own_refresh(self):
        """The refresh that was running changes the same book. Its result must not be taken
        for the result of the refresh the heal starts afterwards."""
        old = {"title": "Old", "isbn_13": ISBN, "page_count": 1, "cover_updated_on": None}
        other = {**old, "title": "From the other refresh"}
        seen = []

        def wait(book_id, pending):
            seen.append(pending)
            return {**old, "title": "New", "page_count": 2}

        store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))
        g = Server(BUSY, (202, "started"))
        with mock.patch.object(heal, "snapshot", side_effect=[old, old, old, other]), \
             mock.patch.object(heal, "wait_for_change", side_effect=wait):
            res = heal.heal_book(g, store, "run-t", 5, ISBN, "1", "s", dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(seen, [grimmory.signature(other)])
        self.assertTrue(store.recent(1)[0]["ok"])
