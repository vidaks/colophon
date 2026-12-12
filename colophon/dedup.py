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
    raw = (authors or "").strip()
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) == 2:
        left_tokens = matcher._norm(parts[0]).split()
        right_tokens = matcher._norm(parts[1]).split()
        if (
            len(left_tokens) == 1
            and 1 <= len(right_tokens) <= 3
            and (len(right_tokens) <= 2 or any(len(t) == 1 for t in right_tokens))
        ):
            # Single inverted author ("Swan, T L" or "Tolkien, J.R.R.")
            return " ".join(sorted(set(left_tokens + right_tokens)))
    first = parts[0] if parts else raw
    return " ".join(sorted(set(matcher._norm(first).split())))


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


def find_redundant_files(multifile_rows, get_primary_id_fn):
    """Find non-primary book_file rows strictly inferior to or smaller than primary."""
    groups = []
    for row in multifile_rows:
        bid = row["book_id"]
        files = row.get("files") or []
        if len(files) < 2:
            continue
        primary_id = get_primary_id_fn(bid)
        if primary_id is None:
            continue
        primary = next((f for f in files if f["file_id"] == primary_id), None)
        if primary is None:
            continue
        p_rank = _FORMAT_RANK.get(primary.get("format") or "", 0)
        p_kb = int(primary.get("kb") or 0)
        redundant, kept_larger = [], []
        for f in files:
            if f["file_id"] == primary_id:
                continue
            f_rank = _FORMAT_RANK.get(f.get("format") or "", 0)
            f_kb = int(f.get("kb") or 0)
            if f_rank < p_rank or (f_rank == p_rank and f_kb <= p_kb):
                redundant.append(f)
            else:
                kept_larger.append(f)
        if redundant:
            groups.append({
                "book_id": bid,
                "title": row.get("title") or "",
                "primary_file": primary,
                "redundant_files": redundant,
                "kept_larger": kept_larger,
            })
    groups.sort(key=lambda g: g["book_id"])
    return groups


def allow_delete_enabled():
    return os.environ.get("COLOPHON_ALLOW_DELETE") == "1"


def _primary_file_id(g, book_id):
    data = g.get_book(book_id) or {}
    pf = data.get("primaryFile") or {}
    pid = pf.get("id")
    return int(pid) if pid is not None else None


def run(g=None, store=None, apply=False, allow_delete=None):
    """Detect duplicates and optionally delete redundant losers via Grimmory API."""
    if allow_delete is None:
        allow_delete = allow_delete_enabled()
    inventory = grimmory.dedup_inventory()
    groups = find_duplicates(inventory)
    deleted, deleted_files, errors, skipped_protected = [], [], [], 0
    file_groups = []
    if g is not None and hasattr(g, "get_book"):
        multifile = grimmory.multifile_books()
        if multifile:
            def _safe_primary(bid):
                try:
                    return _primary_file_id(g, bid)
                except Exception as e:  # noqa: BLE001 — surface lookup error without aborting scan
                    errors.append(f"book={bid} primary-file lookup: {str(e)[:160]}")
                    return None
            file_groups = find_redundant_files(multifile, _safe_primary)
    for grp in groups:
        skipped_protected += len(grp["protected"])
    run_id = (store.new_run_id() + "-dedup") if (apply and allow_delete and store) else None
    if apply and not allow_delete:
        return {
            "total": len(inventory), "groups": groups, "file_groups": file_groups,
            "deleted": deleted, "deleted_files": deleted_files,
            "protected": skipped_protected, "errors": errors, "apply": False,
            "blocked_reason": "COLOPHON_ALLOW_DELETE=1 required to delete books",
            "run_id": None,
        }
    if apply and (groups or file_groups):
        assert_preconditions(g)
        deleted_book_ids = set()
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
                    deleted_book_ids.add(bid)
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
        for fg in file_groups:
            bid = fg["book_id"]
            if bid in deleted_book_ids:
                continue
            pf = fg["primary_file"]
            for rf in fg["redundant_files"]:
                try:
                    g.delete_book_file(bid, rf["file_id"])
                    deleted_files.append({
                        "book_id": bid, "title": fg["title"],
                        "file_id": rf["file_id"], "file_name": rf["file_name"],
                        "format": rf["format"], "kb": rf["kb"],
                        "kept_file_id": pf["file_id"],
                    })
                    if store:
                        store.record(
                            run_id, bid, "dedup-delete-file", dry_run=False, ok=True,
                            before=rf, target={"kept_file_id": pf["file_id"], "primary_kb": pf["kb"]},
                        )
                except Exception as e:  # noqa: BLE001 — record failure, continue remaining files
                    err = str(e)[:160]
                    errors.append(f"book={bid} delete_file={rf['file_id']}: {err}")
                    if store:
                        store.record(
                            run_id, bid, "dedup-delete-file", dry_run=False, ok=False,
                            error=err, before=rf,
                            target={"kept_file_id": pf["file_id"], "primary_kb": pf["kb"]},
                        )
    return {
        "total": len(inventory), "groups": groups, "file_groups": file_groups,
        "deleted": deleted, "deleted_files": deleted_files,
        "protected": skipped_protected, "errors": errors, "apply": apply,
        "blocked_reason": None, "run_id": run_id,
    }


def render(res):
    groups = res["groups"]
    file_groups = res.get("file_groups") or []
    deleted_files = res.get("deleted_files") or []
    L = [f"# Colophon duplicate audit — {time.strftime('%Y-%m-%d %H:%M')}",
         f"\n**{res['total']}** live books scanned · **{len(groups)}** duplicate group(s) · "
         f"**{len(res['deleted'])}** books deleted · **{len(file_groups)}** multi-file book(s) · "
         f"**{len(deleted_files)}** files deleted · **{res['protected']}** protected (reading progress) · "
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
    for fg in file_groups:
        pf = fg["primary_file"]
        L.append(
            f"\n- **PRIMARY FILE** book `{fg['book_id']}` {fg['title']!r} "
            f"file `{pf['file_id']}` ({pf['format']}, {pf['kb']} KB)"
        )
        for rf in fg["redundant_files"]:
            L.append(
                f"  - {'DELETED' if res['apply'] else 'drop'} file `{rf['file_id']}` "
                f"{rf['file_name']!r} ({rf['format']}, {rf['kb']} KB)"
            )
    if res["errors"]:
        L.append("\n## Errors")
        L += [f"- {e}" for e in res["errors"]]
    return "\n".join(L) + "\n"
