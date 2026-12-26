"""Resolve misidentified books using Hardcover search and language model adjudication.

For books where local metadata disagrees with the current provider match:
searches Hardcover by title and author, supplies candidates to the language model
along with popularity and page counts, and determines the matching work.
The selected ID is strictly validated against the candidate set to prevent
hallucinations.

With COLOPHON_ESCALATION_MODEL set, `run_resolve` asks that stronger model about the
books the first model could not place (see identify.py). `resolve` itself never does,
because `verify` calls it and the acquisition gate deletes what `verify` rejects.
"""
import json
import os
import re
import time

from . import anthropic, audit, epub, grimmory, hardcover, identify, matcher
from .heal import WrongWorkError, assert_preconditions, heal_book

_NOISE_BRACKETS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")


def _clean_search_title(title):
    cleaned = _NOISE_BRACKETS.sub("", title or "").strip()
    if " - " in cleaned:
        tail = cleaned.split(" - ", 1)[1].strip()
        if len(tail) >= 4:
            return tail
    return cleaned


def _search_candidates(title, authors):
    queries = [f"{title} {authors}".strip()]
    cleaned = _clean_search_title(title)
    if cleaned and cleaned.lower() != (title or "").strip().lower():
        queries.append(f"{cleaned} {authors}".strip())
        queries.append(cleaned)
    merged = {}
    for idx, q in enumerate(queries):
        if not q:
            continue
        if idx > 0 and merged and any(matcher._title_match(cleaned or title, c.get("title") or "") for c in merged.values()):
            break
        for c in hardcover.search(q, per_page=8):
            hcid = str(c.get("hcid") or "")
            if hcid and hcid not in merged:
                merged[hcid] = c
    # For "Series: Title" the search returns the series' best-known books.
    tail = (cleaned or title or "").partition(": ")[2].strip()
    if len(tail) >= 4 and not any(matcher._title_match_strict(tail, c.get("title")) for c in merged.values()):
        for c in hardcover.search(f"{tail} {authors}".strip(), per_page=8):
            merged.setdefault(str(c.get("hcid") or ""), c)
        merged.pop("", None)
    return list(merged.values())

AUTO_CONF = 0.9          # auto-apply re-seeds at or above this confidence
ABORT_ERRORS = 3         # circuit-breaker
# Days after which a cached-unresolvable book is re-queried anyway. 0 = never
# (the default): once placed on the skip-list a book is only re-tried when its
# title/author changes (fingerprint miss) or on an explicit `resolve --force`.
RETRY_DAYS = int(os.environ.get("COLOPHON_RESOLVE_RETRY_DAYS", "0") or "0")
ESCALATION_MODEL = os.environ.get("COLOPHON_ESCALATION_MODEL") or None
ESCALATION_APPLY = os.environ.get("COLOPHON_ESCALATION_APPLY") == "1"
ESCALATION_DAILY = int(os.environ.get("COLOPHON_ESCALATION_DAILY") or "10")


def _fingerprint(book):
    """The normalized title+author the resolve query is built from. Stable across
    processes (plain text, not the per-process-salted builtin hash())."""
    return matcher._norm(book.get("title", "")) + " :: " + matcher._norm(book.get("authors", ""))


def _expired(last_seen, days=RETRY_DAYS):
    if days <= 0:
        return False
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - days * 86400))
    return (last_seen or "") < cutoff


def _cached_skip(book, skips, days=RETRY_DAYS):
    """Return the live skip row for this book, or None if it should be re-queried
    (no entry / title-or-author changed / entry expired)."""
    row = skips.get(book["book_id"])
    if row and row["fingerprint"] == _fingerprint(book) and not _expired(row["last_seen"], days):
        return row
    return None


def _record_skip(store, book, p):
    """After an apply-mode resolve, keep the skip-list current for this book."""
    if p.get("applied"):
        store.skip_clear(book["book_id"])          # resolved — no longer unresolvable
        return
    if (p["action"] == "error" or p.get("escalation_error")
            or (p.get("apply_error") and not p.get("wrong_work"))):
        return                                      # transient failure — retry next run
    fp = _fingerprint(book)
    if p["action"] == "none":
        store.skip_put(book["book_id"], book.get("title"), fp, "none",
                       reason=p.get("reason"), conf=p.get("confidence"))
    elif p["action"] == "propose":                  # below the auto-apply gate, or refused by the title check
        store.skip_put(book["book_id"], book.get("title"), fp,
                       "refused" if p.get("wrong_work") else "propose-below",
                       reason=p.get("apply_error") or p.get("reason"), conf=p.get("confidence"),
                       chosen_id=p.get("chosen_id"), chosen_title=p.get("chosen_title"),
                       isbn=p.get("isbn"))

