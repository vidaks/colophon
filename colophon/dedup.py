"""Library duplicate detection and conservative pruning.

Finds duplicate copies of the same work across formats and editions, ranks each
group to keep the copy with active reading progress or the most complete file,
and deletes redundant copies only when `--apply` is combined with
`COLOPHON_ALLOW_DELETE=1`.
"""
import os
import re
import time
from collections import defaultdict

from . import grimmory, matcher
from .heal import assert_preconditions

_FORMAT_RANK = {"epub": 5, "cbz": 4, "cbr": 4, "pdf": 3, "azw3": 2, "mobi": 1}
_TRAILING_NOISE = re.compile(r"(?:\s*[\(\[][^\)\]]*[\)\]])+\s*$")


def _clean_title_key(title):
    raw = (title or "").strip()
    stripped = _TRAILING_NOISE.sub("", raw).strip() or raw
    return matcher._norm(stripped)


def _primary_author_key(authors):
    first = (authors or "").split(",")[0].strip()
    return matcher._norm(first)


def _series_conflict(a, b):
    sa, sb = matcher._norm(a.get("series_name")), matcher._norm(b.get("series_name"))
    na, nb = (a.get("series_number") or "").strip(), (b.get("series_number") or "").strip()
    if sa and sb and sa == sb and na and nb:
        try:
            return float(na) != float(nb)
        except ValueError:
            return na != nb
    return False


def rank_key(book):
    """Higher tuple wins: preserve reading progress, then best format, then size."""
    fmts = book.get("formats") or []
    fmt_rank = max((_FORMAT_RANK.get(f, 0) for f in fmts), default=0)
    return (
        1 if book.get("has_progress") else 0,
        fmt_rank,
        int(book.get("kb") or 0),
        1 if (book.get("series_name") or "").strip() else 0,
        1 if (book.get("hcid") or "").strip() else 0,
        book.get("added") or "",
        int(book["book_id"]),
    )


def find_duplicates(inventory):
    """Return duplicate groups as dicts with `keep`, `losers`, `protected`, and `reason`."""
    by_id = {b["book_id"]: b for b in inventory}
    parent = {bid: bid for bid in by_id}
    reasons = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b, reason):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
            reasons.setdefault(ra, reason)

    by_ta = defaultdict(list)
    by_hcid = defaultdict(list)
    for b in inventory:
        tk = _clean_title_key(b.get("title"))
        ak = _primary_author_key(b.get("authors"))
        if tk and ak:
            by_ta[(tk, ak)].append(b)
        hcid = (b.get("hcid") or "").strip()
        if hcid:
            by_hcid[hcid].append(b)

    for bucket in by_ta.values():
        if len(bucket) < 2:
            continue
        anchor = bucket[0]
        for other in bucket[1:]:
            if not _series_conflict(anchor, other):
                union(anchor["book_id"], other["book_id"], "same-title-author")

    for bucket in by_hcid.values():
        if len(bucket) < 2:
            continue
        for i, a in enumerate(bucket):
            for b in bucket[i + 1:]:
                if _series_conflict(a, b):
                    continue
                if matcher._title_match_strict(a.get("title"), b.get("title")):
                    union(a["book_id"], b["book_id"], "same-hcid-title")

    clusters = defaultdict(list)
    for bid, b in by_id.items():
        clusters[find(bid)].append(b)

    groups = []
    for root, members in clusters.items():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=rank_key, reverse=True)
        keep = ordered[0]
        losers, protected = [], []
        for m in ordered[1:]:
            if m.get("has_progress"):
                protected.append(m)
            else:
                losers.append(m)
        groups.append({
            "keep": keep,
            "losers": losers,
            "protected": protected,
            "reason": reasons.get(root, "same-title-author"),
        })
    groups.sort(key=lambda g: (matcher._norm(g["keep"].get("title")), g["keep"]["book_id"]))
    return groups


