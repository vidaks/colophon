"""Allowed-language parsing and body-prose language detection (stdlib only)."""
import os
import re

_ALIAS = {
    "eng": "en",
    "nb": "no",
    "nn": "no",
    "nob": "no",
    "nno": "no",
    "nor": "no",
    "fil": "tl",
    "tgl": "tl",
    "vis": "ceb",
    "war": "ceb",
    "hil": "ceb",
    "bik": "ceb",
}

_PRIMARY_STOPWORDS = {
    "en": {"the", "and", "that", "with", "from", "have", "this", "they", "were", "said", "what", "when", "into", "their"},
    "no": {"og", "det", "som", "ikke", "han", "hun", "med", "for", "var", "til", "jeg", "har", "den", "på"},
    "tl": {"ang", "mga", "sa", "ng", "na", "ay", "ko", "mo", "siya", "ito", "hindi", "para", "nang", "kung"},
    "ceb": {"ang", "mga", "sa", "ug", "nga", "kini", "siya", "ako", "dili", "aron", "niya", "unsa", "kay", "wala"},
}

_FOREIGN_STOPWORDS = {
    "fr": {"les", "des", "une", "dans", "pour", "avec", "est", "que", "qui", "pas", "sur", "vous", "nous", "mais"},
    "de": {"der", "die", "das", "und", "nicht", "ich", "sie", "ein", "eine", "mit", "auf", "den", "dem", "sich"},
    "es": {"los", "las", "una", "con", "por", "para", "que", "como", "pero", "del", "esta", "todo", "entre", "cuando"},
    "it": {"che", "non", "per", "una", "con", "della", "sono", "come", "nel", "gli", "dalla", "anche", "questo", "tutto"},
    "pt": {"que", "não", "para", "uma", "com", "por", "mais", "como", "dos", "das", "mas", "pelo", "isso", "muito"},
    "nl": {"het", "een", "van", "dat", "niet", "met", "voor", "zijn", "aan", "maar", "haar", "ook", "nog", "werd"},
    "pl": {"nie", "się", "jest", "jak", "ale", "tylko", "przez", "jako", "jego", "jej", "był", "była", "które", "który"},
    "sv": {"och", "att", "det", "som", "inte", "för", "med", "var", "han", "hon", "till", "jag", "den", "från"},
    "fi": {"oli", "hän", "että", "mutta", "kun", "niin", "sen", "olla", "vain", "kuin", "ovat", "tämä", "sitä", "myös"},
    "cs": {"jsem", "jsou", "jako", "ale", "jen", "když", "byl", "byla", "nebo", "jeho", "její", "který", "která", "však"},
    "ro": {"care", "este", "pentru", "sunt", "mai", "fost", "sau", "dar", "când", "după", "într", "fără", "către", "acest"},
}

NON_LATIN = "non-latin"
_NON_LATIN_CODES = {"ar", "be", "bg", "el", "fa", "ja", "ko", "mk", "ru", "sr", "uk", "ur", "zh"}
_NON_LATIN = re.compile(r"[\u0400-\u04FF\u0600-\u06FF\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF\u0370-\u03FF]")
_WORD = re.compile(r"[a-zA-Z\u00C0-\u024F]+")


def normalize_code(code):
    """Canonical short language code, or '' when blank."""
    if not code:
        return ""
    base = re.split(r"[-_]", str(code).strip().lower())[0]
    return _ALIAS.get(base, base)


def allowed_languages(env_value=None):
    """Set of normalized allowed codes from COLOPHON_ALLOWED_LANGUAGES, or empty set when unset."""
    raw = os.environ.get("COLOPHON_ALLOWED_LANGUAGES", "") if env_value is None else env_value
    if not raw or not raw.strip():
        return set()
    return {normalize_code(part) for part in raw.split(",") if normalize_code(part)}


def edition_languages(env_value=None):
    """Languages a Hardcover edition may have for its ISBN to be used (defaults to English)."""
    return allowed_languages(env_value) or {"en"}


def prose_allowed(detected, allowed):
    """False only when the detected prose language rules out every allowed language.

    `detected` comes from detect_prose_language, which cannot name a language it does not
    know. When such a language is allowed, nothing is ruled out."""
    if not allowed or not detected:
        return True
    reported = {"no" if code == "da" else code for code in allowed}
    if reported - set(_PRIMARY_STOPWORDS) - set(_FOREIGN_STOPWORDS) - _NON_LATIN_CODES:
        return True
    if detected == NON_LATIN:
        return bool(allowed & _NON_LATIN_CODES)
    return detected in reported


def detect_prose_language(text):
    """Detect language from body prose (>= 250 words), avoiding unreliable OPF tags.

    Returns (lang_code, confidence) when decisive, else (None, 0.0). Text in a non-Latin
    script returns NON_LATIN. Danish is reported as "no": the stopwords are nearly the
    same, and older Norwegian prose is spelled as Danish.
    """
    if not text:
        return None, 0.0
    non_space = re.sub(r"\s+", "", text)
    if len(non_space) >= 600:
        non_latin = len(_NON_LATIN.findall(non_space)) / len(non_space)
        if non_latin >= 0.25:
            return NON_LATIN, round(min(0.99, non_latin), 2)

    words = _WORD.findall(text.lower())
    if len(words) < 250:
        return None, 0.0

    def best(stopwords):
        return max(((lang, sum(w in sw for w in words) / len(words)) for lang, sw in stopwords.items()),
                   key=lambda kv: kv[1])

    primary, primary_share = best(_PRIMARY_STOPWORDS)
    foreign, foreign_share = best(_FOREIGN_STOPWORDS)
    # Related languages share stopwords, so a foreign set has to win clearly.
    if foreign_share >= 0.04 and foreign_share >= 1.5 * primary_share:
        return foreign, round(min(0.99, foreign_share * 5.0), 2)
    if primary_share >= 0.025:
        return primary, round(min(0.99, primary_share * 5.0), 2)
    return None, 0.0