SYSTEM = (
    "You identify the correct Hardcover book for a library entry whose current "
    "match is wrong. You are given the book's title + author and candidate Hardcover "
    "books (title, subtitle, authors, users_count=popularity, pages, release_year, "
    "compilation flag, series). Choose the candidate `id` that is the SAME WORK as "
    "the book, preferring the canonical / most-tracked edition (high users_count). "
    "Rules: a candidate with compilation=true is an omnibus/collection — pick it "
    "ONLY if the book itself is that collection, never for a single title; the "
    "author must match; if no candidate is clearly the same work, return NONE. "
    "The book's own colophon / copyright page may be included — use its printed ISBN, "
    "publisher and edition as strong evidence, but chosen_id must still be a candidate id. "
    "Never invent an id — chosen_id must be one of the given ids or \"NONE\". Be "
    "conservative: NONE is better than a wrong fix."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "chosen_id": {"type": "string", "description": "a candidate id, or NONE"},
        "is_set": {"type": "boolean", "description": "is the chosen candidate an omnibus/collection"},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["chosen_id", "confidence", "reason"],
}


def _resolve_by_isbn(bid, title, authors, isbns, file_title, origin="OPF", source="epub-opf",
                     same_title=matcher._title_fits):
    """Deterministic: a file ISBN that resolves to a Hardcover book with the same author
    and the file's title needs no LLM. Heals to the exact edition (the ISBN-13 from the
    file) when valid, else the book's canonical ISBN. Returns a propose dict or None."""
    for isbn in isbns:
        try:
            cand = hardcover.book_by_isbn(isbn)
        except Exception:
            continue
        if not cand:
            continue
        if authors and not matcher._title_match(authors, ", ".join(cand.get("authors") or [])):
            continue
        if not same_title(cand.get("title"), file_title):
            continue
        isbn13 = isbn if (len(isbn) == 13 and isbn.isdigit()) else cand.get("isbn")
        if not isbn13:
            continue
        return {"book_id": bid, "title": title, "action": "propose", "source": source,
                "chosen_id": str(cand["hcid"]), "chosen_title": cand.get("title"),
                "authors": cand.get("authors"),
                "isbn": isbn13, "slug": cand.get("slug"), "confidence": 0.97,
                "is_set": None, "reason": f"{origin} ISBN {isbn} → {cand.get('title')!r}"}
    return None


def _epub_signals(book_id):
    """Read-only: the book's local EPUB → epub.inspect() dict, or None. Never raises;
    None when there is no books root or no readable EPUB."""
    try:
        path = grimmory.epub_path(book_id)
        if not path or not os.path.exists(path):
            return None
        return epub.inspect(path)
    except Exception:
        return None


