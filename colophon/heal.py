"""Metadata writes: safety checks, changelog and rollback.

`heal_book` writes and locks a book's ISBN and provider IDs, then has the server refresh the
rest from that edition. `revert_run` puts the recorded state back.
"""
import re
import time
import urllib.error

from . import epub, matcher
from .grimmory import GrimmoryError, epub_path, snapshot, signature, wait_for_change, when_free
from .store import Store


class PreconditionError(Exception):
    pass


class ConvergenceError(GrimmoryError):
    """The write went through but the refresh never landed the target identity."""


class WrongWorkError(ConvergenceError):
    """The refresh landed on a different work than the one requested."""


_DETAILS = (
    ("subtitle", "subtitle"), ("description", "description"), ("pageCount", "page_count"),
    ("publisher", "publisher"), ("googleId", "google_id"),
)
# What the server also reads from an EPUB when it adds the book.
_FILE_DETAILS = (
    ("description", "description"), ("publisher", "publisher"), ("publishedDate", "published_date"),
    ("language", "language"), ("asin", "asin"), ("categories", "categories"),
)


def _digits(s):
    return re.sub(r"\D", "", s or "")


def assert_preconditions(g):
    """Raise PreconditionError unless the server settings keep it from changing book files."""
    ok, details = g.preconditions()
    if not ok:
        bad = ", ".join(f"{k}={v}" for k, v in details.items() if v is not False)
        raise PreconditionError(
            f"ABORT — book files could be modified; these must be off: {bad}")
    return details


def _start_refresh(g, book_id):
    """Start the server refresh for a book and return its snapshot from just before."""
    def start():
        # Taken again on each try, because the refresh that was running can change this book.
        current = snapshot(book_id)
        if (current or {}).get("isbn_13") or (current or {}).get("isbn_10"):
            g.refresh([book_id])
        else:
            # Other providers can only search by title, and their first hit is often another book.
            g.refresh([book_id], provider="Hardcover")
        return current
    return when_free(start)


def _put_back(g, book_id, before, refresh):
    """Restore a snapshot after a failed write and say how that went. Never raises, so the
    caller can report the failure that made it necessary."""
    try:
        _restore(g, book_id, before, refresh)
        return "previous metadata restored"
    except Exception as e:  # noqa: BLE001
        return f"restoring the previous metadata failed: {str(e)[:120]}"


def _keep_file_details(g, book_id, before, after):
    """Put back the details that a refresh emptied, if the book's EPUB has the same value, and
    return the new snapshot. Another old value can come from the book's previous, wrong entry."""
    lost = [(key, col) for key, col in _FILE_DETAILS if before.get(col) and not (after or {}).get(col)]
    in_file = epub.details(epub_path(book_id)) if lost else {}
    keep = {}
    for key, col in lost:
        old = before[col]
        if isinstance(old, list):
            keep[key] = [value for value in old if epub.plain(value) in in_file.get(col, ())]
        elif epub.plain(old) in in_file.get(col, ()):
            keep[key] = old
    keep = {key: value for key, value in keep.items() if value}
    if not keep:
        return after
    g.put_metadata(book_id, keep)
    return snapshot(book_id)


def _refresh(g, book_id, before, title=None, must_land=False):
    """Refresh a book and return its new snapshot.

    With `title`, the refreshed title must match it. With `must_land`, the refresh must
    also change something. If not, the metadata in `before` is put back and
    ConvergenceError is raised (WrongWorkError when the refresh landed on another work,
    so a retry would do the same)."""
    current = snapshot(book_id)
    # Space the server refresh past Colophon's preceding Hardcover call to avoid 429 collisions.
    time.sleep(1.2)
    started = _start_refresh(g, book_id)
    after = wait_for_change(book_id, signature(started))
    got = (after or {}).get("title")
    landed = signature(after) != signature(current) or any(
        (after or {}).get(col) != (current or {}).get(col) for _, col in _DETAILS)
    right_title = title is None or matcher._title_match_strict(got, title)
    if right_title and (landed or not must_land):
        return _keep_file_details(g, book_id, before, after)
    outcome = _put_back(g, book_id, before, refresh=landed)
    if landed:
        raise WrongWorkError(f"refresh returned {got!r}, not {title!r}; {outcome}")
    raise ConvergenceError(f"refresh did not land, title is still {got!r}; {outcome}")


