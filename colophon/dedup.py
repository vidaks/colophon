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
from itertools import combinations

from . import grimmory, languages, matcher
from .heal import assert_preconditions

_FORMAT_RANK = {"epub": 5, "cbz": 4, "cbr": 4, "pdf": 3, "azw3": 2, "mobi": 1}
_TRAILING_NOISE = re.compile(r"(?:\s*[\(\[][^\)\]]*[\)\]])+\s*$")
# Servers truncate long file names, so a bracket can end at the " - " before the author.
_BRACKETED = re.compile(r"[\(\[].*?(?:[\)\]]|\s-\s|$)")
_VOLUME = re.compile(
    r"(?i)(?:\b(?:vol(?:ume)?|books?|part|episode|issue|tome|bok|bind|del)\b\.?\s*#?\s*|#\s*)"
    r"(\d+(?:\.\d+)?|(?:one|two|three|four|five|six|seven|eight|nine|ten|[ivx]+)\b)")
_WORDS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
_ROMAN = {"i": 1, "v": 5, "x": 10}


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


def _number(token):
    token = token.lower()
    if token[0].isdigit():
        return float(token)
    if token in _WORDS:
        return float(_WORDS.index(token) + 1)
    values = [_ROMAN[c] for c in token]
    return float(sum(-v if v < max(values[i:]) else v for i, v in enumerate(values)))


def _volumes(text):
    """Volume numbers a title states ("Volume 2", "Part II", "#3")."""
    return {_number(m) for m in _VOLUME.findall(text or "")}


def _numbers(text):
    """Every number in the text that is not a year, plus its volume numbers."""
    digits = {float(d) for d in re.findall(r"\d+(?:\.\d+)?", text or "")}
    return {n for n in digits if not 1900 <= n < 2100} | _volumes(text)


def _bracket_text(title):
    """The trailing bracketed part that _clean_title_key drops."""
    m = _TRAILING_NOISE.search((title or "").strip())
    return m.group(0) if m else ""


