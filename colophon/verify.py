"""Check whether a downloaded ebook is the requested book. Read-only, no server database.

The file's OPF ISBN is resolved on Hardcover and compared with the requested work. Without
a usable ISBN, or when it names another work with another title than the file's own, the
language model identifies the file from its title, author and copyright page.

The acquisition gate deletes a file on MISMATCH, so a doubt must end as UNVERIFIABLE.
"""
from . import epub, hardcover, languages, matcher

MATCH = "match"
MISMATCH = "mismatch"
UNVERIFIABLE = "unverifiable"

# Below this model confidence the file is held. Model verdicts are capped at 0.9, below the
# 0.97 of an ISBN match.
_LLM_MIN = 0.8


def _result(verdict, confidence, reason, **evidence):
    out = {"verdict": verdict, "confidence": round(confidence, 2), "reason": reason}
    out.update({k: v for k, v in evidence.items() if v is not None})
    return out


def _canon(book):
    """Work-level key for a Hardcover book dict: its canonical id, else its own id."""
    return str(book.get("canonical_id") or book.get("hcid"))


def _same_work(a, b):
    """Whether two Hardcover books are one work. A duplicate record points at the work via
    `canonical_id`."""
    return _canon(a) == _canon(b) or str(a.get("hcid")) == str(b.get("hcid"))


def _authors_agree(req_authors, file_authors):
    """False only when both sides name authors and they disagree. Name forms vary (initials,
    pen names, translators), so a disagreement may hold a file but never reject it."""
    if not req_authors or not file_authors:
        return True
    return matcher._title_match(file_authors, req_authors)


def _file_book_from_isbns(isbns):
    """First OPF ISBN that resolves to a Hardcover book → (isbn, book), else (None, None)."""
    for isbn in isbns:
        try:
            book = hardcover.book_by_isbn(isbn)
        except Exception:
            continue
        if book and book.get("hcid"):
            return isbn, book
    return None, None


def _colophon_match(sig, req_hcid):
    """(isbn, book) when an ISBN on the colophon page is an edition of the requested work,
    else (None, None). Such a page can also list other books' ISBNs, so a different work
    proves nothing, and a match must not contradict the file's OPF title."""
    isbn, book = _file_book_from_isbns(sig.get("colophon_isbns") or [])
    if not book:
        return None, None
    if sig.get("opf_title") and not matcher._title_match_strict(book.get("title"), sig["opf_title"]):
        return None, None
    try:
        requested = hardcover.book_by_id(req_hcid)
    except Exception:
        requested = None
    if str(book.get("hcid")) == req_hcid or (requested and _same_work(book, requested)):
        return isbn, book
    return None, None


def _share_author(a, b):
    """True unless both books name authors and no name of one is contained in a name of the
    other ("Donella Meadows" in "Donella H. Meadows")."""
    a, b = ([set(matcher._norm(n).split()) for n in book.get("authors") or []] for book in (a, b))
    return not a or not b or any(x <= y or y <= x for x in a for y in b)


def _compare(file_book, req_book):
    """(verdict, confidence, relation) of the file's Hardcover book to the requested one.
    Hardcover holds unlinked duplicate entries, so two ids for one title are no mismatch."""
    if _same_work(file_book, req_book):
        return MATCH, 0.97, "same work as"
    titles = [(book.get("title") or "").replace("&", "and") for book in (file_book, req_book)]
    if not matcher._title_match_strict(*titles):
        return MISMATCH, 0.9, "different work from"
    if _share_author(file_book, req_book):
        return MATCH, 0.8, "same title as"
    return UNVERIFIABLE, 0.0, "same title as, but another author than,"


def _isbn_verdict(requested, isbn, file_book):
    """The verdict on the Hardcover book that the file's ISBN names."""
    req_hcid = str(requested["hcid"]) if requested.get("hcid") else None
    req_title = requested.get("title")
    file_hcid = str(file_book.get("hcid"))
    file_title = file_book.get("title")
    if req_hcid:
        try:
            req_book = hardcover.book_by_id(req_hcid)
        except Exception:
            req_book = None
        if req_book:
            verdict, conf, rel = _compare(file_book, req_book)
            return _result(verdict, conf,
                           f"file ISBN {isbn} -> hc#{file_hcid} {file_title!r}; {rel} requested hc#{req_hcid}",
                           source="isbn-id", isbn=isbn, file_hcid=file_hcid, file_title=file_title)
        # Without the requested work, canonical ids cannot be compared. Another edition of the
        # same work has another id, so a different id is HELD: a mismatch deletes a good book.
        if file_hcid == req_hcid:
            return _result(MATCH, 0.95,
                           f"file ISBN {isbn} -> hc#{file_hcid} {file_title!r}; same id as requested hc#{req_hcid} (requested work did not resolve)",
                           source="isbn-id", isbn=isbn, file_hcid=file_hcid, file_title=file_title)
        return _result(UNVERIFIABLE, 0.0,
                       f"requested hc#{req_hcid} did not resolve; file is hc#{file_hcid} {file_title!r} — cannot confirm same work",
                       source="req-unresolved", isbn=isbn, file_hcid=file_hcid, file_title=file_title)
    if req_title:
        file_auth = ", ".join(file_book.get("authors") or []) or None
        title_ok = matcher._title_match(file_title or "", req_title)
        if title_ok and not _authors_agree(requested.get("authors"), file_auth):
            # Can be another work, or just "J.R.R." vs "John Ronald Reuel", so only a HOLD
            # is safe.
            return _result(UNVERIFIABLE, 0.0,
                           f"file ISBN {isbn} -> hc#{file_hcid} {file_title!r} ~ requested title, "
                           f"but by {file_auth!r}, not {requested['authors']!r} — held",
                           source="author-mismatch", isbn=isbn, file_hcid=file_hcid,
                           file_title=file_title)
        verdict = MATCH if title_ok else MISMATCH
        rel = "~ requested title" if title_ok else "!= requested title"
        return _result(verdict, 0.80 if title_ok else 0.75,
                       f"file ISBN {isbn} -> hc#{file_hcid} {file_title!r} {rel} {req_title!r} (no id given)",
                       source="isbn-title", isbn=isbn, file_hcid=file_hcid, file_title=file_title)
    return _result(UNVERIFIABLE, 0.0, "no requested identity supplied", source="no-request")


