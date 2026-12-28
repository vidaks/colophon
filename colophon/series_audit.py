"""Whole-library series numbering and grouping audit.

Compares each owned book's series name and volume number against Hardcover's
series and position data. An incorrect series number or missing name usually
reflects a mismatched edition or unlinked series membership. Colophon can update
these records by writing the canonical ISBN and provider IDs, locking the record,
and triggering a metadata refresh.

Runs as part of `maintain` or standalone via `series-audit` (read-only unless `--apply`).
With `--apply`, it corrects unambiguous number mismatches, missing numbers, and
unlinked series names.

Categories:
  number-mismatch     : series matches, local number differs from Hardcover position -> fix
  number-missing      : series matches, local number missing, Hardcover has position  -> fix
  series-name-missing : missing series name locally, Hardcover assigns a series       -> fix
  series-name-variant : series name differs slightly, but title matches               -> fix
  series-mismatch     : series name and title differ from provider                    -> resolver
  dup-overlap         : provider ID shared with another owned book                    -> duplicate
  no-position         : provider record specifies no position                         -> leave
  no-series           : standalone title not in any series                            -> leave
  no-hcid             : in a series locally but lacks provider ID                     -> leave
  series-unconfirmed  : in a series locally, Hardcover links the book to none         -> leave
  stale-refresh       : locked identity and series agree, title does not              -> refresh
  number-ok           : local series number matches provider position

The `series-name-missing` path (Symptom 1 — owned books that fall out of their
series because grimmory never derived a `series_name`) heals two ways. When the
book sits on a *non-canonical* 13-char edition (current ISBN != Hardcover's
canonical), the ISBN-swap heal runs: set the canonical ISBN + hcid, lock, refresh,
and grimmory repopulates BOTH series_name and series_number. When there is no
canonical ISBN to swap to, or the book is already on it, a plain `REPLACE_MISSING`
refresh of the existing identity runs instead — grimmory re-derives the series
from the edition it already has (verified: a book whose ISBN matches a Hardcover
record with a `featured_book_series` re-derives the name on refresh), with no
ISBN swap and no field clobbering (REPLACE_MISSING fills only empty fields).
Standalones (no Hardcover series) fall into `no-series` and are never refreshed.
Broken-ISBN books are left to the backfill phase. A *disagreeing* name
(series-mismatch) is still deferred to the resolver: the disagreement is itself
evidence the hcid may be wrong, so it needs adjudication before a lock.
"""
import os
import random
import re
import time
from collections import defaultdict

from . import audit, grimmory, hardcover, matcher
from .heal import WrongWorkError, assert_preconditions, heal_book, heal_refresh, heal_series

ABORT_ERRORS = 3
# Per-run cap on the ungrouped (null series_name) survey. Sized to cover the whole
# personal-scale library each run (the actual lookup cost scales with the real
# ungrouped count, not the cap); RAND() below still rotates coverage if a library
# ever grows past it. A verdict cache for known-standalone books would avoid the
# nightly re-lookup of the genuine-standalone tail — deferred until it matters.
UNGROUPED_LIMIT = 250
# Fix markers for non-ISBN-swap repairs.
REFRESH_MISSING = "refresh-missing"
REFRESH_ALL = "refresh-all"
DIRECT_SERIES = "direct-series"

# Verdict cache: settled (non-actionable) verdicts are cached so the sweep stops
# re-querying Hardcover for unchanged books — which is what lets the schedule run
# far more often than nightly. The TTL is jittered per entry (expiry in [TTL/2, TTL])
# so a bulk-populated cache expires as a trickle, never all on one run. Only verdicts
# with no cross-book dependency are cached (dup-overlap is excluded — it is decided
# from the shared-hcid count, which a different book can change).
SERIES_VERDICT_TTL_DAYS = float(os.environ.get("COLOPHON_SERIES_VERDICT_TTL_DAYS", "14"))
_CACHEABLE = {"number-ok", "no-series", "no-position", "no-hcid", "alt-series", "series-unconfirmed"}