def _series_number(book):
    raw = (book.get("series_number") or "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return raw


def conflict(a, b):
    """Why two records that share a title may be different books, or None."""
    la, lb = (languages.normalize_code(x.get("language")) for x in (a, b))
    if la and lb and la != lb:
        return f"language {la} vs {lb}"
    ta, tb = a.get("title") or "", b.get("title") or ""
    if bool(matcher._COLLECTION.search(ta)) != bool(matcher._COLLECTION.search(tb)):
        return "only one is a collection"
    na, nb = _series_number(a), _series_number(b)
    sa, sb = matcher._norm(a.get("series_name")), matcher._norm(b.get("series_name"))
    if na is not None and nb is not None and na != nb and (sa == sb or not sa or not sb):
        return f"series number {na} vs {nb}"
    xa, xb = _bracket_text(ta), _bracket_text(tb)
    if matcher._norm(xa) != matcher._norm(xb) and ((xa and xb) or not _numbers(xa or xb)):
        return "bracketed text in title differs"
    va = _volumes(f"{ta} {a.get('subtitle') or ''}") | _numbers(xa)
    vb = _volumes(f"{tb} {b.get('subtitle') or ''}") | _numbers(xb)
    if va != vb:
        # One title may leave the volume out, but then its series number has to state it.
        if (va and vb) or (nb if va else na) not in (va or vb):
            return "volume number differs"
    return None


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
    """Return duplicate groups as dicts with `keep`, `losers`, `protected`, `held`, and `reason`.

    A group whose members conflict with each other is held whole: `held` lists every member
    but `keep`, and `losers` is empty."""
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
        for a, b in combinations(bucket, 2):
            if not conflict(a, b):
                union(a["book_id"], b["book_id"], "same-title-author")

    for bucket in by_hcid.values():
        for a, b in combinations(bucket, 2):
            if matcher._title_match_strict(a.get("title"), b.get("title")) and not conflict(a, b):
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
        losers, protected, held = [], [], []
        # Two conflicting books can each match a third one that states no volume.
        clash = next(filter(None, (conflict(a, b) for a, b in combinations(members, 2))), None)
        for m in ordered[1:]:
            if clash:
                held.append(m)
            elif m.get("has_progress") or m.get("on_shelf"):
                protected.append(m)
            else:
                losers.append(m)
        groups.append({
            "keep": keep,
            "losers": losers,
            "protected": protected,
            "held": held,
            "reason": clash or reasons.get(root, "same-title-author"),
        })
    groups.sort(key=lambda g: (matcher._norm(g["keep"].get("title")), g["keep"]["book_id"]))
    return groups


def _names_only(file_name, title, authors):
    """Whether a file name says nothing beyond the title, the authors and bracketed text."""
    key = _clean_title_key(title)
    name = f" {matcher._norm(_BRACKETED.sub(' ', file_name))} "
    if not key or f" {key} " not in name:
        return False
    rest = name.replace(f" {key} ", " ", 1).split()
    return set(rest) <= set(matcher._norm(authors).split())


def _same_content(row, primary, other):
    """Whether two files of one record look like the same book, judged by name: both name
    only that book, and both state the same numbers. A record can also hold several parts."""
    names = [os.path.splitext(f.get("file_name") or "")[0] for f in (primary, other)]
    if not all(_names_only(n, row.get("title"), row.get("authors")) for n in names):
        return False
    collections = {bool(matcher._COLLECTION.search(n)) for n in names}
    return len(collections) == 1 and _numbers(names[0]) == _numbers(names[1])


def find_redundant_files(multifile_rows, get_primary_id_fn):
    """Find non-primary book_file rows that hold the same book as the primary in a lower
    format or a smaller file. A file that cannot be shown to be redundant is kept."""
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
        redundant, kept = [], []
        for f in files:
            if f["file_id"] == primary_id:
                continue
            f_rank = _FORMAT_RANK.get(f.get("format") or "", 0)
            f_kb = int(f.get("kb") or 0)
            inferior = f_rank < p_rank or (f_rank == p_rank and f_kb <= p_kb)
            if (f_rank and inferior and not f.get("has_progress")
                    and _same_content(row, primary, f)):
                redundant.append(f)
            else:
                kept.append(f)
        if redundant:
            groups.append({
                "book_id": bid,
                "title": row.get("title") or "",
                "primary_file": primary,
                "redundant_files": redundant,
                "kept": kept,
            })
    groups.sort(key=lambda g: g["book_id"])
    return groups


def allow_delete_enabled():
    return os.environ.get("COLOPHON_ALLOW_DELETE") == "1"


def maintain_enabled():
    """Whether `maintain --apply` may prune. COLOPHON_ALLOW_DELETE alone is not enough: the
    acquisition gate sets it to delete rejected downloads."""
    return allow_delete_enabled() and os.environ.get("COLOPHON_MAINTAIN_DEDUP") == "1"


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
                left = g.delete_books(loser_ids) or []
                if left:
                    errors.append(f"keep={keep['book_id']} deleted={loser_ids}: the server could "
                                  f"not delete the files of {left}")
                for m in grp["losers"]:
                    bid = m["book_id"]
                    deleted_book_ids.add(bid)
                    deleted.append({"book_id": bid, "title": m.get("title"),
                                    "kept_book_id": keep["book_id"], "reason": grp["reason"]})
                    if store:
                        store.record(run_id, bid, "dedup-delete", dry_run=False, ok=True,
                                     error="file left on disk" if bid in left else None,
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
         f"**{len(deleted_files)}** files deleted · **{res['protected']}** protected (reading data or shelf) · "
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
            L.append(f"  - protected `{m['book_id']}` {m['title']!r} ({m_fmt}, {m['kb']} KB, reading data or shelf)")
        for m in grp.get("held", []):
            m_fmt = "/".join(m.get("formats") or ["?"])
            L.append(f"  - held `{m['book_id']}` {m['title']!r} ({m_fmt}, {m['kb']} KB)")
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