def resolve(book, file_signals=None):
    """book: {book_id, title, authors, hcid, ...}. Returns a proposal dict.

    With file_signals (from epub.inspect): a real OPF ISBN that resolves to a Hardcover
    book with the same author and the file's title short-circuits the LLM
    (source=epub-opf). An ISBN printed on the colophon page does the same only when its
    book has exactly the file's own OPF title; otherwise the colophon text is folded into
    the adjudication prompt as extra evidence."""
    bid, title, authors = book["book_id"], book["title"], book.get("authors", "")
    if file_signals:
        opf_title = file_signals.get("opf_title")
        # A collection can carry the ISBN of its first book. The server can have taken the
        # library title from that ISBN, so the file's own title goes first.
        sc = _resolve_by_isbn(bid, title, authors, file_signals.get("opf_isbns") or [],
                              opf_title or title)
        # Back matter that lists the author's other books prints their ISBNs, so a
        # colophon ISBN alone does not say which book this file is.
        if not sc and opf_title:
            sc = _resolve_by_isbn(bid, title, authors, file_signals.get("colophon_isbns") or [], opf_title,
                                  origin="colophon", source="epub-colophon-isbn",
                                  same_title=matcher._title_match_strict)
        if sc:
            return sc
    cands = _search_candidates(title, authors)
    catalog = hardcover.catalog(cands)
    if not catalog:
        return {"book_id": bid, "title": title, "action": "none", "reason": "no search candidates"}
    valid_ids = {c["id"] for c in catalog}
    colophon = (file_signals or {}).get("colophon_text") or ""
    user = ("BOOK TO IDENTIFY:\n" + json.dumps({"title": title, "authors": authors}) +
            ("\n\nBOOK'S OWN COLOPHON / COPYRIGHT PAGE:\n" + colophon if colophon else "") +
            "\n\nCANDIDATES:\n" + json.dumps(catalog, ensure_ascii=False) +
            "\n\nReturn the correct candidate id, or NONE.")
    try:
        d = anthropic.adjudicate(SYSTEM, user, SCHEMA)
    except Exception as e:
        return {"book_id": bid, "title": title, "action": "error", "reason": str(e)[:120]}
    chosen = str(d.get("chosen_id") or "NONE")
    conf, reason = d.get("confidence"), d.get("reason", "")
    if chosen not in valid_ids:  # NONE or a hallucinated id → no proposal
        return {"book_id": bid, "title": title, "action": "none", "confidence": conf,
                "reason": reason or "Haiku: no confident match"}
    try:
        detail = hardcover.book_by_id(chosen)
    except Exception as e:
        return {"book_id": bid, "title": title, "action": "error",
                "reason": f"lookup of chosen hcid {chosen} failed: {str(e)[:100]}"}
    if not detail:
        return {"book_id": bid, "title": title, "action": "none", "confidence": conf,
                "reason": f"chosen hcid {chosen} not found in Hardcover"}
    return {
        "book_id": bid, "title": title, "action": "propose", "chosen_id": chosen,
        "chosen_title": detail.get("title") or next(c["title"] for c in catalog if c["id"] == chosen),
        "authors": (detail.get("authors")
                    or next((c["authors"] for c in catalog if c["id"] == chosen), None)),
        "isbn": detail.get("isbn"), "slug": detail.get("slug"),
        "confidence": conf, "is_set": d.get("is_set"), "reason": reason,
        "source": "epub-colophon" if colophon else None,
    }


def _escalate(book, signals, p, store, settle):
    """Ask the stronger model about a book the first model left open, and return its
    proposal in place of `p`. `confirmed` says whether the proposal may be applied: the
    title and author fit the file, or both models chose the same book independently and
    its title is close. Two models can agree on a translation, which would rename the book."""
    bid, title, usage, found = book["book_id"], book["title"], {}, None
    try:
        found = identify.identify(book, signals, _search_candidates(title, book.get("authors", "")),
                                  ESCALATION_MODEL, usage)
    except Exception as e:  # noqa: BLE001 — an outage; the first answer stands and the next run asks again
        return {**p, "escalation_error": f"{ESCALATION_MODEL}: {str(e)[:150]}"}
    finally:
        store.escalation_put(bid, _fingerprint(book), ESCALATION_MODEL,
                             (found or {}).get("chosen_id"), settle and found is not None, usage)
    out = {"book_id": bid, "title": title, "action": "none", "confidence": None,
           "escalated": ESCALATION_MODEL, "reason": f"{ESCALATION_MODEL}: {found['reason']}"}
    if not found["chosen_id"]:
        return out
    detail = found["detail"]
    agreed = (p["action"] == "propose" and p.get("chosen_id") == found["chosen_id"]
              and matcher._title_match(detail.get("title"), title))
    return {**out, "action": "propose", "chosen_id": found["chosen_id"],
            "chosen_title": detail.get("title"), "authors": detail.get("authors"),
            "isbn": detail.get("isbn"), "slug": detail.get("slug"),
            "is_set": matcher.is_set(detail), "source": "escalation",
            "confirmed": agreed or identify.fits_file(detail, book, signals)}


def _certain(p, min_conf):
    """Whether the first model's proposal needs no second opinion."""
    return p["action"] in ("propose", "propose-below") and (p.get("confidence") or 0) >= min_conf


