"""SQLite storage for the changelog that `revert` reads, and for what later runs need to know."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager

def _checkout_root():
    """The repo root when running from a checkout, else None. Only a checkout has
    pyproject.toml next to the package."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
    return root if os.path.exists(os.path.join(root, "pyproject.toml")) else None


def state_dir():
    """Default place for local state: the checkout root, or XDG state (~/.local/state/colophon)
    for an installed package.

    An install that already has a colophon.db next to the package keeps using it: the changelog
    is the only way to revert, and an upgrade must not orphan it."""
    root = _checkout_root()
    if root:
        return root
    legacy = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
    if os.path.exists(os.path.join(legacy, "colophon.db")):
        return legacy
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "colophon")


DB_PATH = os.environ.get("COLOPHON_DB") or os.path.join(state_dir(), "colophon.db")


class Store:
    def __init__(self, path=DB_PATH):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with self._conn() as c:
            c.execute(
                """CREATE TABLE IF NOT EXISTS changes(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    book_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    ok INTEGER NOT NULL,
                    error TEXT,
                    before_json TEXT,
                    after_json TEXT,
                    target_json TEXT
                )"""
            )
            # Books the resolver could not place. `fingerprint` is the normalized title and
            # author; when it changes, the book is looked up again.
            c.execute(
                """CREATE TABLE IF NOT EXISTS resolve_skip(
                    book_id INTEGER PRIMARY KEY,
                    title TEXT,
                    fingerprint TEXT NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT,
                    conf REAL,
                    chosen_id TEXT,
                    chosen_title TEXT,
                    isbn TEXT,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1
                )"""
            )
            # One row per question to the stronger model (identify.py). The rows count toward
            # the daily limit, and a `settled` one stops the next run asking about the same
            # book again.
            c.execute(
                """CREATE TABLE IF NOT EXISTS escalations(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    book_id INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    model TEXT NOT NULL,
                    chosen_id TEXT,
                    settled INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL
                )"""
            )
            # Books without a Hardcover ID that `enrich` cannot get linked. `fail_count` counts
            # the sweeps, a `stuck` book is left out of them, and `reported` keeps it to one
            # summary.
            c.execute(
                """CREATE TABLE IF NOT EXISTS enrich_state(
                    book_id INTEGER PRIMARY KEY,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    stuck INTEGER NOT NULL DEFAULT 0,
                    stuck_since TEXT,
                    reported INTEGER NOT NULL DEFAULT 0
                )"""
            )
            # Settled series-audit verdicts, so an unchanged book is not looked up every run.
            c.execute(
                """CREATE TABLE IF NOT EXISTS series_verdict(
                    book_id INTEGER PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    cached_at TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )"""
            )
            # Library-audit verdicts that need no action, so an unchanged book is not
            # looked up on Hardcover every run.
            c.execute(
                """CREATE TABLE IF NOT EXISTS audit_verdict(
                    book_id INTEGER PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    category TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )"""
            )
            # Books the series audit cannot fix. `reported` keeps each to one summary until its
            # fingerprint changes.
            c.execute(
                """CREATE TABLE IF NOT EXISTS series_manual(
                    book_id INTEGER PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    reported INTEGER NOT NULL DEFAULT 0
                )"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS series_upcoming(
                    series_id INTEGER NOT NULL,
                    hcid TEXT NOT NULL,
                    series_name TEXT NOT NULL,
                    position REAL,
                    title TEXT NOT NULL,
                    author TEXT,
                    release_date TEXT NOT NULL,
                    first_seen_date TEXT NOT NULL,
                    last_checked TEXT NOT NULL,
                    notified_at TEXT,
                    PRIMARY KEY(series_id, hcid)
                )"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS series_upcoming_scan(
                    series_name TEXT PRIMARY KEY,
                    scanned_at REAL NOT NULL
                )"""
            )

    @contextmanager
    def _conn(self):
        """A connection that commits on success and always closes, which sqlite3's own context
        manager does not do. Scheduled runs can overlap on this file, hence WAL and the
        long timeout."""
        c = sqlite3.connect(self.path, timeout=30.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    @staticmethod
    def new_run_id():
        return time.strftime("run-%Y%m%dT%H%M%S")

    def record(self, run_id, book_id, action, dry_run, ok, error=None,
               before=None, after=None, target=None):
        with self._conn() as c:
            c.execute(
                "INSERT INTO changes(run_id,ts,book_id,action,dry_run,ok,error,"
                "before_json,after_json,target_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (run_id, time.strftime("%Y-%m-%dT%H:%M:%S"), int(book_id), action,
                 int(bool(dry_run)), int(bool(ok)), error,
                 json.dumps(before), json.dumps(after), json.dumps(target)),
            )

    def run_changes(self, run_id):
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM changes WHERE run_id=? ORDER BY id", (run_id,))]

    def recent(self, n=20):
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM changes ORDER BY id DESC LIMIT ?", (int(n),))]

    # --- resolve skip-list (don't re-query the unresolvable) ---

    def skip_map(self):
        """All skip entries as {book_id: row-dict}."""
        with self._conn() as c:
            return {r["book_id"]: dict(r) for r in c.execute("SELECT * FROM resolve_skip")}

    def skip_put(self, book_id, title, fingerprint, action, reason=None, conf=None,
                 chosen_id=None, chosen_title=None, isbn=None):
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._conn() as c:
            c.execute(
                "INSERT INTO resolve_skip(book_id,title,fingerprint,action,reason,conf,"
                "chosen_id,chosen_title,isbn,first_seen,last_seen,attempts) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,1) "
                "ON CONFLICT(book_id) DO UPDATE SET title=excluded.title, "
                "fingerprint=excluded.fingerprint, action=excluded.action, "
                "reason=excluded.reason, conf=excluded.conf, chosen_id=excluded.chosen_id, "
                "chosen_title=excluded.chosen_title, isbn=excluded.isbn, "
                "last_seen=excluded.last_seen, attempts=resolve_skip.attempts+1",
                (int(book_id), title, fingerprint, action, reason, conf, chosen_id,
                 chosen_title, isbn, now, now),
            )

    def skip_clear(self, book_id=None):
        """Drop one skip entry (book_id given) or all of them. Returns rows removed."""
        with self._conn() as c:
            if book_id is None:
                return c.execute("DELETE FROM resolve_skip").rowcount
            return c.execute("DELETE FROM resolve_skip WHERE book_id=?", (int(book_id),)).rowcount

    # --- questions to the stronger model (daily limit, ask once) ---

    def escalation_put(self, book_id, fingerprint, model, chosen_id, settled, usage):
        with self._conn() as c:
            c.execute(
                "INSERT INTO escalations(ts,book_id,fingerprint,model,chosen_id,settled,"
                "input_tokens,output_tokens) VALUES(?,?,?,?,?,?,?,?)",
                (time.strftime("%Y-%m-%dT%H:%M:%S"), int(book_id), fingerprint, model, chosen_id,
                 int(bool(settled)), usage.get("input_tokens", 0), usage.get("output_tokens", 0)),
            )

    def escalations_today(self):
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM escalations WHERE ts>=?",
                             (time.strftime("%Y-%m-%d"),)).fetchone()[0]

    def escalated(self):
        """{(book_id, fingerprint)} of the books the stronger model has given its verdict on."""
        with self._conn() as c:
            return {(r["book_id"], r["fingerprint"]) for r in c.execute(
                "SELECT DISTINCT book_id, fingerprint FROM escalations WHERE settled=1")}

    # --- enrich memory (stop retrying what never matches, report it once) ---

    def enrich_observe(self, unseeded_ids, stuck_after):
        """Record one sweep. `unseeded_ids` must be every book that still lacks a Hardcover ID:
        a tracked book that is not in it is dropped. A book is stuck from its
        `stuck_after`-th sweep. Returns the stuck book_ids."""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        ids = {int(b) for b in unseeded_ids}
        with self._conn() as c:
            tracked = {r["book_id"] for r in c.execute("SELECT book_id FROM enrich_state")}
            gone = tracked - ids
            if gone:
                c.executemany("DELETE FROM enrich_state WHERE book_id=?", [(b,) for b in gone])
            for b in ids:
                c.execute(
                    "INSERT INTO enrich_state(book_id,fail_count,first_seen,last_seen) "
                    "VALUES(?,1,?,?) ON CONFLICT(book_id) DO UPDATE SET "
                    "fail_count=fail_count+1, last_seen=excluded.last_seen",
                    (b, now, now),
                )
            c.execute("UPDATE enrich_state SET stuck=1, stuck_since=? "
                      "WHERE stuck=0 AND fail_count>=?", (now, int(stuck_after)))
            return [r["book_id"] for r in
                    c.execute("SELECT book_id FROM enrich_state WHERE stuck=1")]

    def enrich_stuck_ids(self):
        """All currently-stuck book_ids (excluded from the sweep)."""
        with self._conn() as c:
            return [r["book_id"] for r in
                    c.execute("SELECT book_id FROM enrich_state WHERE stuck=1")]

    def enrich_stuck_unreported(self):
        """Stuck books that no summary has listed yet."""
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM enrich_state WHERE stuck=1 AND reported=0 ORDER BY book_id")]

    def enrich_mark_reported(self, book_ids):
        """Keep stuck books out of later summaries. Returns rows touched."""
        with self._conn() as c:
            return c.executemany(
                "UPDATE enrich_state SET reported=1 WHERE book_id=?",
                [(int(b),) for b in book_ids]).rowcount

    # --- series-audit verdict cache (don't re-query settled, unchanged books) ---

    def series_verdict_map(self):
        """All cached verdicts as {book_id: (fingerprint, verdict, expires_at)}."""
        with self._conn() as c:
            return {r["book_id"]: (r["fingerprint"], r["verdict"], r["expires_at"])
                    for r in c.execute(
                        "SELECT book_id, fingerprint, verdict, expires_at FROM series_verdict")}

    def series_verdict_put(self, book_id, fingerprint, verdict, expires_at):
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._conn() as c:
            c.execute(
                "INSERT INTO series_verdict(book_id,fingerprint,verdict,cached_at,expires_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(book_id) DO UPDATE SET "
                "fingerprint=excluded.fingerprint, verdict=excluded.verdict, "
                "cached_at=excluded.cached_at, expires_at=excluded.expires_at",
                (int(book_id), fingerprint, verdict, now, float(expires_at)),
            )

    def series_verdict_delete(self, book_id):
        """Drop one cached verdict (a book that is no longer settled). Returns rows removed."""
        with self._conn() as c:
            return c.execute("DELETE FROM series_verdict WHERE book_id=?", (int(book_id),)).rowcount

    def series_verdict_prune(self, before=None):
        """Drop entries that expired before `before` (default: now), which also removes the
        rows of deleted books."""
        cutoff = time.time() if before is None else float(before)
        with self._conn() as c:
            return c.execute("DELETE FROM series_verdict WHERE expires_at < ?", (cutoff,)).rowcount

    # --- library-audit verdict cache ---

    def audit_verdict_map(self):
        """All cached verdicts as {book_id: (fingerprint, category, expires_at)}."""
        with self._conn() as c:
            return {r["book_id"]: (r["fingerprint"], r["category"], r["expires_at"])
                    for r in c.execute("SELECT * FROM audit_verdict")}

    def audit_verdict_save(self, rows):
        """Store (book_id, fingerprint, category, expires_at) rows and drop expired ones."""
        with self._conn() as c:
            c.executemany("INSERT OR REPLACE INTO audit_verdict VALUES(?,?,?,?)", rows)
            c.execute("DELETE FROM audit_verdict WHERE expires_at < ?", (time.time(),))

    # --- series manual-review list (identified books the audit can't fix) ---

    def series_manual_observe(self, items):
        """Record the full set of [(book_id, fingerprint)] the audit cannot fix, and drop books
        that are no longer in it. A changed fingerprint makes a book unreported again.
        Returns the unreported book_ids."""
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        cur = {int(b): fp for b, fp in items}
        with self._conn() as c:
            tracked = {r["book_id"]: r["fingerprint"]
                       for r in c.execute("SELECT book_id, fingerprint FROM series_manual")}
            gone = set(tracked) - set(cur)
            if gone:
                c.executemany("DELETE FROM series_manual WHERE book_id=?", [(b,) for b in gone])
            for b, fp in cur.items():
                if tracked.get(b) == fp:
                    continue  # unchanged — keep its reported flag
                c.execute(
                    "INSERT INTO series_manual(book_id,fingerprint,first_seen,last_seen,reported) "
                    "VALUES(?,?,?,?,0) ON CONFLICT(book_id) DO UPDATE SET "
                    "fingerprint=excluded.fingerprint, last_seen=excluded.last_seen, reported=0",
                    (b, fp, now, now))
            return [r["book_id"] for r in
                    c.execute("SELECT book_id FROM series_manual WHERE reported=0")]

    def series_manual_mark_reported(self, book_ids):
        """Keep books out of later summaries until their fingerprint changes. Returns rows
        touched."""
        with self._conn() as c:
            return c.executemany("UPDATE series_manual SET reported=1 WHERE book_id=?",
                                 [(int(b),) for b in book_ids]).rowcount

    # --- upcoming sequel tracking and release-day alerts ---

    def upcoming_scan_map(self):
        with self._conn() as c:
            return {
                r["series_name"]: float(r["scanned_at"])
                for r in c.execute("SELECT series_name, scanned_at FROM series_upcoming_scan")
            }

    def upcoming_scan_mark(self, series_name, scanned_at=None):
        ts = time.time() if scanned_at is None else float(scanned_at)
        with self._conn() as c:
            c.execute(
                "INSERT INTO series_upcoming_scan(series_name, scanned_at) VALUES(?,?) "
                "ON CONFLICT(series_name) DO UPDATE SET scanned_at=excluded.scanned_at",
                (series_name, ts),
            )

    def upcoming_upsert(self, entry, today_iso):
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        pos = entry.get("position")
        pos_val = float(pos) if pos is not None else None
        with self._conn() as c:
            c.execute(
                "INSERT INTO series_upcoming("
                "series_id, hcid, series_name, position, title, author, release_date, "
                "first_seen_date, last_checked, notified_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,NULL) "
                "ON CONFLICT(series_id, hcid) DO UPDATE SET "
                "series_name=excluded.series_name, position=excluded.position, "
                "title=excluded.title, author=excluded.author, "
                "release_date=excluded.release_date, last_checked=excluded.last_checked",
                (
                    int(entry["series_id"]),
                    str(entry["hcid"]),
                    entry["series_name"],
                    pos_val,
                    entry["title"],
                    entry.get("author") or "",
                    entry["release_date"],
                    today_iso,
                    now,
                ),
            )

    def upcoming_due_for_notify(self, today_iso):
        with self._conn() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM series_upcoming "
                    "WHERE notified_at IS NULL AND release_date <= ? "
                    "ORDER BY release_date, series_name, position",
                    (today_iso,),
                )
            ]

    def upcoming_mark_notified(self, series_id, hcid, notified_at=None):
        ts = notified_at or time.strftime("%Y-%m-%dT%H:%M:%S")
        with self._conn() as c:
            return c.execute(
                "UPDATE series_upcoming SET notified_at=? WHERE series_id=? AND hcid=?",
                (ts, int(series_id), str(hcid)),
            ).rowcount

    def upcoming_all(self):
        with self._conn() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM series_upcoming ORDER BY release_date, series_name, position"
                )
            ]

    def upcoming_prune_stale(self, cutoff_iso):
        with self._conn() as c:
            return c.execute(
                "DELETE FROM series_upcoming WHERE release_date < ?",
                (cutoff_iso,),
            ).rowcount

    @staticmethod
    def loads(row, field):
        v = row.get(field)
        return json.loads(v) if v else None
