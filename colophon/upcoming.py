"""Track upcoming sequels in owned series and push release-day notifications.

Scans owned series against Hardcover on a 24-hour TTL (capped per run and paced
to respect Hardcover rate limits), records upcoming and recently released
missing sequels in SQLite, and pushes one alert per title on release day.
"""
import datetime
import time

from . import grimmory, hardcover

SCAN_CAP = 10
SCAN_TTL_SECONDS = 24 * 3600
PACE_SECONDS = 2.5
WINDOW_PAST_DAYS = 14
PRUNE_PAST_DAYS = 60


def _owned_series_samples(series_rows):
    """Map each owned series_name to one representative book hcid."""
    samples = {}
    for row in sorted(series_rows, key=lambda r: r["book_id"]):
        name = (row.get("series_name") or "").strip()
        hcid = (row.get("hcid") or "").strip()
        if name and hcid and name not in samples:
            samples[name] = hcid
    return samples


def _eligible_to_notify(row, owned_hcids, today_iso):
    """True when an unnotified missing sequel reached release day after tracking."""
    if row.get("notified_at"):
        return False
    if str(row.get("hcid") or "") in owned_hcids:
        return False
    rdate = row.get("release_date") or ""
    if not rdate or rdate > today_iso:
        return False
    first_seen = row.get("first_seen_date") or today_iso
    return first_seen < rdate or rdate == today_iso


def _format_notification(row):
    pos = row.get("position")
    if pos is not None:
        pos_str = f" #{int(pos)}" if float(pos).is_integer() else f" #{pos:g}"
    else:
        pos_str = ""
    title = f"New sequel released: {row['title']} ({row['series_name']}{pos_str})"
    lines = [
        f"Series: {row['series_name']}{pos_str}",
        f"Title: {row['title']}",
    ]
    if row.get("author"):
        lines.append(f"Author: {row['author']}")
    lines.append(f"Release date: {row['release_date']}")
    lines.append(f"Hardcover ID: {row['hcid']}")
    lines.append(f"https://hardcover.app/books/{row['hcid']}")
    if grimmory.BOOKSTORE_URL:
        lines.append(f"Library: {grimmory.BOOKSTORE_URL.rstrip('/')}")
    return title, "\n".join(lines) + "\n"


def run(store, apply=False, force=False, today=None, pace=PACE_SECONDS,
        limit=SCAN_CAP, notify_fn=None):
    """Scan due series for upcoming sequels and notify on release day."""
    if notify_fn is None:
        from . import maintain
        notify_fn = maintain.push

    today_date = today or datetime.date.today()
    today_iso = today_date.isoformat()
    cutoff_iso = (today_date - datetime.timedelta(days=WINDOW_PAST_DAYS)).isoformat()
    prune_iso = (today_date - datetime.timedelta(days=PRUNE_PAST_DAYS)).isoformat()

    series_rows = grimmory.series_books()
    all_rows = grimmory.all_books()
    owned_hcids = {
        (b.get("hcid") or "").strip()
        for b in all_rows
        if (b.get("hcid") or "").strip()
    }
    samples = _owned_series_samples(series_rows)
    scan_map = store.upcoming_scan_map() if store else {}
    now = time.time()

    due = []
    for sname, hcid in samples.items():
        last = scan_map.get(sname, 0.0)
        if force or (now - last) >= SCAN_TTL_SECONDS:
            due.append((last, sname, hcid))
    due.sort(key=lambda item: (item[0], item[1].lower()))
    batch = due[:max(0, int(limit))]

    discovered = []
    errors = []
    scanned = 0
    for idx, (_last, sname, hcid) in enumerate(batch):
        if idx > 0 and pace > 0:
            time.sleep(pace)
        try:
            _sid, _cname, entries = hardcover.series_upcoming_for_book(hcid, series_name=sname)
            scanned += 1
            for entry in entries:
                if entry["hcid"] in owned_hcids:
                    continue
                if entry["release_date"] < cutoff_iso:
                    continue
                discovered.append(entry)
                if apply and store:
                    store.upcoming_upsert(entry, today_iso)
            if apply and store:
                store.upcoming_scan_mark(sname, time.time())
        except Exception as e:  # noqa: BLE001 — isolate per-series Hardcover errors
            msg = str(e)[:160]
            errors.append(f"{sname}: {msg}")
            low = msg.lower()
            if "429" in low or "rate-limited" in low or "rate limit" in low:
                break

    if apply and store:
        store.upcoming_prune_stale(prune_iso)

    candidates = store.upcoming_due_for_notify(today_iso) if store else []
    if not apply:
        seen_keys = {(c["series_id"], str(c["hcid"])) for c in candidates}
        for e in discovered:
            key = (int(e["series_id"]), str(e["hcid"]))
            if key not in seen_keys and e["release_date"] <= today_iso:
                candidates.append({
                    **e,
                    "first_seen_date": today_iso,
                    "notified_at": None,
                })

    notified = []
    would_notify = []
    for row in candidates:
        if not _eligible_to_notify(row, owned_hcids, today_iso):
            continue
        if not apply:
            would_notify.append(row)
            continue
        title, body = _format_notification(row)
        ok, detail = notify_fn(title, body)
        if ok:
            if store:
                store.upcoming_mark_notified(row["series_id"], row["hcid"])
            notified.append(row)
        else:
            errors.append(f"notify {row['title']}: {detail}")

    tracked_rows = store.upcoming_all() if store else discovered
    future_rows = [
        r for r in tracked_rows
        if r.get("release_date", "") > today_iso and str(r.get("hcid") or "") not in owned_hcids
    ]
    return {
        "apply": apply,
        "today": today_iso,
        "total_series": len(samples),
        "due": len(due),
        "scanned": scanned,
        "discovered": len(discovered),
        "tracked": len(future_rows),
        "upcoming": future_rows,
        "notified": notified,
        "would_notify": would_notify,
        "errors": errors,
    }


def render(res):
    mode = "" if res["apply"] else " (dry-run)"
    lines = [
        f"# Colophon upcoming sequels — {res['today']}{mode}",
        (
            f"\n**{res['scanned']}**/{res['due']} due series scanned "
            f"({res['total_series']} total) · **{res['tracked']}** upcoming tracked · "
            f"**{len(res['notified'])}** notified · "
            f"**{len(res['would_notify'])}** ready to notify · "
            f"**{len(res['errors'])}** errors."
        ),
    ]
    if res["notified"]:
        lines.append("\n## Notified")
        for r in res["notified"]:
            lines.append(f"- `{r['release_date']}` {r['series_name']} — {r['title']} (hcid {r['hcid']})")
    if res["would_notify"]:
        lines.append("\n## Ready to notify")
        for r in res["would_notify"]:
            lines.append(f"- `{r['release_date']}` {r['series_name']} — {r['title']} (hcid {r['hcid']})")
    if res["upcoming"]:
        lines.append("\n## Upcoming")
        for r in res["upcoming"][:30]:
            pos = f" #{r['position']:g}" if r.get("position") is not None else ""
            lines.append(f"- `{r['release_date']}` {r['series_name']}{pos} — {r['title']} (hcid {r['hcid']})")
    if res["errors"]:
        lines.append("\n## Errors")
        lines.extend(f"- {e}" for e in res["errors"])
    return "\n".join(lines) + "\n"