def _reopen(row, min_conf):
    """Whether the stronger model can still add something to a skip entry. After a refused
    heal or a certain answer, the first model would only repeat itself."""
    return row["action"] != "refused" and not _certain({**row, "confidence": row["conf"]}, min_conf)


def run_resolve(limit=None, book_ids=None, apply=False, min_conf=AUTO_CONF, g=None,
                store=None, force=False):
    """Resolve the given books, or every audit-flagged mis-seed and every book `enrich`
    gave up on. With apply=True, heal the proposals at confidence >= min_conf via the real
    heal engine (set the resolved ISBN + id + locks → refresh); the rest stay propose-only.

    With a stronger model configured, it answers for each book still below min_conf, up to
    ESCALATION_DAILY questions a day. Its confirmed proposals, and those for the books
    `enrich` gave up on, are healed only with ESCALATION_APPLY.

    Books already on the skip-list (resolved to no-match / below-threshold on a prior
    run, title+author unchanged) are filtered out and returned under `skipped` instead
    of being re-queried. `force` ignores the skip-list and the cached audit verdicts; an explicit `book_ids` is always
    treated as a deliberate re-check (skip-list bypassed for those)."""
    if apply:
        assert_preconditions(g)
    explicit = bool(book_ids)
    if book_ids:
        allb = {b["book_id"]: b for b in audit.all_books()}
        books, stuck = [allb[i] for i in book_ids if i in allb], set()
    else:
        cats = audit.run_audit(limit=limit, store=None if force else store, record=apply)["categories"]
        books = [b for b, _ in cats.get("review-misseed", [])]
        # A newer import is left alone: `enrich` may still get it linked by the server.
        stuck = set(store.enrich_stuck_ids()) if store else set()
        books += [b for b, _ in cats.get("no-hcid", []) if b["book_id"] in stuck]
    skipped = []
    questions = ESCALATION_DAILY - store.escalations_today() if (ESCALATION_MODEL and store) else 0
    if store and not explicit and not force:
        skips, active, reopened = store.skip_map(), [], 0
        asked = store.escalated() if questions > 0 else set()
        for b in books:
            row = _cached_skip(b, skips)
            if (row and reopened < questions and _reopen(row, min_conf)
                    and (b["book_id"], _fingerprint(b)) not in asked):
                row, reopened = None, reopened + 1
            (skipped if row else active).append(row or b)
        books = active
    run_id = (store.new_run_id() + "-resolve") if (apply and store) else None
    proposals, errors = [], 0
    for i, b in enumerate(books):
        if i > 0:
            time.sleep(1.0)
        p = resolve(b)
        # Below the gate (or no match)? Inspect the actual EPUB and re-adjudicate with
        # its OPF ISBN + colophon as extra signal — the only books that pay for file I/O.
        if not p.get("source") and (p["action"] == "none" or (p.get("confidence") or 0) < min_conf):
            sig = _epub_signals(b["book_id"])
            if sig and (sig.get("opf_isbns") or sig.get("colophon_text")):
                p2 = resolve(b, file_signals=sig)
                if (p2.get("confidence") or 0) > (p.get("confidence") or 0):
                    p = p2
            if questions > 0 and p["action"] != "error" and not _certain(p, min_conf):
                questions -= 1
                p = _escalate(b, sig, p, store, settle=apply)
        accepted = p["confirmed"] if p.get("confirmed") is not None else _certain(p, min_conf)
        if apply and accepted and (ESCALATION_APPLY or not (p.get("escalated") or b["book_id"] in stuck)):
            try:
                heal_book(g, store, run_id, b["book_id"], p.get("isbn"), p["chosen_id"], p["slug"],
                          dry_run=False, title=p.get("chosen_title"))
                p["applied"] = True
            except WrongWorkError as e:
                p.update(applied=False, apply_error=str(e)[:200], wrong_work=True)
            except Exception as e:
                p["applied"], p["apply_error"] = False, str(e)[:100]
        if apply and store:
            _record_skip(store, b, p)
        proposals.append(p)
        # Adjudication failures (action=error: Anthropic/Hardcover down) count toward
        # the breaker just like apply failures — an outage must not walk the whole list.
        if p["action"] == "error" or p.get("apply_error") or p.get("escalation_error"):
            errors += 1
            if errors >= ABORT_ERRORS:
                p["aborted"] = True
                break
    return {"count": len(proposals), "proposals": proposals, "run_id": run_id,
            "applied": sum(1 for p in proposals if p.get("applied")), "skipped": skipped}


