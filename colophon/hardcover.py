"""Hardcover API client (read-only).

Reads the API key from `COLOPHON_HARDCOVER_KEY` (or `HARDCOVER_API_KEY`) and calls
the Hardcover GraphQL API. Alternatively, if `COLOPHON_HARDCOVER_QUERY_CMD` is set,
executes that command with the GraphQL query on stdin and parses the JSON response.
"""
import json
import os
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.request

from . import languages

# Optional command that takes a GraphQL query on stdin and returns the JSON response,
# so the API key need not enter this process. Unset by default — use the key instead.
QUERY_SH = os.environ.get("COLOPHON_HARDCOVER_QUERY_CMD")
HC_ENDPOINT = "https://api.hardcover.app/v1/graphql"


class HardcoverError(Exception):
    pass


def _api_key():
    k = os.environ.get("COLOPHON_HARDCOVER_KEY") or os.environ.get("HARDCOVER_API_KEY")
    if not k:
        return None
    k = k.strip()
    return k[7:].strip() if k.lower().startswith("bearer ") else k


def query(graphql):
    key = _api_key()
    for attempt in range(5):
        try:
            if key:
                req = urllib.request.Request(
                    HC_ENDPOINT, data=json.dumps({"query": graphql}).encode(),
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=60) as response:
                    data = json.load(response)
            elif QUERY_SH:  # delegate so the key never enters this process
                # shlex.split so the command may carry arguments — same convention
                # as COLOPHON_NOTIFY_CMD in maintain.push().
                r = subprocess.run(shlex.split(QUERY_SH), input=graphql,
                                   capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    raise HardcoverError(f"query command failed: {r.stderr.strip()[:200]}")
                data = json.loads(r.stdout)
            else:
                raise HardcoverError("no Hardcover credentials — set COLOPHON_HARDCOVER_KEY "
                                     "(or COLOPHON_HARDCOVER_QUERY_CMD)")
            if data.get("errors"):
                raise HardcoverError(f"hardcover errors: {data['errors']}")
            return data.get("data") or {}
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry_after = (e.headers.get("Retry-After") or "").strip() if e.headers else ""
                sleep_time = min(2 ** attempt * 2, 30)
                if retry_after.isdigit():
                    val = int(retry_after)
                    if val > 1_000_000_000:
                        val = max(1, val - int(time.time()))
                    if val > 60:
                        raise HardcoverError(f"Hardcover rate-limited (Retry-After={val}s)") from e
                    sleep_time = min(val, 30)
                if attempt < 4:
                    time.sleep(sleep_time)
                    continue
                raise HardcoverError("Hardcover rate-limited (HTTP 429)") from e
            raise


def _select_isbn(book):
    preferred = languages.edition_languages()
    default_ed = book.get("default_physical_edition") or {}
    default_isbn = default_ed.get("isbn_13")
    default_lang = ((default_ed.get("language") or {}).get("code2") or "").strip()
    if default_isbn and (not default_lang or languages.normalize_code(default_lang) in preferred):
        return default_isbn
    eds = book.get("editions") or []
    for ed in eds:
        isbn = ed.get("isbn_13")
        lang = ((ed.get("language") or {}).get("code2") or "").strip()
        if isbn and lang and languages.normalize_code(lang) in preferred:
            return isbn
    if default_isbn:
        return default_isbn
    return eds[0]["isbn_13"] if eds else None


def book_by_id(hcid):
    """Canonical identity + signals for a Hardcover book id, or None."""
    q = (
        "query { b: books_by_pk(id: %d) { id slug title pages users_count canonical_id "
        "default_physical_edition { isbn_13 language { code2 } } "
        "editions(where:{isbn_13:{_is_null:false}}, order_by:{users_count:desc, id:asc}, limit:10){ isbn_13 language { code2 } } "
        "featured_book_series { position series { name } } "
        "book_series(order_by:{position:asc}){ position series { name } } "
        "contributions { author { name } } } }" % int(hcid)
    )
    b = query(q).get("b")
    if not b:
        return None
    isbn = _select_isbn(b)
    bs = b.get("book_series") or []
    feat = b.get("featured_book_series")
    authors = [c["author"]["name"] for c in (b.get("contributions") or []) if c.get("author")]
    return {
        "hcid": b["id"], "slug": b.get("slug"), "title": b.get("title"),
        "isbn": isbn, "pages": b.get("pages"), "users_count": b.get("users_count") or 0,
        "canonical_id": b.get("canonical_id"),
        # Default series/position is the lowest-position membership (back-compat for
        # callers that don't care which series). `featured` is the one grimmory derives
        # on refresh; `memberships` is every series the book is in, so the audit can tell
        # a valid alternate grouping (the user picking "Old Man's War" over the featured
        # "The Human Division") from a name that is no real series at all.
        "series": bs[0]["series"]["name"] if bs else None,
        "position": bs[0]["position"] if bs else None,
        "featured": ({"series": (feat.get("series") or {}).get("name"), "position": feat.get("position")}
                     if (feat and feat.get("series")) else None),
        "memberships": [{"series": (r.get("series") or {}).get("name"), "position": r.get("position")}
                        for r in bs],
        "authors": authors,
    }


def _norm_isbn(s):
    return re.sub(r'[^0-9Xx]', '', s or '').upper()


def book_by_isbn(isbn):
    """Resolve an ISBN-13/10 to a Hardcover book (same dict shape as `book_by_id`),
    or None. Goes through the allowed Typesense `search` and matches a hit whose
    `isbns` contains the ISBN — broad Hasura `editions(where:{isbn_13})` filters are
    403-restricted on this key tier (see `search`)."""
    want = _norm_isbn(isbn)
    if not want:
        return None
    for hit in search(want, per_page=8):
        if hit.get("hcid") and want in {_norm_isbn(x) for x in (hit.get("isbns") or [])}:
            try:
                return book_by_id(hit["hcid"])
            except Exception:
                return None
    return None


def search(query_text, per_page=8):
    """Full-text book search (Hardcover's Typesense `search` — the broad Hasura
    filter is 403-restricted). Returns a list of candidate dicts."""
    safe = json.dumps(query_text)  # GraphQL string literal, escaped
    gql = (f'query {{ search(query: {safe}, query_type: "Book", per_page: {int(per_page)}, '
           f'page: 1) {{ results }} }}')
    results = query(gql).get("search") or {}
    out = []
    for h in (results.get("results") or {}).get("hits") or []:
        d = h.get("document") or {}
        out.append({
            "hcid": d.get("id"), "slug": d.get("slug"), "title": d.get("title"),
            "subtitle": d.get("subtitle"), "authors": d.get("author_names") or [],
            "users_count": d.get("users_count") or 0, "pages": d.get("pages"),
            "release_year": d.get("release_year"), "compilation": bool(d.get("compilation")),
            "series_names": d.get("series_names") or [], "isbns": d.get("isbns") or [],
        })
    return out


def catalog(hits):
    """The fields of `search` hits that a language model needs to tell books apart."""
    return [{
        "id": str(c["hcid"]), "title": c["title"], "subtitle": c.get("subtitle"),
        "authors": c["authors"], "users_count": c["users_count"], "pages": c["pages"],
        "release_year": c["release_year"], "compilation": c["compilation"],
        "series": c["series_names"],
    } for c in hits if c.get("hcid")]


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UNTITLED = re.compile(r"(?i)\buntitled\b")


def _norm_series(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _pick_series_ref(book_node, series_name=None):
    want = _norm_series(series_name)
    memberships = list(book_node.get("book_series") or [])
    feat = book_node.get("featured_book_series")
    if feat:
        memberships.insert(0, feat)
    if want:
        for m in memberships:
            sid = m.get("series_id")
            sname = (m.get("series") or {}).get("name") or ""
            if sid and _norm_series(sname) == want:
                return int(sid), sname
    if feat and feat.get("series_id"):
        return int(feat["series_id"]), (feat.get("series") or {}).get("name") or ""
    for m in memberships:
        if m.get("series_id"):
            return int(m["series_id"]), (m.get("series") or {}).get("name") or ""
    return None, None


def _edition_allowed(book_node):
    allowed = languages.allowed_languages()
    if not allowed:
        return True
    codes = []
    dpe = book_node.get("default_physical_edition") or {}
    dc = ((dpe.get("language") or {}).get("code2") or "").strip()
    if dc:
        codes.append(dc)
    for ed in book_node.get("editions") or []:
        ec = ((ed.get("language") or {}).get("code2") or "").strip()
        if ec:
            codes.append(ec)
    if not codes:
        return True
    return any(languages.normalize_code(c) in allowed for c in codes)


def series_upcoming_for_book(hcid, series_name=None):
    """Fetch canonical dated series entries from Hardcover via an owned book's id.

    Returns (series_id, canonical_series_name, entries) or (None, None, []).
    """
    resolve_q = (
        "query { b: books_by_pk(id: %d) { "
        "featured_book_series { series_id series { name } } "
        "book_series { series_id featured series { name } } "
        "canonical { "
        "  featured_book_series { series_id series { name } } "
        "  book_series { series_id featured series { name } } "
        "} } }" % int(hcid)
    )
    b = query(resolve_q).get("b")
    if not b:
        return None, None, []
    sid, sname = _pick_series_ref(b, series_name=series_name)
    if sid is None and b.get("canonical"):
        sid, sname = _pick_series_ref(b["canonical"], series_name=series_name)
    if sid is None:
        return None, None, []

    series_q = (
        "query { series(where: {id: {_eq: %d}}) { "
        "id name book_series(order_by: {position: asc}) { "
        "position book { "
        "id title canonical_id release_date compilation "
        "contributions { author { name } } "
        "default_physical_edition { language { code2 } } "
        "editions(limit: 10) { language { code2 } } "
        "} } } }" % int(sid)
    )
    series_rows = query(series_q).get("series") or []
    if not series_rows:
        return sid, sname, []
    srow = series_rows[0]
    canonical_name = srow.get("name") or sname or series_name or ""
    entries = []
    seen = set()
    for bs in srow.get("book_series") or []:
        book = bs.get("book") or {}
        bid = book.get("id")
        title = (book.get("title") or "").strip()
        rdate = (book.get("release_date") or "").strip()
        if not bid or not title or _UNTITLED.search(title):
            continue
        if book.get("compilation") or book.get("canonical_id") is not None:
            continue
        if not _ISO_DATE.match(rdate):
            continue
        if not _edition_allowed(book):
            continue
        hcid_str = str(bid)
        if hcid_str in seen:
            continue
        seen.add(hcid_str)
        authors = [
            (c.get("author") or {}).get("name")
            for c in (book.get("contributions") or [])
            if (c.get("author") or {}).get("name")
        ]
        entries.append({
            "series_id": int(sid),
            "hcid": hcid_str,
            "series_name": canonical_name,
            "position": bs.get("position"),
            "title": title,
            "author": ", ".join(authors),
            "release_date": rdate,
        })
    return int(sid), canonical_name, entries
