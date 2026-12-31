"""The heal command's arguments and the exit code of revert. No network, no writes."""
import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from colophon import cli, hardcover
from colophon.store import Store

BOOK = {"hcid": 2551790, "slug": "salvations-child", "title": "Salvation's Child", "isbn": None}


class HealArguments(unittest.TestCase):
    def setUp(self):
        self.store = Store(path=os.path.join(tempfile.mkdtemp(), "t.db"))

    def _heal(self, *argv, **lookup):
        self.out, self.err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Grimmory"), \
             mock.patch.object(cli, "Store", return_value=self.store), \
             mock.patch.object(cli, "assert_preconditions"), \
             mock.patch.object(cli, "heal_book", return_value={"ok": True}) as self.heal, \
             mock.patch.object(hardcover, "book_by_id", **(lookup or {"return_value": BOOK})) as self.lookup, \
             contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return cli.main(["heal", "896", *argv])

    def test_an_id_alone_takes_title_and_slug_from_hardcover(self):
        self.assertEqual(self._heal("--hcid", "2551790", "--apply"), 0)
        args, kw = self.heal.call_args
        self.assertEqual(args[3:], (896, None, "2551790", "salvations-child"))
        self.assertEqual(kw, {"dry_run": False, "title": "Salvation's Child"})
        self.assertIn("cleared and locked empty\n", self.out.getvalue())

    def test_an_isbn_hardcover_lists_is_shown(self):
        self._heal("--hcid", "2551790", return_value={**BOOK, "isbn": "9780000000000"})
        self.assertIsNone(self.heal.call_args[0][4])
        self.assertIn("Hardcover lists 9780000000000", self.out.getvalue())

    def test_a_given_slug_is_kept(self):
        self._heal("--hcid", "2551790", "--slug", "mine")
        self.assertEqual(self.heal.call_args[0][6], "mine")

    def test_an_id_with_an_isbn_takes_the_slug_from_hardcover(self):
        self.assertEqual(self._heal("--isbn", "9780385263481", "--hcid", "2551790", "--apply"), 0)
        args, kw = self.heal.call_args
        self.assertEqual(args[3:], (896, "9780385263481", "2551790", "salvations-child"))
        self.assertEqual(kw, {"dry_run": False, "title": None})  # an edition can have its own title

    def test_an_isbn_alone_needs_no_lookup(self):
        self.assertEqual(self._heal("--isbn", "9780385263481"), 0)
        self.lookup.assert_not_called()
        self.assertEqual(self.heal.call_args[0][3:], (896, "9780385263481", None, None))

    def test_an_isbn_with_a_slug_needs_no_lookup(self):
        self.assertEqual(self._heal("--isbn", "9780385263481", "--hcid", "427460", "--slug", "hyperion"), 0)
        self.lookup.assert_not_called()
        args, kw = self.heal.call_args
        self.assertEqual(args[3:], (896, "9780385263481", "427460", "hyperion"))
        self.assertEqual(kw, {"dry_run": True, "title": None})

    def test_neither_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as caught:
            self._heal("--apply")
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("give --isbn, --hcid or both", self.err.getvalue())
        self.heal.assert_not_called()

    def test_an_unknown_id_and_a_failed_lookup_write_nothing(self):
        for lookup, message in (({"return_value": None}, "no book with ID 1"),
                                ({"side_effect": hardcover.HardcoverError("rate-limited")}, "rate-limited")):
            self.assertEqual(self._heal("--hcid", "1", "--apply", **lookup), 1)
            self.assertIn(message, self.err.getvalue())
            self.heal.assert_not_called()


class RevertExitCode(unittest.TestCase):
    def test_a_book_that_was_not_restored_fails_the_command(self):
        for ok, code in ((True, 0), (False, 1)):
            results = [{"book_id": 1, "ok": True}, {"book_id": 2, "ok": ok, "error": "boom"}]
            with mock.patch.object(cli, "Grimmory"), mock.patch.object(cli, "Store"), \
                 mock.patch.object(cli, "assert_preconditions"), \
                 mock.patch.object(cli, "revert_run", return_value=("run-t-revert", results)), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["revert", "run-t", "--apply"]), code)


if __name__ == "__main__":
    unittest.main()
