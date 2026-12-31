"""maintain CLI email paths: a crash before the summary exists must still send a mail.
No network, no SMTP, no writes.
"""
import argparse
import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from colophon import cli, maintain, oversight


def _args(**kw):
    d = {"limit": 20, "min_conf": 0.9, "apply": False, "force": False,
         "email": True, "notify": False}
    d.update(kw)
    return argparse.Namespace(**d)


def _boom(*a, **k):
    raise RuntimeError("grimmory unreachable")


class CrashStillEmails(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self._send, self._run = oversight.send_email, maintain.run_maintain
        oversight.send_email = lambda subject, body: (self.sent.append((subject, body)), (True, "stub"))[1]

    def tearDown(self):
        oversight.send_email, maintain.run_maintain = self._send, self._run

    def test_crash_before_summary_still_emails(self):
        # The finally in cmd_maintain sends a [CRASH] notice, then the error is raised again.
        maintain.run_maintain = _boom
        with self.assertRaises(RuntimeError):
            cli.cmd_maintain(_args(email=True), None, None)
        self.assertEqual(len(self.sent), 1)
        subject, body = self.sent[0]
        self.assertIn("[CRASH]", subject)
        self.assertIn("journalctl", body)

    def test_crash_without_email_flag_sends_nothing(self):
        maintain.run_maintain = _boom
        with self.assertRaises(RuntimeError):
            cli.cmd_maintain(_args(email=False), None, None)
        self.assertEqual(self.sent, [])


class IsNoteworthy(unittest.TestCase):
    """Only a run that failed or has a book for manual review pushes. Routine heals stay
    silent."""

    def _res(self, **kw):
        d = {"ok": True, "backfill": {"healed": 0}, "resolve": {"proposals": []},
             "series": {"healed": 0, "regrouped": 0}, "stuck": [], "manual": []}
        d.update(kw)
        return d

    def test_clean_noop_is_silent(self):
        self.assertFalse(maintain.is_noteworthy(self._res()))

    def test_crash_and_phase_failure_surface(self):
        self.assertTrue(maintain.is_noteworthy(None))
        self.assertTrue(maintain.is_noteworthy(self._res(ok=False)))

    def test_routine_changes_stay_silent(self):
        # Heals/regroups are trusted — no push (you notice a wrong change yourself).
        self.assertFalse(maintain.is_noteworthy(self._res(series={"healed": 5, "regrouped": 3})))
        self.assertFalse(maintain.is_noteworthy(self._res(backfill={"healed": 2})))

    def test_unfixable_or_stuck_surfaces(self):
        self.assertTrue(maintain.is_noteworthy(self._res(manual=[{"book_id": 1}])))
        self.assertTrue(maintain.is_noteworthy(self._res(stuck=[{"book_id": 1}])))


class EmailAndNotify(unittest.TestCase):
    """--email mails every run, whether --notify also pushes it or not."""

    def _run(self, pushed=True, mailed=True, **res):
        res = {"ok": True, "stuck": [], "manual": [], **res}
        store = mock.Mock()
        with mock.patch.object(maintain, "run_maintain", return_value=res), \
             mock.patch.object(maintain, "render_summary", return_value="summary"), \
             mock.patch.object(maintain, "subject", return_value="subject"), \
             mock.patch.object(maintain, "push", return_value=(pushed, "stub")) as push, \
             mock.patch.object(oversight, "send_email", return_value=(mailed, "stub")) as mail, \
             mock.patch.dict(os.environ, {"COLOPHON_REPORTS": tempfile.mkdtemp()}), \
             contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_maintain(_args(apply=True, email=True, notify=True), None, store)
        return push.call_count, mail.call_count, store.enrich_mark_reported.call_count

    def test_noteworthy_run_is_pushed_and_mailed(self):
        self.assertEqual(self._run(ok=False)[:2], (1, 1))

    def test_routine_run_is_only_mailed(self):
        self.assertEqual(self._run()[:2], (0, 1))

    def test_stuck_books_are_marked_once_either_message_arrives(self):
        stuck = [{"book_id": 1}]
        self.assertEqual(self._run(stuck=stuck, pushed=False), (1, 1, 1))
        self.assertEqual(self._run(stuck=stuck, mailed=False), (1, 1, 1))
        self.assertEqual(self._run(stuck=stuck, pushed=False, mailed=False), (1, 1, 0))


class ConditionalNotify(unittest.TestCase):
    """--notify routes through push() and only fires on a noteworthy run."""

    def setUp(self):
        self.pushed = []
        self._push, self._run = maintain.push, maintain.run_maintain
        maintain.push = lambda subject, body: (self.pushed.append((subject, body)), (True, "stub"))[1]

    def tearDown(self):
        maintain.push, maintain.run_maintain = self._push, self._run

    def test_notify_pushes_on_a_crash(self):
        # A crash is noteworthy; --notify must push (and not silently swallow it).
        maintain.run_maintain = _boom
        with self.assertRaises(RuntimeError):
            cli.cmd_maintain(_args(notify=True, email=False), None, None)
        self.assertEqual(len(self.pushed), 1)
        self.assertIn("[CRASH]", self.pushed[0][0])

    def test_no_flags_pushes_nothing(self):
        maintain.run_maintain = _boom
        with self.assertRaises(RuntimeError):
            cli.cmd_maintain(_args(notify=False, email=False), None, None)
        self.assertEqual(self.pushed, [])


if __name__ == "__main__":
    unittest.main()
