"""Content safety & permanent blocklist filter for AniGuide Shorts, RSS, and website."""

import html
import json
import os
import re
import unicodedata

BLOCKLIST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blocklist.json")

_FALLBACK_BLOCKED_IDS = {100557}
_FALLBACK_BLOCKED_TITLES = {
    "one room of happiness",
    "sachi iro no one room",
}

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")

# Exclude non-person abuse idioms before checking for minor abuse.
_BENIGN_ABUSE_IDIOM_RE = re.compile(
    r"\b(?:abuse\s+of\s+(?:power|authority|magic|trust)|"
    r"abusing\s+(?:his|her|their|its)\s+(?:power|powers|authority|ability|abilities|system)|"
    r"(?:drug|substance|alcohol)\s+abuse)\b",
    re.IGNORECASE,
)

_MINOR_RE = re.compile(
    r"\b(?:"
    r"minor|minors|child|children|kid|kids|underage|"
    r"little\s+girl|little\s+boy|young\s+girl|young\s+boy|"
    r"schoolgirl|schoolboy|school\s+girl|school\s+boy|"
    r"middle[- ]school(?:er)?|junior[- ]high(?:er)?|"
    r"elementary[- ]school(?:er)?|grade[- ]school(?:er)?|"
    r"teenager|teenage\s+(?:girl|boy)|"
    r"(?:[4-9]|1[0-7])[- ]year[- ]old|"
    r"(?:girl|boy)\s+aged\s+(?:[4-9]|1[0-7])"
    r")\b",
    re.IGNORECASE,
)

_ABDUCT_RE = re.compile(
    r"\b(?:"
    r"abduct(?:s|ed|ing|ion)?|"
    r"kidnap(?:s|ped|ping|per|pers)?|"
    r"captive|held\s+captive|taken\s+captive|"
    r"locks?\s+(?:her|him|them)\s+(?:up|away)|"
    r"stockholm\s+syndrome|"
    r"traffick(?:ed|ing)"
    r")\b",
    re.IGNORECASE,
)

_ABUSE_RE = re.compile(
    r"\b(?:"
    r"abus(?:e|ed|es|ing|ive)|"
    r"domestic\s+violence|"
    r"(?:physical|sexual|emotional|child)\s+abuse|"
    r"maltreat(?:ed|ment)?|"
    r"molest(?:s|ed|ing|ation)?|"
    r"sexually\s+assault(?:s|ed|ing)?|"
    r"groom(?:s|ed|ing)"
    r")\b",
    re.IGNORECASE,
)

_ADULT_PARTNER_RE = re.compile(
    r"\b(?:"
    r"adult|adults|grown\s+man|grown\s+woman|older\s+man|older\s+woman|"
    r"teacher|professor|sensei|uncle|stepfather|stepdad|stepbrother|"
    r"kidnapper|captor|stalker|middle[- ]aged|salaryman|office\s+worker|"
    r"(?:2[0-9]|3[0-9]|4[0-9]|5[0-9])[- ]year[- ]old"
    r")\b",
    re.IGNORECASE,
)

_ROMANCE_RE = re.compile(
    r"\b(?:"
    r"romanc(?:e|es|ing|tic)|"
    r"falls?\s+in\s+love|in\s+love\s+with|"
    r"marry|marries|marriage|wedding|get\s+married|"
    r"dating|dates|lovers?|engaged|engagement|affair|"
    r"seduce(?:s|d|ing)?|groom(?:s|ed|ing)|"
    r"confess(?:es|ed)?\s+(?:his|her)\s+love|"
    r"live\s+together\s+as\s+(?:a\s+)?couple|"
    r"promise\s+to\s+marry"
    r")\b",
    re.IGNORECASE,
)

_EXPLICIT_MINOR_ROMANCE_RE = re.compile(
    r"\b(?:"
    r"pedophil(?:e|ia)|lolicon|shotacon|child\s+bride|"
    r"underage\s+(?:romance|relationship|lover|marriage)|"
    r"marries\s+a\s+(?:child|minor|little\s+girl|(?:[4-9]|1[0-5])[- ]year[- ]old)"
    r")\b",
    re.IGNORECASE,
)

_UNSAFE_TAGS = {
    "lolicon",
    "shotacon",
    "pedophilia",
    "child abuse",
    "grooming",
    "child abduction",
}


def normalize_filter_title(title):
    """Normalize a title for blocklist matching."""
    s = unicodedata.normalize("NFKC", str(title or "")).lower().strip()
    s = _NON_ALNUM_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def load_blocklist(path=BLOCKLIST_FILE):
    """Load permanent blocklist IDs and normalized titles from blocklist.json."""
    ids = set(_FALLBACK_BLOCKED_IDS)
    titles = set(_FALLBACK_BLOCKED_TITLES)
    try:
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for raw_id in data.get("anilist_ids") or []:
                    try:
                        ids.add(int(raw_id))
                    except Exception:
                        pass
                for raw_title in data.get("titles") or []:
                    norm = normalize_filter_title(raw_title)
                    if norm:
                        titles.add(norm)
    except Exception as err:
        print(f"[Blocklist] Warning reading {path}: {err}")
    return {"ids": ids, "titles": titles}


