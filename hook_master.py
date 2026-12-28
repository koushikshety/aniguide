"""Zero-cost deterministic Hook Master system for AniGuide Shorts."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_RULES_PATH = ROOT_DIR / "hook_rules.json"
DEFAULT_HISTORY_PATH = ROOT_DIR / "hook_history.json"

_TENSION_REVERSAL_TERMS = frozenset({
    "actually",
    "banished",
    "before",
    "betray",
    "betrayed",
    "betrays",
    "break",
    "breaks",
    "broken",
    "but",
    "cost",
    "costs",
    "cursed",
    "dead",
    "death",
    "died",
    "dies",
    "erase",
    "erased",
    "except",
    "exiled",
    "fake",
    "fatal",
    "forbidden",
    "hidden",
    "hides",
    "however",
    "impossible",
    "instead",
    "kill",
    "killed",
    "kills",
    "lie",
    "lied",
    "lies",
    "lying",
    "never",
    "only",
    "price",
    "real",
    "secret",
    "secretly",
    "shatter",
    "shattered",
    "stolen",
    "steals",
    "strongest",
    "taboo",
    "though",
    "trap",
    "trapped",
    "truth",
    "until",
    "weakest",
    "without",
    "worth",
    "wrong",
    "yet",
})


_THEATER_WAIT_RE = re.compile(
    r"\b(?:in\s+)?theaters?\s+or\s+(?:wait|streaming)\b|\btheater\s+or\s+wait\b|\bwait\s+for\s+streaming\b",
    re.IGNORECASE,
)


def _strip_tags(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>|\[[^\]]+\]", " ", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _tokenize_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", str(text or "").lower())


def _opening_stem(text: str, n: int = 3) -> tuple[str, ...]:
    tokens = _tokenize_words(text)
    return tuple(tokens[:n]) if len(tokens) >= n else ()


def category_from_media_label(media_label: str) -> str:
    """Map media_label ('DONGHUA' vs 'ANIME') to Hook Master category."""
    return "cn_donghua" if str(media_label or "").strip().upper() == "DONGHUA" else "jp_anime"


def load_hook_rules(path: str | Path | None = None) -> dict[str, Any]:
    """Load hook_rules.json from disk."""
    p = Path(path if path is not None else DEFAULT_RULES_PATH)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_iso_dt(raw: Any) -> datetime | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def prune_hook_history(
    entries: list[dict[str, Any]],
    now: datetime | None = None,
    max_days: int = 30,
    max_entries: int = 60,
) -> list[dict[str, Any]]:
    """Keep rolling max_days window and cap at last max_entries."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = ref_now - timedelta(days=max_days)
    kept: list[dict[str, Any]] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        dt = _parse_iso_dt(entry.get("timestamp") or entry.get("created_at"))
        if dt is not None and dt < cutoff:
            continue
        kept.append(dict(entry))
    if max_entries > 0 and len(kept) > max_entries:
        kept = kept[-max_entries:]
    return kept


def load_hook_history(
    path: str | Path | None = None,
    now: datetime | None = None,
    max_days: int = 30,
    max_entries: int = 60,
) -> list[dict[str, Any]]:
    """Load and prune rolling 30-day / 60-entry hook history."""
    p = Path(path if path is not None else DEFAULT_HISTORY_PATH)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    entries = raw.get("entries", []) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []
    return prune_hook_history(entries, now=now, max_days=max_days, max_entries=max_entries)