def _as_float(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _isbn_digits(s):
    return re.sub(r"\D", "", s or "")


def _fingerprint(b):
    """The book identity a cached verdict depends on. A change to any part (a heal,
    a regroup, a manual edit) no longer matches the cached entry, re-opening the book.
    The cacheable verdicts (number-ok / no-series / no-position / no-hcid) turn only on
    these fields — none reads the title — so this is a complete invalidation key."""
    return "|".join((
        (b["hcid"] or ""), _isbn_digits(b["isbn"]),
        (b["series_name"] or "").strip().lower(), str(b["series_number"] or "").strip()))


def _verdict_expiry():
    """A jittered epoch in [TTL/2, TTL] — TTL is the strict max age, the jitter only
    pulls expiries earlier so a bulk-cached set never all expires on one run."""
    base = SERIES_VERDICT_TTL_DAYS * 86400.0
    return time.time() + base - random.uniform(0.0, base / 2.0)


def _resolve_membership(cand):
    """The (series, position) the audit compares against. grimmory derives a book's
    series from its FEATURED Hardcover membership, so the audit must compare grimmory's
    number against the FEATURED position — not the lowest-position membership that
    book_by_id returns by default. A book in several series has a different position in
    each (an Expanse novella: featured "The Expanse" #2.7 vs "The Expanse (Chronological)"
    #0.1), so comparing against the wrong one is a false mismatch that re-heals forever
    without converging. Using the featured series also keeps a genuine mis-seed/variant
    (grimmory's name disagrees with the featured series) on the name path, not reclassified
    into a number-mismatch. Falls back to the default when Hardcover exposes no featured."""
    feat = cand.get("featured")
    if feat and feat.get("series"):
        return feat.get("series"), feat.get("position")
    return cand.get("series"), cand.get("position")


def _matching_membership(cand, series_name):
    """The Hardcover membership whose series name normalizes to grimmory's series_name,
    or None. Lets the audit accept a valid ALTERNATE grouping — the user keeping a
    Human Division episode under "Old Man's War" rather than the featured sub-series —
    instead of treating that disagreement as a variant to move or a mis-seed to flag."""
    want = matcher._norm(series_name)
    if not want:
        return None
    for m in (cand.get("memberships") or []):
        if matcher._norm(m.get("series")) == want:
            return m
    return None


def _series_agrees(b, cand):
    """True when grimmory's series and number are one of the book's Hardcover memberships."""
    number = _as_float(b["series_number"])
    if number is None or not matcher._norm(b["series_name"]):
        return False
    series, position = _resolve_membership(cand)
    memberships = [{"series": series, "position": position}] + (cand.get("memberships") or [])
    return any(matcher._norm(m.get("series")) == matcher._norm(b["series_name"])
               and _as_float(m.get("position")) == number for m in memberships)


def _rename_target(b):
    """The exact series name a surfaced (manual) book should be renamed TO, so the digest
    can give a verbatim 'rename FROM → TO' instruction instead of prose. Mirrors audit_one's
    two manual branches: a name that only NORMALIZES to a real membership renames to that
    membership's canonical spelling (the corrupt-form case); an unhealable variant renames
    to the FEATURED series. Reuses the in-process Hardcover cache (audit._book_by_id), so it
    adds no query. None if it can't be determined — the caller falls back to the reason."""
    if not b["hcid"]:
        return None
    cand = audit._book_by_id(b["hcid"])
    if not cand or isinstance(cand, tuple):
        return None
    member = _matching_membership(cand, b["series_name"])
    if member:
        return (member.get("series") or "").strip() or None
    hc_series, _ = _resolve_membership(cand)
    return (hc_series or "").strip() or None


def audit_one(b, hcid_counts, hcid_titles=None):
    """Return (category, reason, fix|None). fix = (isbn, hcid) or tagged tuple."""
    hcid = b["hcid"]
    if not hcid:
        return "no-hcid", "in a series but no Hardcover id", None
    if hcid_counts.get(hcid, 0) > 1:
        peers = (hcid_titles or {}).get(hcid) or []
        if not peers or all(matcher._title_match(b["title"], t) for t in peers):
            return "dup-overlap", f"hcid {hcid} shared with another owned book (duplicate)", None
    cand = audit._book_by_id(hcid)
    if isinstance(cand, tuple):
        return "error", f"hardcover lookup failed: {cand[1][:50]}", None
    if not cand:
        return "series-mismatch", f"hcid {hcid} not found in Hardcover", None
    if hcid_counts.get(hcid, 0) > 1:
        if cand.get("title") and not matcher._title_match(b["title"], cand["title"]):
            return ("series-mismatch",
                    f"shared hcid {hcid} ({cand['title']!r}) disagrees with title {b['title']!r} (resolver)",
                    None)
        return "dup-overlap", f"hcid {hcid} shared with another owned book (duplicate)", None
    if b.get("isbn_locked") and cand.get("title") and not matcher._title_match(b["title"], cand["title"]):
        if not _series_agrees(b, cand):
            return ("series-mismatch",
                    f"locked hcid {hcid} is {cand['title']!r}, not {b['title']!r}, and the series "
                    f"does not corroborate it (manual)", None)
        return ("stale-refresh",
                f"locked identity {hcid} title {b['title']!r} != {cand['title']!r} — refresh",
                (REFRESH_ALL, cand["title"]))
    hc_series, hc_pos = _resolve_membership(cand)
    hc_isbn = cand.get("isbn")
    if not b["series_name"]:
        if not hc_series:
            return "no-series", "standalone — no series in grimmory or Hardcover", None
        if b.get("name_locked"):
            return "series-name-missing", f"ungrouped from {hc_series!r} (series_name LOCKED — manual)", None
        if not (cand.get("title") and matcher._title_match_strict(b["title"], cand["title"])):
            return ("series-mismatch",
                    f"ungrouped, but title {b['title']!r} does not corroborate hcid "
                    f"{cand.get('title')!r} — identity suspect (resolver)", None)
        if not hc_isbn:
            return ("series-name-missing",
                    f"ungrouped from {hc_series!r} — no canonical ISBN; refresh to re-derive",
                    (REFRESH_MISSING, hcid))
        if _isbn_digits(b["isbn"]) == _isbn_digits(hc_isbn):
            return ("series-name-missing",
                    f"ungrouped from {hc_series!r}; already on canonical ISBN — refresh to re-derive",
                    (REFRESH_MISSING, hcid))
        pos = "" if hc_pos is None else f" #{float(hc_pos):g}"
        return "series-name-missing", f"ungrouped → series {hc_series!r}{pos}", (hc_isbn, hcid)
    if not hc_series:
        if not (cand.get("title") and matcher._title_match_strict(b["title"], cand["title"])):
            return ("series-mismatch",
                    f"grimmory series {b['series_name']!r}, Hardcover standalone {cand.get('title')!r} "
                    f"does not corroborate title (resolver)",
                    None)
        if b.get("name_locked"):
            return "alt-series", f"locked manual series {b['series_name']!r} (standalone in Hardcover)", None
        # Hardcover's series links are crowdsourced, so a missing one does not show that
        # the book is a standalone.
        return ("series-unconfirmed",
                f"Hardcover links no series; keeping {b['series_name']!r}", None)
    clean_hc = hc_series.strip()
    if b["series_name"].strip() != clean_hc:
        member = _matching_membership(cand, b["series_name"])
        if b.get("name_locked"):
            if member and b["series_name"].strip() == (member.get("series") or "").strip():
                return "alt-series", f"locked alternate series {b['series_name'].strip()!r} (featured is {clean_hc!r}) — accepted", None
            return "series-name-variant", f"variant name {b['series_name']!r} → {clean_hc!r} (series_name LOCKED — manual)", None
        if member and cand.get("title") and matcher._title_match(b["title"], cand["title"]):
            target_pos = hc_pos if not b.get("num_locked") else None
            return ("series-name-variant",
                    f"converge unlocked series {b['series_name']!r} → featured {clean_hc!r}",
                    (DIRECT_SERIES, clean_hc, target_pos))
        if not (cand.get("title") and matcher._title_match_strict(b["title"], cand["title"])):
            return ("series-mismatch",
                    f"grimmory series {b['series_name']!r} != hcid series {clean_hc!r} "
                    f"and title does not corroborate the hcid → mis-seed (resolver)",
                    None)
        if hc_isbn and _isbn_digits(b["isbn"]) != _isbn_digits(hc_isbn) and not b.get("isbn_locked"):
            return ("series-name-variant",
                    f"grimmory series {b['series_name']!r} → {clean_hc!r} (title matches hcid)",
                    (hc_isbn, hcid))
        target_pos = hc_pos if not b.get("num_locked") else None
        return ("series-name-variant",
                f"grimmory series {b['series_name']!r} → {clean_hc!r} (direct metadata update)",
                (DIRECT_SERIES, clean_hc, target_pos))
    if hc_pos is None:
        return "no-position", "Hardcover has no series position for this id", None
    gn = _as_float(b["series_number"])
    hp = float(hc_pos)
    if gn is None:
        cat = "number-missing"
        reason = f"grimmory number missing; Hardcover position {hp:g}"
    elif gn != hp:
        cat = "number-mismatch"
        reason = f"grimmory {gn:g} != Hardcover position {hp:g}"
    else:
        return "number-ok", f"position {hp:g}", None
    if b["num_locked"]:
        return cat, reason + " (series_number LOCKED — heal won't override; manual)", None
    if not (cand.get("title") and matcher._title_match_strict(b["title"], cand["title"])):
        return cat, reason + f" (title does not corroborate hcid {cand.get('title')!r} — not auto-healed)", None
    if hc_isbn and _isbn_digits(b["isbn"]) != _isbn_digits(hc_isbn) and not b.get("isbn_locked"):
        return cat, reason, (hc_isbn, hcid)
    return cat, reason + " (direct metadata update)", (DIRECT_SERIES, clean_hc, hp)


def run(limit=None, apply=False, g=None, store=None, ungrouped_limit=None, force=False):
    books = grimmory.series_books()
    if limit:
        books = books[:limit]
    # Default cap walks the ungrouped set nightly; a targeted --limit mirrors it.
    ug_cap = ungrouped_limit if ungrouped_limit is not None else (limit or UNGROUPED_LIMIT)
    books += grimmory.ungrouped_candidates(ug_cap)
    hcid_counts = defaultdict(int)
    hcid_titles = defaultdict(list)
    for b in books:
        if b["hcid"]:
            hcid_counts[b["hcid"]] += 1
            hcid_titles[b["hcid"]].append(b["title"])
    if apply:
        assert_preconditions(g)
    run_id = (store.new_run_id() + "-seriesnum") if (apply and store) else None
    # Skip the Hardcover lookup for books whose settled verdict is cached, still fresh,
    # and identity-unchanged (--force bypasses). A currently shared-hcid book is never
    # cache-skipped: dup-overlap is cross-book and must be re-decided each run.
    verdict_cache = {} if (force or store is None) else store.series_verdict_map()
    now = time.time()
    cats = defaultdict(list)
    healed, regrouped, errors, cached_hits = 0, 0, 0, 0
    regroup = []       # (rec, book_id) — REPLACE_MISSING batch
    for b in sorted(books, key=lambda x: (x["series_name"], _as_float(x["series_number"]) or 0)):
        fp = _fingerprint(b)
        hit = verdict_cache.get(b["book_id"])
        # A book that shares its hcid with another (dup-overlap) is cross-book and must
        # be re-decided every run; no-hcid books aren't counted, so they stay cacheable.
        unique_hcid = not b["hcid"] or hcid_counts.get(b["hcid"], 0) <= 1
        if hit and hit[0] == fp and hit[2] > now and unique_hcid:
            cats[hit[1]].append({"book": b, "reason": "cached — settled, not re-queried",
                                 "fix": None, "applied": False, "cached": True})
            cached_hits += 1
            continue
        cat, reason, fix = audit_one(b, hcid_counts, hcid_titles)
        rec = {"book": b, "reason": reason, "fix": fix, "applied": False}
        settled = fix is None and cat in _CACHEABLE
        if apply and fix and fix[0] == REFRESH_MISSING:
            regroup.append((rec, b["book_id"]))
        elif apply and fix and fix[0] in (DIRECT_SERIES, REFRESH_ALL):
            try:
                if fix[0] == REFRESH_ALL:
                    heal_refresh(g, store, run_id, b["book_id"], title=fix[1])
                else:
                    heal_series(g, store, run_id, b["book_id"], series_name=fix[1],
                                series_number=fix[2], dry_run=False)
                rec["applied"] = True
                healed += 1
            except WrongWorkError as e:  # another refresh returns the same title
                rec["apply_error"] = str(e)[:200]
                settled = True
            except Exception as e:  # noqa: BLE001 — log + circuit-break
                rec["apply_error"] = str(e)[:100]
                errors += 1
                if errors >= ABORT_ERRORS:
                    rec["aborted"] = True
                    cats[cat].append(rec)
                    break
        elif apply and fix and cat in ("number-mismatch", "number-missing",
                                       "series-name-missing", "series-name-variant"):
            try:
                heal_book(g, store, run_id, b["book_id"], fix[0], fix[1], None, dry_run=False)
                rec["applied"] = True
                healed += 1
            except Exception as e:  # noqa: BLE001 — log + circuit-break
                rec["apply_error"] = str(e)[:100]
                errors += 1
                if errors >= ABORT_ERRORS:
                    rec["aborted"] = True
                    cats[cat].append(rec)
                    break
        # Cache a settled, non-actionable verdict; drop any stale entry otherwise.
        if store:
            if settled:
                store.series_verdict_put(b["book_id"], fp, cat, _verdict_expiry())
            elif hit:
                store.series_verdict_delete(b["book_id"])
        cats[cat].append(rec)
    if apply and regroup:
        try:
            grimmory.when_free(lambda: g.refresh([bid for _, bid in regroup], refresh_covers=False,
                                                 replace_mode="REPLACE_MISSING"))
            for rec, _ in regroup:
                rec["applied"] = True
            regrouped = len(regroup)
        except Exception as e:  # noqa: BLE001 — log; the heal work already happened
            for rec, _ in regroup:
                rec["apply_error"] = str(e)[:100]
            errors += 1
    if store:
        store.series_verdict_prune()  # drop expired rows (incl. orphans of deleted books)
    # The identified books the audit can't fix — a corrupt series name or an unhealable
    # variant (delete / re-download candidates). On a full apply run, track them so each
    # is surfaced only once (until its metadata changes); a dry run just lists them.
    manual_recs = list(cats.get("manual", []))
    manual_recs += [r for r in cats.get("series-name-variant", []) if r["fix"] is None]
    manual = [{"book_id": r["book"]["book_id"], "title": r["book"]["title"],
               "series_name": r["book"]["series_name"], "series_number": r["book"]["series_number"],
               "reason": r["reason"], "rename_to": _rename_target(r["book"])} for r in manual_recs]
    if apply and store is not None and not limit:
        unreported = set(store.series_manual_observe(
            [(r["book"]["book_id"], _fingerprint(r["book"])) for r in manual_recs]))
        manual = [m for m in manual if m["book_id"] in unreported]
    return {"total": len(books), "categories": cats, "run_id": run_id,
            "healed": healed, "regrouped": regrouped, "errors": errors,
            "cached": cached_hits, "manual": manual, "apply": apply}


_ORDER = ["manual", "stale-refresh", "number-mismatch", "number-missing",
          "series-name-missing", "series-name-variant",
          "series-mismatch", "series-unconfirmed", "dup-overlap", "no-position", "no-series", "no-hcid", "alt-series",
          "error", "number-ok"]
_LABEL = {"manual": "Unfixable — needs a manual fix / re-download",
          "stale-refresh": "Stale locked title (refreshable)",
          "series-unconfirmed": "Series not linked on Hardcover (leave)",
          "number-mismatch": "Wrong number (heal-fixable)",
          "number-missing": "Missing number (heal-fixable)",
          "series-name-missing": "Ungrouped — missing series name (heal-fixable)",
          "series-name-variant": "Variant series name (heal-fixable)",
          "series-mismatch": "Series mismatch → mis-seed (resolver)",
          "dup-overlap": "Duplicate provider ID (duplicate)",
          "no-position": "Hardcover has no position (leave)",
          "no-series": "Standalone — not in any series (leave)",
          "no-hcid": "Unidentified in a series (leave)",
          "alt-series": "Valid alternate series (accepted)",
          "error": "Provider lookup error", "number-ok": "Correct"}


def render(res):
    cats = res["categories"]
    cached = res.get("cached", 0)
    cached_note = f" ({cached} from cache, not re-queried)" if cached else ""
    L = [f"# Colophon series-numbering audit — {time.strftime('%Y-%m-%d %H:%M')}",
         f"\n**{res['total']}** books in a series scanned{cached_note}. "
         + (f"**{res['healed']}** healed, **{res.get('regrouped', 0)}** regrouped, **{res['errors']}** errors."
            if res["apply"] else "Read-only — nothing changed.") + "\n",
         "## Summary\n"]
    for k in _ORDER:
        if cats.get(k):
            L.append(f"- **{len(cats[k])}** {_LABEL[k]}")
    for k in _ORDER:
        if k in ("number-ok", "no-series", "alt-series") or not cats.get(k):
            continue
        L.append(f"\n## {_LABEL[k]} ({len(cats[k])})\n")
        for rec in sorted(cats[k], key=lambda r: (r["book"]["series_name"], r["book"]["book_id"])):
            b = rec["book"]
            tag = ""
            if rec.get("applied"):
                tag = "  [✓ REGROUPED]" if (rec["fix"] and rec["fix"][0] == REFRESH_MISSING) else "  [✓ HEALED]"
            elif rec.get("apply_error"):
                tag = f"  [apply-FAILED: {rec['apply_error']}]"
            L.append(f"- `{b['book_id']}` {b['series_name']}#{b['series_number'] or '—'} "
                     f"{b['title']!r} — {rec['reason']}{tag}")
    return "\n".join(L) + "\n"