def _stale_details(before, isbn, hcid):
    """The details to clear when a book gets another Hardcover ID, or loses its ISBN. The
    server keeps an old value when no provider has a new one, so another book's details
    would stay. Locked fields are kept."""
    if hcid is None:
        return []
    loses_isbn = isbn is None and (before.get("isbn_13") or before.get("isbn_10"))
    if str(before.get("hardcover_book_id") or "") == str(hcid) and not loses_isbn:
        return []
    return [key for key, col in _DETAILS
            if before.get(col) not in (None, "") and not _is_locked(before, col + "_locked")]


def heal_book(g, store, run_id, book_id, isbn, hcid=None, slug=None, dry_run=True, title=None):
    """Write and lock a book's identity, then refresh. `title` is the title the refresh
    must produce; leave it out to check only that the identity landed."""
    before = snapshot(book_id)
    target = {"isbn13": isbn, "hardcoverBookId": hcid, "hardcoverId": slug}
    if title is not None:
        target["title"] = title
    if before is None:
        store.record(run_id, book_id, "heal", dry_run, False, "book not found", None, None, target)
        return {"book_id": book_id, "ok": False, "error": "book not found"}
    if dry_run:
        store.record(run_id, book_id, "heal", True, True, None, before, None, target)
        return {"book_id": book_id, "ok": True, "dry_run": True, "before": before, "target": target}
    clear = _stale_details(before, isbn, hcid)
    try:
        g.put_identity(book_id, isbn, hcid, slug, clear=clear)
        # A work without an ISBN can have nothing on Hardcover but its title.
        after = _refresh(g, book_id, before, title, must_land=bool(clear) and isbn is not None)
        if isbn is not None:
            if not after or _digits(after.get("isbn_13")) != _digits(isbn):
                raise ConvergenceError(
                    f"identity did not land: isbn_13={(after or {}).get('isbn_13')!r} "
                    f"!= target {isbn!r}")
        elif hcid is not None:
            if not after or str(after.get("hardcover_book_id") or "") != str(hcid):
                raise ConvergenceError(
                    f"identity did not land: hardcover_book_id={(after or {}).get('hardcover_book_id')!r} "
                    f"!= target {hcid!r}")
        store.record(run_id, book_id, "heal", False, True, None, before, after, target)
        return {"book_id": book_id, "ok": True, "before": before, "after": after}
    except Exception as e:
        error = str(e)
        if clear and not isinstance(e, ConvergenceError):
            error += "; " + _put_back(g, book_id, before, refresh=False)
        store.record(run_id, book_id, "heal", False, False, error, before, snapshot(book_id), target)
        raise


def heal_refresh(g, store, run_id, book_id, title):
    """Re-fetch a book whose identity is already locked, expecting `title` back."""
    before = snapshot(book_id)
    target = {"title": title}
    if before is None:
        store.record(run_id, book_id, "heal-refresh", False, False, "book not found", None, None, target)
        return {"book_id": book_id, "ok": False, "error": "book not found"}
    try:
        after = _refresh(g, book_id, before, title)
        store.record(run_id, book_id, "heal-refresh", False, True, None, before, after, target)
        return {"book_id": book_id, "ok": True, "before": before, "after": after}
    except Exception as e:
        store.record(run_id, book_id, "heal-refresh", False, False, str(e), before, snapshot(book_id), target)
        raise


def refresh_missing(g, store, run_id, book_ids):
    """Have the server fill only the empty fields of these books. It does so after this
    returns, so the changelog rows have no after-state."""
    before = {}

    def start():
        # Taken again on each try, because the refresh that was running can change these books.
        if store:
            before.update((bid, snapshot(bid)) for bid in book_ids)
        g.refresh(book_ids, refresh_covers=False, replace_mode="REPLACE_MISSING")

    def record(error=None):
        for bid, snap in before.items():
            store.record(run_id, bid, "refresh-missing", False, error is None, error, snap, None,
                         {"replaceMode": "REPLACE_MISSING"})

    try:
        when_free(start)
    except (GrimmoryError, urllib.error.URLError):  # not started, so there is nothing to revert
        raise
    except Exception as e:
        record(str(e))
        raise
    record()