def _collect_media_titles(media, extra_title=None):
    titles = []
    if extra_title:
        titles.append(extra_title)
    if not isinstance(media, dict):
        return titles
    t_obj = media.get("title")
    if isinstance(t_obj, dict):
        for k in ("english", "romaji", "native"):
            if t_obj.get(k):
                titles.append(t_obj[k])
    elif isinstance(t_obj, str) and t_obj:
        titles.append(t_obj)
    for k in ("canonical_titles", "synonyms"):
        vals = media.get(k) or []
        if isinstance(vals, list):
            titles.extend(str(v) for v in vals if v)
    return titles


def is_blocklisted_media(media_or_id, title=None, blocklist=None):
    """Return (True, reason) if AniList ID or title matches blocklist.json."""
    bl = blocklist if isinstance(blocklist, dict) else load_blocklist()
    b_ids = bl.get("ids") or set()
    b_titles = bl.get("titles") or set()

    candidate_ids = []
    if isinstance(media_or_id, dict):
        for key in ("anilist_id", "id"):
            val = media_or_id.get(key)
            if val is not None:
                candidate_ids.append(val)
    elif media_or_id is not None:
        candidate_ids.append(media_or_id)

    for cid in candidate_ids:
        try:
            if int(cid) in b_ids:
                return True, f"blocklist:id={int(cid)}"
        except Exception:
            pass

    for raw_t in _collect_media_titles(media_or_id, extra_title=title):
        norm = normalize_filter_title(raw_t)
        if norm and norm in b_titles:
            return True, f"blocklist:title={norm}"

    return False, ""


def _clean_story_text(media):
    parts = []
    if isinstance(media, dict):
        parts.extend(_collect_media_titles(media))
        for key in ("description", "synopsis", "summary", "hook", "spoken_hook"):
            val = media.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
    raw = html.unescape(" ".join(parts))
    raw = _HTML_TAG_RE.sub(" ", raw)
    return re.sub(r"\s+", " ", raw).strip()


def _cooccurs_in_window(text, pat_a, pat_b, max_chars=140):
    """True when pat_a and pat_b appear in the same sentence or within max_chars."""
    for sent in _SENTENCE_SPLIT_RE.split(text):
        if pat_a.search(sent) and pat_b.search(sent):
            return True
    matches_a = [m.span() for m in pat_a.finditer(text)]
    matches_b = [m.span() for m in pat_b.finditer(text)]
    for sa, ea in matches_a:
        for sb, eb in matches_b:
            dist = max(0, max(sa, sb) - min(ea, eb))
            if dist <= max_chars:
                return True
    return False


def detect_unsafe_minor_content(media):
    """Detect stories involving abducting, abusing, or romancing a minor.

    Returns (is_unsafe: bool, reason: str).
    """
    if not isinstance(media, dict):
        return False, ""

    if media.get("isAdult") is True:
        return True, "safety:isAdult=true"

    genres = {str(g).strip().lower() for g in (media.get("genres") or []) if g}
    raw_tags = media.get("tags") or []
    tag_names = set()
    for t in raw_tags:
        if isinstance(t, dict) and t.get("name"):
            tag_names.add(str(t["name"]).strip().lower())
        elif isinstance(t, str) and t.strip():
            tag_names.add(t.strip().lower())

    for bad_tag in sorted(_UNSAFE_TAGS):
        if bad_tag in tag_names:
            return True, f"safety:unsafe_tag={bad_tag}"

    text = _clean_story_text(media)
    text_no_benign_abuse = _BENIGN_ABUSE_IDIOM_RE.sub(" ", text)

    if "age gap" in tag_names and (
        tag_names & {"kidnapping", "abduction", "stockholm syndrome", "domestic abuse", "abuse"}
        or _MINOR_RE.search(text)
    ):
        return True, "safety:tag_age_gap_minor_risk"

    if "kidnapping" in tag_names and "stockholm syndrome" in tag_names:
        return True, "safety:tag_kidnapping_stockholm"

    if _EXPLICIT_MINOR_ROMANCE_RE.search(text):
        return True, "safety:explicit_minor_romance"

    if _cooccurs_in_window(text, _MINOR_RE, _ABDUCT_RE, max_chars=140):
        return True, "safety:minor_abduction"

    if _cooccurs_in_window(text_no_benign_abuse, _MINOR_RE, _ABUSE_RE, max_chars=140):
        return True, "safety:minor_abuse"

    has_minor = bool(_MINOR_RE.search(text))
    has_adult = bool(_ADULT_PARTNER_RE.search(text))
    has_romance = bool(_ROMANCE_RE.search(text))
    if has_minor and has_adult and has_romance and _cooccurs_in_window(text, _MINOR_RE, _ROMANCE_RE, max_chars=160):
        return True, "safety:minor_adult_romance"

    if "romance" in genres and has_minor and (
        has_adult or _ABDUCT_RE.search(text)
    ):
        return True, "safety:romance_genre_minor_risk"

    return False, ""


def check_media_allowed(media_or_id, title=None, blocklist=None):
    """Combined gate: blocklist.json + minor-safety story filter.

    Returns (allowed: bool, reason: str).
    """
    blocked, reason = is_blocklisted_media(media_or_id, title=title, blocklist=blocklist)
    if blocked:
        return False, reason
    if isinstance(media_or_id, dict):
        unsafe, safety_reason = detect_unsafe_minor_content(media_or_id)
        if unsafe:
            return False, safety_reason
    return True, ""