def verify(requested, file_path):
    """requested: {"hcid": <id>} (primary) or {"title": ..., "authors": ...} (fallback).
    file_path: the downloaded book file. Returns a verdict dict
    {"verdict", "confidence", "reason", ...evidence}."""
    sig = epub.inspect(file_path)
    if not sig:
        return _result(UNVERIFIABLE, 0.0,
                       "no embedded signals (non-EPUB or unreadable file)",
                       source="no-file-signal")

    allowed = languages.allowed_languages()
    prose_lang = sig.get("prose_language")
    if allowed and prose_lang and not languages.prose_allowed(prose_lang, allowed):
        return _result(MISMATCH, 0.96,
                       f"book prose language {prose_lang!r} is not in allowed languages",
                       source="disallowed-language", detected_language=prose_lang)

    req_hcid = str(requested["hcid"]) if requested.get("hcid") else None
    req_title = requested.get("title")

    isbn, file_book = _file_book_from_isbns(sig.get("opf_isbns") or [])
    if not file_book and req_hcid:
        isbn, file_book = _colophon_match(sig, req_hcid)

    if file_book:
        result = _isbn_verdict(requested, isbn, file_book)
        # A collection can carry the ISBN of its first book, so an ISBN whose book has
        # another title than the file cannot prove a mismatch.
        opf_title = sig.get("opf_title")
        if (result["verdict"] != MISMATCH or not opf_title
                or matcher._title_fits(file_book.get("title"), opf_title)):
            return result

    # No ISBN settles it, so the resolver identifies the file.
    opf_title, opf_author = sig.get("opf_title"), sig.get("opf_author")
    if not opf_title:
        return _result(UNVERIFIABLE, 0.0,
                       "no embedded ISBN and no title in the file to adjudicate on",
                       source="no-signal")

    from . import resolver  # lazy: keeps verify's import surface light (epub/hardcover/matcher)
    try:
        prop = resolver.resolve({"book_id": None, "title": opf_title, "authors": opf_author or ""},
                                file_signals=sig)
    except Exception as e:
        return _result(UNVERIFIABLE, 0.0, f"adjudication failed: {str(e)[:80]}", source="llm-error")

    conf = prop.get("confidence") or 0.0
    chosen = str(prop["chosen_id"]) if prop.get("chosen_id") else None
    if prop.get("action") != "propose" or not chosen or conf < _LLM_MIN:
        return _result(UNVERIFIABLE, round(conf, 2),
                       f"file not confidently identified ({prop.get('reason') or prop.get('action')})",
                       source="llm-lowconf", opf_title=opf_title, chosen_id=chosen)

    file_title = prop.get("chosen_title")
    if req_hcid:
        try:
            chosen_book = hardcover.book_by_id(chosen)
            req_book = hardcover.book_by_id(req_hcid)
        except Exception:
            chosen_book = req_book = None
        if chosen_book and req_book:
            verdict, limit, rel = _compare(chosen_book, req_book)
            return _result(verdict, round(min(conf, limit, 0.9), 2),
                           f"file adjudicated -> hc#{chosen} {file_title!r}; {rel} requested hc#{req_hcid}",
                           source="llm-adjudicated", file_hcid=chosen, file_title=file_title)
        # As in _isbn_verdict, only an equal id is a safe positive after a failed lookup.
        if chosen == req_hcid:
            return _result(MATCH, round(min(conf, 0.9), 2),
                           f"file adjudicated -> hc#{chosen} {file_title!r}; same id as requested hc#{req_hcid} (a work lookup did not resolve)",
                           source="llm-adjudicated", file_hcid=chosen, file_title=file_title)
        return _result(UNVERIFIABLE, 0.0,
                       f"file adjudicated -> hc#{chosen} {file_title!r}; requested hc#{req_hcid} or chosen work did not resolve — cannot confirm same work",
                       source="req-unresolved", file_hcid=chosen, file_title=file_title)
    if req_title:
        file_auth = ", ".join(prop.get("authors") or []) or None
        title_ok = matcher._title_match(file_title or "", req_title)
        if title_ok and not _authors_agree(requested.get("authors"), file_auth):
            return _result(UNVERIFIABLE, 0.0,
                           f"file adjudicated -> hc#{chosen} {file_title!r} ~ requested title, "
                           f"but by {file_auth!r}, not {requested['authors']!r} — held",
                           source="author-mismatch", file_hcid=chosen, file_title=file_title)
        verdict = MATCH if title_ok else MISMATCH
        rel = "same work as" if title_ok else "different work from"
        return _result(verdict, round(min(conf, 0.9), 2),
                       f"file adjudicated -> hc#{chosen} {file_title!r}; {rel} requested",
                       source="llm-adjudicated", file_hcid=chosen, file_title=file_title)
    return _result(UNVERIFIABLE, 0.0, "no requested identity supplied", source="no-request")
