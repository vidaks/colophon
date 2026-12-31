"""Read-only EPUB inspection: ISBNs, title, author, copyright page, opening pages and language."""
import os
import re
import zipfile
from html import unescape

from . import languages

# Keywords that mark a colophon / copyright page (front- or back-matter).
_COLO = re.compile(r'(?i)\b(isbn|all rights reserved|first published|copyright|©|'
                   r'published by|a cip|library of congress|e-?book|edition)\b')
_TEXT_ISBN = re.compile(r'(?i)\bisbn(?:\s*-?\s*(?:13|10))?[:\s#]*([0-9][0-9\s-]{8,17}[0-9Xx])\b')
_MAX_COLOPHON = 4000
_FRONT_BACK = 6              # how many leading/trailing spine items count as matter
_MAX_PROSE_CHARS = 14000
_MAX_OPENING = 6000


def _strip(html):
    html = re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', ' ', html)
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html)).strip()


def _isbn10_ok(s):
    if len(s) != 10:
        return False
    try:
        total = sum((10 - i) * (10 if c in "Xx" else int(c)) for i, c in enumerate(s))
    except ValueError:
        return False
    return total % 11 == 0


def _isbn13_ok(s):
    if len(s) != 13 or not s.isdigit() or s[:3] not in ("978", "979"):
        return False
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s[:12]))
    return (10 - (total % 10)) % 10 == int(s[12])


def _isbns_from_text(text):
    """Checksum-validated ISBN-13/10 printed in copyright/colophon prose."""
    out = []
    for raw in _TEXT_ISBN.findall(text or ""):
        d = re.sub(r'[^0-9Xx]', '', raw)
        if _isbn13_ok(d):
            out.append(d)
        elif _isbn10_ok(d):
            out.append(d.upper())
    return list(dict.fromkeys(out))


def _isbns(opf):
    """Normalized ISBNs from every `dc:identifier`, in document order. A 10-digit value counts
    only when the element says ISBN or the checksum is right: other ids are digit runs too."""
    out = []
    for raw in re.findall(r'(?is)<dc:identifier[^>]*>(.*?)</dc:identifier>', opf):
        txt = _strip(raw)
        d = re.sub(r'[^0-9Xx]', '', txt)
        if len(d) == 13 and d.isdigit() and d[:3] in ("978", "979"):
            out.append(d)
        elif len(d) == 10 and ("isbn" in txt.lower() or _isbn10_ok(d)):
            out.append(d.upper())
    return list(dict.fromkeys(out))


def _dc(opf, tag):
    m = re.search(rf'(?is)<dc:{tag}[^>]*>(.*?)</dc:{tag}>', opf)
    return _strip(m.group(1)) if m else None


def _open(path):
    """(zip file, OPF path, OPF text). Raises when the file is not a readable EPUB."""
    z = zipfile.ZipFile(path)
    container = z.read('META-INF/container.xml').decode('utf-8', 'replace')
    opf_path = re.search(r'full-path="([^"]+)"', container).group(1)
    return z, opf_path, z.read(opf_path).decode('utf-8', 'replace')


def plain(text):
    """The words of a text or HTML value, to compare a file's value with a server's."""
    return re.sub(r'\W+', ' ', _strip(unescape(unescape(str(text))))).strip().casefold()


def details(path):
    """The OPF values that a server also stores: {snapshot column: {plain(value), ...}}. Empty
    when there is no readable file."""
    try:
        opf = _open(path)[2]
    except Exception:
        return {}

    def values(tag, part=lambda text: text):
        found = re.findall(rf'(?is)<dc:{tag}\b[^>]*>(.*?)</dc:{tag}>', opf)
        return {plain(part(text.strip())) for text in found} - {""}

    return {
        "description": values("description"),
        "publisher": values("publisher"),
        "published_date": values("date", lambda text: text[:10]),
        "language": values("language"),
        # Calibre can write the scheme before the value, as in `amazon:B00BUYGSNS`.
        "asin": values("identifier", lambda text: text.rsplit(":", 1)[-1]),
        "categories": values("subject"),
    }


def inspect(path):
    """Return the file's signals as a dict, or None when its container, OPF or a page is corrupt.

    `colophon_text` is "" when no page looks like a copyright page."""
    try:
        z, opf_path, opf = _open(path)
    except Exception:
        return None

    opf_dir = os.path.dirname(opf_path)
    manifest = {}
    for item in re.findall(r'(?is)<item\b[^>]*>', opf):
        mid, href = re.search(r'id="([^"]+)"', item), re.search(r'href="([^"]+)"', item)
        if mid and href:
            manifest[mid.group(1)] = href.group(1)
    spine = re.findall(r'(?is)<itemref\b[^>]*idref="([^"]+)"', opf)

    pages = []
    for idref in spine:
        href = manifest.get(idref)
        if not href:
            continue
        zp = href.split('#')[0]
        zp = (opf_dir + '/' + zp).lstrip('/') if opf_dir else zp
        try:
            pages.append(_strip(z.read(zp).decode('utf-8', 'replace')))
        except KeyError:
            continue
        except Exception:  # the pages that are left could identify another book
            return None

    best_text, best_score, best_hits = "", -1, 0
    n = len(pages)
    for i, t in enumerate(pages):
        if not t:
            continue
        hits = len(_COLO.findall(t[:3000]))
        score = hits + (2 if (i < _FRONT_BACK or i >= n - _FRONT_BACK) else 0) + (1 if len(t) < 4000 else 0)
        if score > best_score:
            best_text, best_score, best_hits = t, score, hits
    colophon_text = best_text[:_MAX_COLOPHON] if best_hits else ""
    colophon_isbns = _isbns_from_text(colophon_text)

    prose_chunks = []
    prose_len = 0
    for t in pages:
        if len(t) > 600:
            prose_chunks.append(t[:4000])
            prose_len += min(len(t), 4000)
            if prose_len >= _MAX_PROSE_CHARS:
                break
    prose_lang, _ = languages.detect_prose_language(" ".join(prose_chunks))

    return {
        "opf_isbns": _isbns(opf),
        "colophon_isbns": colophon_isbns,
        "colophon_text": colophon_text,
        "opening_text": "\n\n".join(t for t in pages[:_FRONT_BACK] if t)[:_MAX_OPENING],
        "opf_title": _dc(opf, "title"),
        "opf_author": _dc(opf, "creator"),
        "opf_language": _dc(opf, "language"),
        "prose_language": prose_lang,
        "publisher": _dc(opf, "publisher"),
        "year": (_dc(opf, "date") or "")[:4] or None,
    }