def save_hook_history(
    history: list[dict[str, Any]],
    path: str | Path | None = None,
    now: datetime | None = None,
    max_days: int = 30,
    max_entries: int = 60,
) -> list[dict[str, Any]]:
    """Prune and persist hook history to disk."""
    pruned = prune_hook_history(history, now=now, max_days=max_days, max_entries=max_entries)
    p = Path(path if path is not None else DEFAULT_HISTORY_PATH)
    p.write_text(json.dumps(pruned, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return pruned


def record_hook_history(
    topic: str,
    category: str,
    archetype_id: str,
    spoken_hook: str,
    path: str | Path | None = None,
    now: datetime | None = None,
    max_days: int = 30,
    max_entries: int = 60,
) -> list[dict[str, Any]]:
    """Append a validated & fact-checked hook to hook_history.json."""
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    eff_path = path if path is not None else DEFAULT_HISTORY_PATH
    history = load_hook_history(path=eff_path, now=ref_now, max_days=max_days, max_entries=max_entries)
    history.append({
        "topic": str(topic or "").strip(),
        "category": str(category or "").strip(),
        "archetype_id": str(archetype_id or "").strip(),
        "spoken_hook": _strip_tags(spoken_hook),
        "timestamp": ref_now.isoformat(),
    })
    return save_hook_history(history, path=eff_path, now=ref_now, max_days=max_days, max_entries=max_entries)


def _extract_archetype_ids(rules: dict[str, Any], category: str) -> list[str]:
    arch_map = (rules or {}).get("archetypes") or {}
    raw_list = arch_map.get(category) or []
    ids: list[str] = []
    for item in raw_list:
        if isinstance(item, dict):
            aid = str(item.get("id") or "").strip()
        else:
            aid = str(item or "").strip()
        if aid and aid not in ids:
            ids.append(aid)
    return ids


def pick_allowed_archetypes(
    rules: dict[str, Any],
    history: list[dict[str, Any]] | None,
    category: str,
) -> list[str]:
    """Return allowed archetype IDs for category, excluding those used in the last 2 entries."""
    all_ids = _extract_archetype_ids(rules, category)
    if not all_ids:
        return []
    exclude_n = int(((rules or {}).get("history") or {}).get("exclude_last_archetypes", 2))
    cat_entries = [
        e for e in (history or [])
        if isinstance(e, dict) and (not e.get("category") or str(e.get("category")).strip() == category)
    ]
    recent_ids = {
        str(e.get("archetype_id") or "").strip()
        for e in cat_entries[-exclude_n:]
        if str(e.get("archetype_id") or "").strip()
    }
    allowed = [aid for aid in all_ids if aid not in recent_ids]
    return allowed if allowed else all_ids


def parse_candidates(raw_candidates: Any, default_archetype: str = "") -> list[dict[str, Any]]:
    """Parse up to 5 structured Hook Master candidates with normalized fields."""
    if isinstance(raw_candidates, str):
        try:
            raw_candidates = json.loads(raw_candidates)
        except Exception:
            return []
    if isinstance(raw_candidates, dict):
        raw_candidates = raw_candidates.get("hook_master_candidates") or raw_candidates.get("candidates") or []
    if not isinstance(raw_candidates, list):
        return []

    parsed: list[dict[str, Any]] = []
    for item in raw_candidates[:5]:
        if not isinstance(item, dict):
            continue
        parsed.append({
            "archetype_id": str(item.get("archetype_id") or default_archetype).strip(),
            "spoken_hook": _strip_tags(str(item.get("spoken_hook") or "")),
            "screen_text": _strip_tags(str(item.get("screen_text") or "")),
            "entity_named": _strip_tags(str(item.get("entity_named") or "")),
            "source_line": _strip_tags(str(item.get("source_line") or "")),
        })
    return parsed


_METADATA_LINE_RE = re.compile(
    r"^\s*(?:title|format|status|genres?|score|episodes?|chapters?|release\s*date|synopsis|note)\s*:",
    re.IGNORECASE,
)


def _norm_match_text(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", str(text or "").lower()).split())


def clean_synopsis_for_hooks(synopsis: str) -> str:
    """Strip trailing editorial notes/source tags when checking synopsis thickness."""
    txt = str(synopsis or "").strip()
    txt = re.sub(r"\bNote:\s*.*$", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
    txt = re.sub(r"\(Source:[^)]+\)\s*$", "", txt, flags=re.IGNORECASE).strip()
    return txt


def is_synopsis_too_thin(synopsis: str, min_chars: int = 50, min_words: int = 9) -> bool:
    """Return True when synopsis lacks enough plot substance for a grounded Hook Master hook."""
    cleaned = clean_synopsis_for_hooks(synopsis)
    if not cleaned or cleaned.upper() == "N/A":
        return True
    words = [w for w in cleaned.split() if w]
    return len(cleaned) < min_chars or len(words) < min_words


def validate_candidate(
    candidate: dict[str, Any],
    rules: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    allowed_archetypes: list[str] | set[str] | tuple[str, ...] | None = None,
    synopsis: str | None = None,
) -> tuple[bool, list[str]]:
    """Zero-cost deterministic gate enforcing archetype, synopsis source_line, word limits, novelty, banned phrases, and TTS punctuation."""
    reasons: list[str] = []
    limits = (rules or {}).get("word_limits") or {}
    spoken_min = int(limits.get("spoken_min", 6))
    spoken_max = int(limits.get("spoken_max", 13))
    screen_min = int(limits.get("screen_min", 2))
    screen_max = int(limits.get("screen_max", 5))

    archetype_id = str((candidate or {}).get("archetype_id") or "").strip()
    spoken_hook = str((candidate or {}).get("spoken_hook") or "").strip()
    screen_text = str((candidate or {}).get("screen_text") or "").strip()
    source_line = str((candidate or {}).get("source_line") or "").strip()

    if allowed_archetypes is not None:
        allowed_set = {str(a).strip() for a in allowed_archetypes if str(a).strip()}
        if not archetype_id or archetype_id not in allowed_set:
            reasons.append(f"archetype_id {archetype_id!r} not in allowed list")
    elif archetype_id and isinstance((rules or {}).get("archetypes"), dict):
        all_known: set[str] = set()
        for cat_id in (rules.get("archetypes") or {}):
            all_known.update(_extract_archetype_ids(rules, cat_id))
        if all_known and archetype_id not in all_known:
            reasons.append(f"archetype_id {archetype_id!r} not in allowed list")

    if not source_line:
        reasons.append("missing source_line")
    else:
        if "..." in source_line or "…" in source_line:
            reasons.append("source_line contains ellipsis '...'")
        if _METADATA_LINE_RE.match(source_line):
            reasons.append("source_line is metadata, not synopsis text")
        if synopsis is not None:
            norm_src = _norm_match_text(source_line)
            norm_syn = _norm_match_text(clean_synopsis_for_hooks(synopsis))
            if not norm_src or len(norm_src.split()) < 2 or len(norm_src) < 8 or norm_src not in norm_syn:
                reasons.append("source_line not found verbatim in synopsis")

    spoken_words = [w for w in spoken_hook.split() if w]
    screen_words = [w for w in screen_text.split() if w]

    if not (spoken_min <= len(spoken_words) <= spoken_max):
        reasons.append(f"spoken_hook word count {len(spoken_words)} outside [{spoken_min}, {spoken_max}]")
    if not (screen_min <= len(screen_words) <= screen_max):
        reasons.append(f"screen_text word count {len(screen_words)} outside [{screen_min}, {screen_max}]")

    # Reject if screen_text copies spoken_hook verbatim (4+ overlapping words)
    spoken_tokens = _tokenize_words(spoken_hook)
    screen_tokens = _tokenize_words(screen_text)
    overlap_counts = Counter(spoken_tokens) & Counter(screen_tokens)
    overlap_total = sum(overlap_counts.values())
    if overlap_total >= 4 or (spoken_hook and screen_text and spoken_hook.lower() == screen_text.lower()):
        reasons.append(f"screen_text overlaps spoken_hook ({overlap_total} words)")

    # Reject banned phrases & theater-or-wait
    low_spoken = spoken_hook.lower()
    low_screen = screen_text.lower()
    if _THEATER_WAIT_RE.search(spoken_hook) or _THEATER_WAIT_RE.search(screen_text):
        reasons.append("contains 'theater or wait' cliché")
    for phrase in (rules or {}).get("banned_phrases") or []:
        p_low = str(phrase or "").strip().lower()
        if p_low and (p_low in low_spoken or p_low in low_screen):
            reasons.append(f"contains banned phrase '{p_low}'")

    # Reject duplicate 3-word opening stems from hook_history.json
    stem = _opening_stem(spoken_hook, 3)
    if stem and history:
        prior_stems = {
            _opening_stem(str(e.get("spoken_hook") or ""), 3)
            for e in history
            if isinstance(e, dict)
        }
        prior_stems.discard(())
        if stem in prior_stems:
            reasons.append(f"duplicate 3-word opening stem '{' '.join(stem)}'")

    # Reject broken TTS punctuation ('...' or mid-sentence '!')
    if "..." in spoken_hook or "…" in spoken_hook:
        reasons.append("spoken_hook contains ellipsis '...'")
    if re.search(r"!\s*\S", spoken_hook):
        reasons.append("spoken_hook contains mid-sentence '!'")

    return (len(reasons) == 0), reasons


def score_candidate(candidate: dict[str, Any], rules: dict[str, Any] | None = None) -> int:
    """Deterministically score a surviving candidate."""
    spoken_hook = str((candidate or {}).get("spoken_hook") or "").strip()
    screen_text = str((candidate or {}).get("screen_text") or "").strip()
    entity_named = str((candidate or {}).get("entity_named") or "").strip()

    spoken_words = [w for w in spoken_hook.split() if w]
    screen_words = [w for w in screen_text.split() if w]
    s_len = len(spoken_words)
    sc_len = len(screen_words)

    score = 0
    # 1. Spoken sweet spot (8-11 words)
    if 8 <= s_len <= 11:
        score += 30
    elif s_len in (7, 12):
        score += 15
    elif s_len in (6, 13):
        score += 5

    # 2. Concrete entity_named in first 5 words
    first5_text = " ".join(_tokenize_words(" ".join(spoken_words[:5])))
    entity_tokens = _tokenize_words(entity_named)
    if entity_tokens:
        entity_phrase = " ".join(entity_tokens)
        first5_set = set(first5_text.split())
        if entity_phrase in first5_text or any(tok in first5_set for tok in entity_tokens):
            score += 30

    # 3. Tension / reversal terms
    spoken_token_set = set(_tokenize_words(spoken_hook))
    tension_hits = len(spoken_token_set & _TENSION_REVERSAL_TERMS)
    score += min(30, tension_hits * 10)

    # 4. Crisp 2-4 word screen_text
    if 2 <= sc_len <= 4:
        score += 20
    elif sc_len == 5:
        score += 5

    return score


def rank_candidates(
    candidates: list[dict[str, Any]],
    rules: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    allowed_archetypes: list[str] | set[str] | tuple[str, ...] | None = None,
    synopsis: str | None = None,
    title: str = "",
) -> list[dict[str, Any]]:
    """Filter via validate_candidate and rank survivors descending by score_candidate."""
    title_tag = f" for {title!r}" if title else ""
    if synopsis is not None and is_synopsis_too_thin(synopsis):
        print(f"[HookMaster] Rejected all {len(candidates or [])} hook candidates{title_tag}: synopsis too thin")
        return []
    survivors: list[dict[str, Any]] = []
    for idx, cand in enumerate(candidates or []):
        ok, reasons = validate_candidate(
            cand,
            rules,
            history=history,
            allowed_archetypes=allowed_archetypes,
            synopsis=synopsis,
        )
        if not ok:
            print(
                f"[HookMaster] Rejected candidate #{idx + 1}{title_tag} "
                f"(archetype={cand.get('archetype_id')!r}, hook={cand.get('spoken_hook')!r}): "
                f"{'; '.join(reasons)}"
            )
            continue
        rec = dict(cand)
        rec["valid"] = True
        rec["score"] = score_candidate(rec, rules=rules)
        survivors.append(rec)
    survivors.sort(key=lambda c: int(c.get("score") or 0), reverse=True)
    return survivors


def build_hook_judge_rounds(ranked_candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build hook_judge['rounds'] compatible entries from ranked Hook Master candidates."""
    hooks_list: list[dict[str, Any]] = []
    for cand in ranked_candidates or []:
        hooks_list.append({
            "text": str(cand.get("spoken_hook") or "").strip(),
            "screen_text": str(cand.get("screen_text") or "").strip(),
            "pattern": str(cand.get("archetype_id") or "hook_master").strip(),
            "archetype_id": str(cand.get("archetype_id") or "hook_master").strip(),
            "entity_named": str(cand.get("entity_named") or "").strip(),
            "valid": bool(cand.get("valid", True)),
            "score": int(cand.get("score") or 0),
            "reason": str(cand.get("reason") or "hook_master_ranked"),
            "source_line": str(cand.get("source_line") or ""),
        })
    return [{"round": 0, "hooks": hooks_list, "questions": []}] if hooks_list else []