def heal_series(g, store, run_id, book_id, series_name=None, series_number=None, dry_run=True):
    """Update a book's series fields directly via REST PUT with changelog snapshot."""
    before = snapshot(book_id)
    target = {"seriesName": series_name, "seriesNumber": series_number}
    if before is None:
        store.record(run_id, book_id, "heal-series", dry_run, False, "book not found", None, None, target)
        return {"book_id": book_id, "ok": False, "error": "book not found"}
    if dry_run:
        store.record(run_id, book_id, "heal-series", True, True, None, before, None, target)
        return {"book_id": book_id, "ok": True, "dry_run": True, "before": before, "target": target}
    try:
        g.put_series(book_id, series_name=series_name, series_number=series_number)
        after = snapshot(book_id)
        store.record(run_id, book_id, "heal-series", False, True, None, before, after, target)
        return {"book_id": book_id, "ok": True, "before": before, "after": after}
    except Exception as e:
        store.record(run_id, book_id, "heal-series", False, False, str(e), before, snapshot(book_id), target)
        raise


_RESTORED_FIELDS = (
    ("title", "title"), ("language", "language"), *_DETAILS,
    ("isbn13", "isbn_13"), ("isbn10", "isbn_10"),
    ("hardcoverBookId", "hardcover_book_id"), ("hardcoverId", "hardcover_id"),
    ("seriesName", "series_name"), ("seriesNumber", "series_number"),
    ("seriesTotal", "series_total"), ("asin", "asin"),
    ("publishedDate", "published_date"), ("categories", "categories"),
)
_RESTORED_LOCKS = (
    ("isbn13Locked", "isbn_13_locked"), ("isbn10Locked", "isbn_10_locked"),
    ("hardcoverBookIdLocked", "hardcover_book_id_locked"),
    ("hardcoverIdLocked", "hardcover_id_locked"),
    ("seriesNameLocked", "series_name_locked"), ("seriesNumberLocked", "series_number_locked"),
)


def _is_locked(snap, col):
    return str(snap.get(col)) in ("1", "True", "true")


def _restore_body(before):
    """(metadata, clearFlags) for a PUT that puts a snapshot back. A column the snapshot
    does not carry is left alone; one it carries empty is cleared."""
    meta, clear = {}, {}
    for key, col in _RESTORED_FIELDS:
        if col not in before:
            continue
        if before[col] in (None, "", []):
            clear[key] = True
        else:
            meta[key] = before[col]
    for key, col in _RESTORED_LOCKS:
        if col in before:
            meta[key] = _is_locked(before, col)
    return meta, clear


def _restore(g, book_id, before, refresh):
    """Put a snapshot back. With `refresh`, the server first re-fetches the fields a
    snapshot does not hold (authors, cover) for the restored identity."""
    meta, clear = _restore_body(before)
    g.put_metadata(book_id, meta, clear_flags=clear)
    if refresh:
        started = _start_refresh(g, book_id)
        wait_for_change(book_id, signature(started))
        g.put_metadata(book_id, meta, clear_flags=clear)
    return snapshot(book_id)


_REVERTIBLE = ("heal", "heal-refresh", "heal-series", "refresh-missing")


def revert_run(g, store, run_id, dry_run=True):
    """Undo a run: restore each healed book's pre-heal metadata."""
    rows = [r for r in store.run_changes(run_id)
            if r["action"] in _REVERTIBLE and not r["dry_run"]]
    rev_run = Store.new_run_id() + "-revert"
    results = []
    for r in rows:
        before = Store.loads(r, "before_json")
        bid = r["book_id"]
        if not before:
            continue
        if dry_run:
            store.record(rev_run, bid, "revert", True, True, None, snapshot(bid), None, before)
            results.append({"book_id": bid, "ok": True, "dry_run": True})
            continue
        try:
            after = _restore(g, bid, before, refresh=(r["action"] == "heal"))
            store.record(rev_run, bid, "revert", False, True, None, None, after, before)
            results.append({"book_id": bid, "ok": True, "after": after})
        except Exception as e:
            store.record(rev_run, bid, "revert", False, False, str(e), None, snapshot(bid), before)
            results.append({"book_id": bid, "ok": False, "error": str(e)})
    return rev_run, results