def heal_command(book_id, chosen_id, isbn):
    """The command that applies a standing proposal. Another `resolve` would ask the model
    again and could apply a different book."""
    return (f"colophon heal {book_id} --hcid {chosen_id}" + (f" --isbn {isbn}" if isbn else "")
            + " --apply")


def basis(conf, confirmed=None):
    """How sure a proposal is. The stronger model gives no confidence number."""
    if conf is not None:
        return f"conf {conf}"
    return "stronger model" + ("" if confirmed is None else ", confirmed" if confirmed else ", not confirmed")


def render(result):
    props = result["proposals"]
    proposed = [p for p in props if p["action"] == "propose"]
    none = [p for p in props if p["action"] == "none"]
    err = [p for p in props if p["action"] == "error"]
    applied = [p for p in proposed if p.get("applied")]
    skipped = result.get("skipped", [])
    L = [f"# Colophon mis-seed resolution — {time.strftime('%Y-%m-%d %H:%M')}",
         f"\n**{len(props)}** mis-seeds · **{len(applied)}** auto-applied · "
         f"**{len(proposed) - len(applied)}** proposed (below threshold) · "
         f"**{len(none)}** no-match · **{len(err)}** error · "
         f"**{len(skipped)}** cached-skipped\n",
         "## Re-seeds\n"]
    for p in sorted(proposed, key=lambda p: -(p.get("confidence") or 0)):
        tag = "✓ APPLIED" if p.get("applied") else ("apply-FAILED" if p.get("apply_error") else "proposed")
        via = f"  _via {p['source']}_" if p.get("source") else ""
        L.append(f"- `{p['book_id']}` {p['title']!r}  [{tag}]{via}")
        L.append(f"    → **{p['chosen_title']!r}**  (hcid {p['chosen_id']}, isbn {p.get('isbn')}, "
                 f"{basis(p.get('confidence'), p.get('confirmed'))}{', SET' if p.get('is_set') else ''})")
        if p.get("apply_error"):
            L.append(f"    apply error: {p['apply_error']}")
        if p.get("reason"):
            L.append(f"    _{p['reason']}_")
        if not p.get("applied") and not p.get("wrong_work"):
            L.append(f"    apply: `{heal_command(p['book_id'], p['chosen_id'], p.get('isbn'))}`")
    failed = [p for p in props if p.get("escalation_error")]
    if failed:
        L.append("\n## Stronger model not reached — asked again next run\n")
        L += [f"- `{p['book_id']}` {p['title']!r} — {p['escalation_error']}" for p in failed]
    if none:
        L.append("\n## No confident match — leave flagged / manual\n")
        for p in none:
            L.append(f"- `{p['book_id']}` {p['title']!r} — {p.get('reason', '')}")
    if err:
        L.append("\n## Errors\n")
        for p in err:
            L.append(f"- `{p['book_id']}` {p['title']!r} — {p.get('reason', '')}")
    if skipped:
        below = [s for s in skipped if s.get("action") == "propose-below"]
        L.append(f"\n## Cached unresolvable — not re-queried ({len(skipped)})\n")
        if below:
            L.append("Standing proposals (a match was found but below the auto-apply "
                     "gate — apply manually if correct):\n")
            for s in sorted(below, key=lambda s: -(s.get("conf") or 0)):
                L.append(f"- `{s['book_id']}` {s.get('title')!r} → **{s.get('chosen_title')!r}** "
                         f"(hcid {s.get('chosen_id')}, isbn {s.get('isbn')}, {basis(s.get('conf'))})")
                L.append(f"    apply: `{heal_command(s['book_id'], s.get('chosen_id'), s.get('isbn'))}`")
        n_none = len(skipped) - len(below)
        if n_none:
            L.append(f"\n{n_none} cached no-match. `colophon resolve --force` re-checks every "
                     "skipped book; `colophon resolve --clear-skips` forgets them.")
    return "\n".join(L) + "\n"
