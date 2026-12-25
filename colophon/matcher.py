"""Deterministic matcher: produce metadata update proposals for books.

When a book already carries a Hardcover ID and the local title matches the provider,
this module retrieves the canonical ISBN and proposes an update if the stored ISBN
is missing or malformed. Collections, boxed sets, and title mismatches are flagged
for review rather than updated automatically.

Proposal actions:
  heal            - set canonical ISBN and provider IDs, then refresh
  ok              - already matches canonical edition
  ok-altedition   - valid alternative edition; left untouched
  skip            - no canonical ISBN available from provider
  review-set      - collection or boxed set requiring review
  review-misseed  - local title disagrees with provider title
  review          - no provider ID (requires title and author resolution)
"""
import re

from . import hardcover

_COLLECTION = re.compile(
    r"(?i)(books?\s+\d+\s*[-–]\s*\d+)|\bomnibus\b|\bcollection\b|\bboxed?\s*set\b"
    r"|\btrilogy\b|\banthology\b|\bcomplete\b")


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _title_match(a, b):
    """LOOSE match — good enough to ROUTE a book (review vs ok), never to WRITE.
    Substring containment means "Foundation" matches "Foundation and Empire"; gating
    a heal on this would lock the wrong work (series title-prefix naming is common)."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    ta, tb = set(na.split()), set(nb.split())
    return len(ta & tb) / max(1, min(len(ta), len(tb))) >= 0.7


def _title_match_strict(a, b):
    """Near-exact match — the bar for AUTO-HEALING. Normalized equality, also accepted
    with a ':'-subtitle stripped from ONE side against the other's FULL title
    ("Mistborn: The Final Empire" vs "Mistborn"). Never prefix-vs-prefix: stripping
    both sides would bless same-franchise siblings ("Star Wars: Thrawn" vs
    "Star Wars: Thrawn Ascendancy"). Prefix titles ("Dune" vs "Dune Messiah")
    deliberately fail: anything looser goes to the resolver, which validates the
    identity before a lock."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    sa, sb = _norm((a or "").split(":")[0]), _norm((b or "").split(":")[0])
    return sa == nb or na == sb


def _plain(title):
    return re.sub(r"^(the|a|an) ", "", _norm(title))


def _title_fits(chosen, title):
    """The titles are equal, or one part of a decorated title ("Series - Title (Book 2)") is."""
    if _title_match_strict(chosen, title):
        return True
    parts = {_plain(p) for p in re.split(r"[:()\[\]]|\s[-–—]\s", title or "")}
    return bool(_plain(chosen)) and _plain(chosen) in parts


def _digits(s):
    return re.sub(r"\D", "", s or "")


def is_set(cand):
    """Set/omnibus heuristic from POC1: collection title, or low users + big pages."""
    if _COLLECTION.search(cand.get("title") or ""):
        return True
    return (cand.get("users_count") or 0) < 100 and (cand.get("pages") or 0) >= 1000


def propose(snap):
    out = {"book_id": None, "action": "review", "reason": "",
           "isbn": None, "hcid": None, "slug": None, "confidence": 0.0,
           "hc_title": None}
    if not snap:
        out["reason"] = "book not found"
        return out
    hcid = (snap.get("hardcover_book_id") or "").strip()
    cur = (snap.get("isbn_13") or "").strip()
    if not hcid:
        out["reason"] = "no hardcover id (requires title and author resolution)"
        return out
    try:
        cand = hardcover.book_by_id(hcid)
    except Exception as e:
        out["reason"] = f"hardcover lookup failed: {e}"
        return out
    if not cand:
        out["reason"] = f"hardcover id {hcid} not found"
        return out
    out["hc_title"] = cand["title"]
    if is_set(cand):
        out.update(action="review-set",
                   reason=f"set/omnibus (users={cand['users_count']}, pages={cand['pages']})")
        return out
    if not _title_match(snap.get("title"), cand["title"]):
        out.update(action="review-misseed",
                   reason=f"title mismatch: {snap.get('title')!r} vs hcid {cand['title']!r}")
        return out
    canon = cand["isbn"]
    if not canon:
        out.update(action="skip", reason="no ISBN in Hardcover for an allowed language")
        return out
    if len(_digits(cur)) == 13:
        out.update(action=("ok" if _digits(cur) == canon else "ok-altedition"),
                   reason=("already canonical" if _digits(cur) == canon
                           else f"valid non-canonical edition ({cur}); left as-is"))
        return out
    # A write needs near-exact title agreement; a loose (substring/overlap) match is
    # only strong enough to route. Otherwise "Foundation" carrying the hcid of
    # "Foundation and Empire" would be healed and LOCKED to the wrong work.
    if not _title_match_strict(snap.get("title"), cand["title"]):
        out.update(action="review-misseed",
                   reason=f"title only loosely matches hcid: {snap.get('title')!r} vs "
                          f"{cand['title']!r} — adjudicate before a write")
        return out
    # stored ISBN is missing/malformed and the identity is right → heal.
    out.update(action="heal", isbn=canon, hcid=str(cand["hcid"]), slug=cand["slug"],
               confidence=0.95, reason=f"set canonical ISBN {canon} (was {cur or 'none'})")
    return out