def allow_delete_enabled():
    return os.environ.get("COLOPHON_ALLOW_DELETE") == "1"


def run(g=None, store=None, apply=False, allow_delete=None):
    """Detect duplicates and optionally delete redundant losers via Grimmory API."""
    if allow_delete is None:
        allow_delete = allow_delete_enabled()
    inventory = grimmory.dedup_inventory()
    groups = find_duplicates(inventory)
    deleted, errors, skipped_protected = [], [], 0
    for grp in groups:
        skipped_protected += len(grp["protected"])
    run_id = (store.new_run_id() + "-dedup") if (apply and allow_delete and store) else None
    if apply and not allow_delete:
        return {
            "total": len(inventory), "groups": groups, "deleted": deleted,
            "protected": skipped_protected, "errors": errors, "apply": False,
            "blocked_reason": "COLOPHON_ALLOW_DELETE=1 required to delete books",
            "run_id": None,
        }
    if apply and groups:
        assert_preconditions(g)
        for grp in groups:
            if not grp["losers"]:
                continue
            keep = grp["keep"]
            loser_ids = [m["book_id"] for m in grp["losers"]]
            snaps = {bid: grimmory.snapshot(bid) for bid in loser_ids}
            try:
                g.delete_books(loser_ids)
                for m in grp["losers"]:
                    bid = m["book_id"]
                    deleted.append({"book_id": bid, "title": m.get("title"),
                                    "kept_book_id": keep["book_id"], "reason": grp["reason"]})
                    if store:
                        store.record(run_id, bid, "dedup-delete", dry_run=False, ok=True,
                                     before=snaps.get(bid),
                                     target={"kept_book_id": keep["book_id"], "reason": grp["reason"]})
            except Exception as e:  # noqa: BLE001 — record failure, continue other groups
                err = str(e)[:160]
                errors.append(f"keep={keep['book_id']} delete={loser_ids}: {err}")
                if store:
                    for bid in loser_ids:
                        store.record(run_id, bid, "dedup-delete", dry_run=False, ok=False,
                                     error=err, before=snaps.get(bid),
                                     target={"kept_book_id": keep["book_id"], "reason": grp["reason"]})
    return {
        "total": len(inventory), "groups": groups, "deleted": deleted,
        "protected": skipped_protected, "errors": errors, "apply": apply,
        "blocked_reason": None, "run_id": run_id,
    }


def render(res):
    groups = res["groups"]
    L = [f"# Colophon duplicate audit — {time.strftime('%Y-%m-%d %H:%M')}",
         f"\n**{res['total']}** live books scanned · **{len(groups)}** duplicate group(s) · "
         f"**{len(res['deleted'])}** deleted · **{res['protected']}** protected (reading progress) · "
         f"**{len(res['errors'])}** errors."]
    if res.get("blocked_reason"):
        L.append(f"\n_Delete blocked: {res['blocked_reason']}_")
    for grp in groups:
        k = grp["keep"]
        k_fmt = "/".join(k.get("formats") or ["?"])
        k_prog = " [READING]" if k.get("has_progress") else ""
        L.append(f"\n- **KEEP** `{k['book_id']}` {k['title']!r} ({k_fmt}, {k['kb']} KB{k_prog}) [{grp['reason']}]")
        for m in grp["losers"]:
            m_fmt = "/".join(m.get("formats") or ["?"])
            L.append(f"  - {'DELETED' if res['apply'] else 'drop'} `{m['book_id']}` {m['title']!r} ({m_fmt}, {m['kb']} KB)")
        for m in grp["protected"]:
            m_fmt = "/".join(m.get("formats") or ["?"])
            L.append(f"  - protected `{m['book_id']}` {m['title']!r} ({m_fmt}, {m['kb']} KB, has progress)")
    if res["errors"]:
        L.append("\n## Errors")
        L += [f"- {e}" for e in res["errors"]]
    return "\n".join(L) + "\n"
