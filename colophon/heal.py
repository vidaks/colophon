"""Metadata update orchestration: safety checks, dry-run previews, changelog, and rollback.

`heal_book`: writes the canonical ISBN and provider IDs via the REST API, locks those
fields, and requests a metadata refresh. The server populates remaining details from
the locked edition. Every change is logged; `revert_run` restores the previous state.
"""
import re
import time

from .grimmory import GrimmoryError, snapshot, signature, wait_for_change
from .store import Store


class PreconditionError(Exception):
    pass


class ConvergenceError(GrimmoryError):
    """The write went through but the refresh never landed the target identity."""


def _digits(s):
    return re.sub(r"\D", "", s or "")


def assert_preconditions(g):
    """ABORT before any write unless grimmory can't touch book files."""
    ok, details = g.preconditions()
    if not ok:
        bad = ", ".join(f"{k}={v}" for k, v in details.items() if v is not False)
        raise PreconditionError(
            f"ABORT — book files could be modified; these must be off: {bad}")
    return details


def heal_book(g, store, run_id, book_id, isbn, hcid=None, slug=None, dry_run=True):
    before = snapshot(book_id)
    target = {"isbn13": isbn, "hardcoverBookId": hcid, "hardcoverId": slug}
    if before is None:
        store.record(run_id, book_id, "heal", dry_run, False, "book not found", None, None, target)
        return {"book_id": book_id, "ok": False, "error": "book not found"}
    if dry_run:
        store.record(run_id, book_id, "heal", True, True, None, before, None, target)
        return {"book_id": book_id, "ok": True, "dry_run": True, "before": before, "target": target}
    sig0 = signature(before)
    try:
        g.put_identity(book_id, isbn, hcid, slug)
        # Space the server refresh past Colophon's preceding Hardcover call to avoid 429 collisions.
        time.sleep(1.2)
        g.refresh([book_id])
        after = wait_for_change(book_id, sig0)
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
        store.record(run_id, book_id, "heal", False, False, str(e), before, snapshot(book_id), target)
        raise


def heal_series(g, store, run_id, book_id, series_name=None, series_number=None,
                clear_series=False, dry_run=True):
    """Update or clear a book's series fields directly via REST PUT with changelog snapshot."""
    before = snapshot(book_id)
    target = {"seriesName": series_name, "seriesNumber": series_number, "clearSeries": bool(clear_series)}
    if before is None:
        store.record(run_id, book_id, "heal-series", dry_run, False, "book not found", None, None, target)
        return {"book_id": book_id, "ok": False, "error": "book not found"}
    if dry_run:
        store.record(run_id, book_id, "heal-series", True, True, None, before, None, target)
        return {"book_id": book_id, "ok": True, "dry_run": True, "before": before, "target": target}
    try:
        g.put_series(book_id, series_name=series_name, series_number=series_number, clear_series=clear_series)
        after = snapshot(book_id)
        store.record(run_id, book_id, "heal-series", False, True, None, before, after, target)
        return {"book_id": book_id, "ok": True, "before": before, "after": after}
    except Exception as e:
        store.record(run_id, book_id, "heal-series", False, False, str(e), before, snapshot(book_id), target)
        raise


def _restore_meta(before):
    """A metadata PUT body that restores the pre-heal identity + series + lock states."""
    def lock(v):
        return str(v) in ("1", "True", "true")
    meta = {
        "isbn13": before.get("isbn_13") or None,
        "isbn10": before.get("isbn_10") or None,
        "hardcoverBookId": before.get("hardcover_book_id") or None,
        "hardcoverId": before.get("hardcover_id") or None,
        "isbn13Locked": lock(before.get("isbn_13_locked")),
        "hardcoverBookIdLocked": lock(before.get("hardcover_book_id_locked")),
        "hardcoverIdLocked": lock(before.get("hardcover_id_locked")),
    }
    if "series_name_locked" in before:
        meta["seriesNameLocked"] = lock(before.get("series_name_locked"))
    if "series_number_locked" in before:
        meta["seriesNumberLocked"] = lock(before.get("series_number_locked"))
    if before.get("series_name"):
        meta["seriesName"] = before.get("series_name")
    if before.get("series_number") is not None:
        meta["seriesNumber"] = before.get("series_number")
    return meta


def revert_run(g, store, run_id, dry_run=True):
    """Undo a run: restore each healed book's pre-heal metadata, then refresh."""
    rows = [r for r in store.run_changes(run_id)
            if r["action"] in ("heal", "heal-series") and not r["dry_run"]]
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
        sig0 = signature(snapshot(bid))
        try:
            clear_flags = {}
            if r["action"] == "heal-series":
                if not before.get("series_name"):
                    clear_flags.update(seriesName=True, seriesNumber=True, seriesTotal=True)
                elif before.get("series_number") is None:
                    clear_flags["seriesNumber"] = True
            else:
                for api_key, col in (("isbn13", "isbn_13"), ("isbn10", "isbn_10"),
                                     ("hardcoverBookId", "hardcover_book_id"),
                                     ("hardcoverId", "hardcover_id")):
                    if not before.get(col):
                        clear_flags[api_key] = True
            if clear_flags:
                g.put_metadata(bid, _restore_meta(before), clear_flags=clear_flags)
            else:
                g.put_metadata(bid, _restore_meta(before))
            if r["action"] == "heal":
                g.refresh([bid])
                after = wait_for_change(bid, sig0)
            else:
                after = snapshot(bid)
            store.record(rev_run, bid, "revert", False, True, None, None, after, before)
            results.append({"book_id": bid, "ok": True, "after": after})
        except Exception as e:
            store.record(rev_run, bid, "revert", False, False, str(e), None, snapshot(bid), before)
            results.append({"book_id": bid, "ok": False, "error": str(e)})
    return rev_run, results
