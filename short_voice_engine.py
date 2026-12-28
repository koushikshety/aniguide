#!/usr/bin/env python3
"""Gemini 3.8 Studio voiceover, phonetic pronunciation, and word-level caption engine.

Follows master-animated-shorts (SKILL.md) standards:
- 20-35s recommendation scripts (~215 WPM) with <18-word concrete plot hooks
- Dual-layer display_text + phonetic spoken_text (CJK anime/donghua pronunciation map)
- gemini-3.8-flash-tts (fallback gemini-3.8-flash-lite-tts) via official google-genai SDK
- Safe silence trimming without clipping consonants + faster-whisper (small.en) alignment
- SKILL.md Section 9 one-word-at-a-time ASS caption generation
"""

from __future__ import annotations

import base64
from difflib import SequenceMatcher
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
import traceback
import wave
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

import hook_master

TTS_PRIMARY_MODEL = "gemini-3.8-flash-tts"
TTS_FALLBACK_MODEL = "gemini-3.8-flash-lite-tts"
TTS_MODEL_CHAIN = (TTS_PRIMARY_MODEL, TTS_FALLBACK_MODEL)
SCRIPT_MODEL_CHAIN = ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
SCRIPT_MODEL = SCRIPT_MODEL_CHAIN[0]
DEFAULT_VOICE_NAME = os.environ.get("GEMINI_TTS_VOICE", "Puck").strip() or "Puck"
SAMPLE_RATE = 48000
HTTP_TIMEOUT_MS = 45000
_STICKY_TTS_MODEL: str | None = None
_STICKY_SCRIPT_MODEL: str | None = None
_EXHAUSTED_MODEL_KEYS: set[tuple[str, int]] = set()
_BACKOFF_503_SEC = (2.0, 5.0, 10.0)
_MIN_CALL_INTERVAL_TEXT = 1.5
TTS_MIN_INTERVAL_PER_KEY_SEC = 22.0
_LAST_GEMINI_CALL_TS = 0.0
_LAST_TTS_CALL_BY_KEY: dict[int, float] = {}
_TTS_RR_IDX = 0
_QUOTA_STATS: dict[str, Any] = {
    "script_calls": 0,
    "tts_calls": 0,
    "keys_used": set(),
}

# Base CJK anime, donghua, and manhua pronunciation map (case-insensitive word/phrase)
CJK_PRONUNCIATION_MAP: dict[str, str] = {
    "donghua": "Dong-wah",
    "manhua": "Mahn-wah",
    "manhwa": "Mahn-wah",
    "xian ni": "Shyen Nee",
    "pei": "Pay",
    "biaoren": "Byow-ren",
    "wuxia": "Woo-shyah",
    "xianxia": "Shyen-shyah",
    "shonen": "Shoh-nen",
    "seinen": "Say-nen",
    "isekai": "Ee-seh-kai",
    "jianghu": "Jyahng-hoo",
    "dao": "Dow",
    "qi": "Chee",
    "cultivation": "cultivation",
}

_WHISPER_MODEL = None


def get_gemini_keys() -> list[str]:
    """Return configured Gemini API keys in priority order."""
    keys: list[str] = []
    for env_name in ("GEMINI_API_KEY", "GEMINI_API_KEY_2"):
        val = os.environ.get(env_name, "").strip()
        if val and val not in keys:
            keys.append(val)
    extra = os.environ.get("GEMINI_API_KEYS", "").strip()
    if extra:
        for k in extra.split(","):
            k = k.strip()
            if k and k not in keys:
                keys.append(k)
    return keys


def _make_client(api_key: str) -> genai.Client:
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            api_version="v1beta",
            timeout=HTTP_TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _get_tts_model_order() -> tuple[str, ...]:
    """Return TTS models in priority order, starting with sticky fallback if one already succeeded."""
    if _STICKY_TTS_MODEL and _STICKY_TTS_MODEL in TTS_MODEL_CHAIN:
        return (_STICKY_TTS_MODEL,) + tuple(m for m in TTS_MODEL_CHAIN if m != _STICKY_TTS_MODEL)
    return TTS_MODEL_CHAIN


def _get_script_model_order() -> tuple[str, ...]:
    """Return script models in priority order, starting with sticky fallback if one already succeeded."""
    if _STICKY_SCRIPT_MODEL and _STICKY_SCRIPT_MODEL in SCRIPT_MODEL_CHAIN:
        return (_STICKY_SCRIPT_MODEL,) + tuple(m for m in SCRIPT_MODEL_CHAIN if m != _STICKY_SCRIPT_MODEL)
    return SCRIPT_MODEL_CHAIN


def _pace_gemini_call(is_tts: bool = False, key_idx: int = 1) -> None:
    global _LAST_GEMINI_CALL_TS
    now = time.monotonic()
    if is_tts:
        last_k = _LAST_TTS_CALL_BY_KEY.get(key_idx, 0.0)
        elapsed = now - last_k
        if last_k > 0 and elapsed < TTS_MIN_INTERVAL_PER_KEY_SEC:
            wait_s = TTS_MIN_INTERVAL_PER_KEY_SEC - elapsed
            print(f"[TTS] Per-key RPM pacer: key#{key_idx} sleeping {wait_s:.2f}s (22s floor)")
            time.sleep(wait_s)
        _LAST_TTS_CALL_BY_KEY[key_idx] = time.monotonic()
        return
    elapsed = now - _LAST_GEMINI_CALL_TS
    if _LAST_GEMINI_CALL_TS > 0 and elapsed < _MIN_CALL_INTERVAL_TEXT:
        time.sleep(_MIN_CALL_INTERVAL_TEXT - elapsed)
    _LAST_GEMINI_CALL_TS = time.monotonic()


def get_quota_counts() -> dict[str, Any]:
    return {
        "script_calls": _QUOTA_STATS["script_calls"],
        "tts_calls": _QUOTA_STATS["tts_calls"],
        "keys_used": sorted(_QUOTA_STATS["keys_used"]),
    }


def log_quota_summary(vision_calls: int = 0, vision_keys: list[int] | set[int] | None = None) -> None:
    keys = sorted(set(_QUOTA_STATS["keys_used"]) | set(vision_keys or set()))
    print(
        f"[GeminiQuota] script_calls={_QUOTA_STATS['script_calls']} "
        f"tts_calls={_QUOTA_STATS['tts_calls']} vision_calls={vision_calls} keys_used={keys}"
    )


def _is_rate_limit(err: Exception) -> bool:
    low = str(err).lower()
    return any(tok in low for tok in ("429", "resource_exhausted", "quota", "rate limit", "too many requests"))


def _extract_retry_delay_sec(err: Exception) -> float | None:
    m = re.search(r"retry(?:_?delay| in)?[^0-9]*(\d+(?:\.\d+)?)\s*(s|m|h)\b", str(err).lower())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    return val * (3600.0 if unit == "h" else (60.0 if unit == "m" else 1.0))


def _build_tts_config(voice_name: str = DEFAULT_VOICE_NAME) -> types.GenerateContentConfig:
    """Build exact valid google-genai SDK TTS GenerateContentConfig."""
    return types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                    voice_name=voice_name
                )
            )
        ),
    )


def _format_sdk_error(err: Exception) -> str:
    """Extract HTTP status, code, and details from google-genai SDK exceptions."""
    parts = [f"{type(err).__name__}: {err}"]
    for attr in ("status_code", "code", "status", "details", "message"):
        val = getattr(err, attr, None)
        if val is not None and str(val) not in str(err):
            parts.append(f"{attr}={val}")
    return " | ".join(parts)


def _is_model_unavailable_error(err: Exception) -> bool:
    """True when the error is model-level (404/not found/unsupported) rather than key/transient."""
    if isinstance(err, TypeError):
        return True
    msg = str(err).lower()
    return any(tok in msg for tok in ("404", "not found", "not_found", "is not supported", "does not exist"))


def _is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "429",
            "503",
            "unavailable",
            "resource_exhausted",
            "quota",
            "rate",
            "timeout",
            "timed out",
            "high demand",
        )
    )


def _is_daily_quota_429(err: Exception) -> bool:
    """True when 429 RESOURCE_EXHAUSTED indicates daily/free-tier exhaustion or retryDelay > 60s."""
    msg = str(err)
    low = msg.lower()
    if "429" not in low and "resource_exhausted" not in low:
        return False
    if any(tok in low for tok in ("generaterequestsperday", "free_tier_requests", "perday", "daily")):
        return True
    m = re.search(r"retry(?:_?delay| in)?[^0-9]*(\d+(?:\.\d+)?)\s*(s|m|h)\b", low)
    if m:
        val = float(m.group(1))
        unit = m.group(2)
        secs = val * (3600.0 if unit == "h" else (60.0 if unit == "m" else 1.0))
        if secs > 60.0:
            return True
    return False


def _is_503_unavailable(err: Exception) -> bool:
    low = str(err).lower()
    return any(tok in low for tok in ("503", "unavailable", "overloaded", "high demand"))


def _is_400_invalid_argument(err: Exception) -> bool:
    low = str(err).lower()
    return any(tok in low for tok in ("400", "invalid_argument", "speechmetadata", "speech_metadata"))


def _is_http_or_sdk_error(err: Exception) -> bool:
    low = str(err).lower()
    return (
        _is_transient_error(err)
        or _is_model_unavailable_error(err)
        or _is_400_invalid_argument(err)
        or getattr(err, "status_code", None) is not None
        or getattr(err, "code", None) is not None
    )


def _sleep_503_backoff(attempt_idx: int) -> float:
    base = _BACKOFF_503_SEC[min(attempt_idx, len(_BACKOFF_503_SEC) - 1)]
    delay = round(base + random.uniform(0.1, 0.8), 2)
    time.sleep(delay)
    return delay


def _apply_pronunciation_map(text: str, extra_map: dict[str, str] | None = None) -> str:
    """Apply CJK + title-specific phonetic respellings for spoken_text without altering display_text."""
    merged: dict[str, str] = dict(CJK_PRONUNCIATION_MAP)
    if extra_map:
        for k, v in extra_map.items():
            k_clean = str(k).strip()
            v_clean = str(v).strip()
            if k_clean and v_clean:
                merged[k_clean.lower()] = v_clean

    out = text
    # Sort longest phrases first so multi-word titles match before single words
    for term in sorted(merged.keys(), key=len, reverse=True):
        replacement = merged[term]
        pattern = re.compile(rf"\b{re.escape(term)}\b", flags=re.IGNORECASE)
        out = pattern.sub(replacement, out)
    return re.sub(r"\s+", " ", out).strip()


def strip_stage_tags(text: str) -> str:
    """Strip ALL <...> and [...] stage/TTS tags and leading 'Say ...:'/'Narrator:' directives."""
    cleaned = re.sub(r"<[^>]+>|\[[^\]]+\]", " ", text or "")
    cleaned = re.sub(r"^(?:narrator|voice|say\s+[a-z\s]+)\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def _strip_inline_directions(text: str) -> str:
    """Ensure no [bracketed] or (stage) directions leak into spoken_text."""
    cleaned = re.sub(r"\[[^\]]*\]", " ", text or "")
    cleaned = re.sub(r"\([^)]*\b(?:voice|tone|pause|whisper|laugh|sigh)\b[^)]*\)", " ", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_banner_words(text: str, max_words: int = 4, fallback: str = "THE HIDDEN TRUTH") -> str:
    clean = re.sub(r"[^A-Za-z0-9' ]+", " ", (text or "")).strip().upper()
    words = [w for w in clean.split() if w][:max_words]
    if len(words) < 2:
        return fallback
    return " ".join(words)


def _extract_release_year(release_date: str = "") -> str:
    ym = re.search(r"\b(20\d{2})\b", release_date or "")
    return ym.group(1) if ym else ""


def _movie_cta_and_badge(
    media_label: str,
    release_date: str = "",
    is_upcoming: bool = False,
    days_since_release: int | None = None,
) -> tuple[str, str, str, str]:
    """Return (phase, series_badge, hook_banner, default_cta) based on days_since_release."""
    region = "CN" if media_label == "DONGHUA" else "JP"
    yr = _extract_release_year(release_date)
    if is_upcoming or (days_since_release is not None and days_since_release < 0):
        badge = f"NEW {region} MOVIE"
        hook = f"{yr} RELEASE" if yr else "UPCOMING MOVIE"
        cta = "Are you hyped for this in theaters or waiting for streaming? Drop your pick — Link on our channel page."
        return ("upcoming", badge, hook, cta)
    if days_since_release is not None and days_since_release > 45:
        badge = f"{yr} {region} MOVIE" if yr else f"{region} ANIME MOVIE"
        hook = f"{yr} {region} FILM" if yr else "HIDDEN MOVIE GEM"
        cta = "Have you watched this masterpiece yet? Drop your rating — Link on our channel page!"
        return ("catalog", badge, hook, cta)
    badge = f"NEW {region} MOVIE"
    hook = "NEW CN MOVIE" if media_label == "DONGHUA" else "NEW ANIME MOVIE"
    cta = "Watching this in theaters or waiting for streaming? Drop your pick — Link on our channel page."
    return ("recent", badge, hook, cta)


def _default_series_badge(
    genres: str,
    media_label: str,
    is_movie: bool = False,
    release_date: str = "",
    is_upcoming: bool = False,
    days_since_release: int | None = None,
) -> str:
    g = (genres or "").lower()
    if is_movie:
        _, badge, _, _ = _movie_cta_and_badge(
            media_label,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
        )
        return badge
    if media_label == "DONGHUA":
        if any(k in g for k in ("dark", "horror", "thriller", "mystery")):
            return "DARK CULTIVATION"
        return "TOP DONGHUA"
    if any(k in g for k in ("horror", "thriller", "psychological", "mystery")):
        return "DARK ANIME GEM"
    return "HIDDEN ANIME GEM"


def _fallback_script(
    title: str,
    genres: str,
    score: int | None,
    synopsis: str,
    media_label: str,
    is_movie: bool = False,
    release_date: str = "",
    is_upcoming: bool = False,
    days_since_release: int | None = None,
) -> dict[str, Any]:
    """Deterministic SKILL.md-compliant 5-beat fallback script (with hooking CTA) when Gemini text API is unavailable."""
    kind = media_label.lower()
    clean_syn = re.sub(r"\s+", " ", (synopsis or "").strip())
    if len(clean_syn) > 130:
        clean_syn = clean_syn[:127].rsplit(" ", 1)[0].rstrip(",;:") + "."
    if not clean_syn:
        clean_syn = f"{title} throws its lead into a brutal {genres or 'fantasy'} world where every mistake is fatal."

    score_phrase = f"rated {score} percent by fans" if (score and not is_upcoming) else "building serious anticipation"
    if is_movie:
        phase, _, hook_banner, cta_text = _movie_cta_and_badge(
            media_label,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
        )
        rel_phrase = f" ({release_date})" if release_date else ""
        if phase == "catalog":
            thumb_hook = "What makes this movie hit?"
        else:
            thumb_hook = "Can this new film deliver?"
        hook_text = thumb_hook
        hook_banner = thumb_hook.upper()
        closer_text = f"Would you watch {title} in theaters or wait?"
        end_screen_cta = cta_text.replace(" — Link on our channel page", "").strip()[:44]
        where_to_start = f"Standalone {kind} feature film{rel_phrase}."
        verdict = f"A sharp {genres or kind} feature worth prioritizing if you love tight, standalone storytelling."
    else:
        thumb_hook = (
            f"Why is it rated {score}%?"
            if (score and not is_upcoming)
            else f"Can anyone survive this {kind}?"
        )
        hook_text = thumb_hook
        closer_text = f"Would you survive Episode 1 of {title}?"
        cta_text = "Every choice carries a real price from the very first episode."
        end_screen_cta = "Full watch guide on channel"
        hook_banner = thumb_hook.upper()
        where_to_start = f"Start with Episode 1 of {title}."
        verdict = f"An easy recommendation for {genres or kind} fans who don't mind a deliberate pace."
    raw_beats = [
        {
            "id": "hook",
            "speech_metadata": {"style": "confident storyteller voice, fast and punchy"},
            "display_text": hook_text,
        },
        {
            "id": "stakes",
            "speech_metadata": {"style": "warm, conversational, intrigued"},
            "display_text": f"You see, this {kind} is {score_phrase} for a reason.",
        },
        {
            "id": "turn",
            "speech_metadata": {"style": "low, serious voice, building tension"},
            "display_text": clean_syn,
        },
        {
            "id": "closer",
            "speech_metadata": {"style": "crisp, confident, inviting"},
            "display_text": closer_text,
        },
        {
            "id": "cta",
            "speech_metadata": {"style": "engaging curious storyteller, warm inviting punch, crisp ending"},
            "display_text": cta_text,
        },
    ]
    beats = []
    for b in raw_beats:
        dt = strip_stage_tags(b["display_text"])
        beats.append({
            "id": b["id"],
            "speech_metadata": b["speech_metadata"],
            "display_text": dt,
            "spoken_text": _apply_pronunciation_map(dt),
        })
    return {
        "title": title,
        "thumbnail_hook": thumb_hook,
        "end_screen_cta": end_screen_cta,
        "hook_banner": hook_banner,
        "series_badge": _default_series_badge(
            genres,
            media_label,
            is_movie=is_movie,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
        ),
        "series_header": title,
        "verdict": verdict,
        "where_to_start": where_to_start,
        "phonetic_map": {},
        "beats": beats,
    }


_FIRST_PERSON_CLAIM_RE = re.compile(
    r"\b(?:i\s+watched|i've\s+watched|i\s+have\s+watched|i\s+read|i've\s+read|i\s+have\s+read|i\s+saw|i've\s+seen)\b",
    re.IGNORECASE,
)


def load_user_take(
    title: str = "",
    item_id: int | str | None = None,
    takes_path: str = "takes.json",
) -> dict[str, str] | None:
    """Load optional personal take from takes.json (returns None if file or entry missing)."""
    p = Path(takes_path)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as err:
        print(f"[Takes] Warning: could not parse {takes_path}: {err}")
        return None
    if not isinstance(raw, dict):
        return None

    candidates = []
    if item_id is not None:
        candidates.append(str(item_id).strip())
    if title:
        candidates.append(title.strip())
        candidates.append(title.strip().lower())
    norm_title = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()

    matched = None
    for key in candidates:
        if key in raw:
            matched = raw[key]
            break
    if matched is None and norm_title:
        for k, v in raw.items():
            if re.sub(r"[^a-z0-9]+", " ", str(k).lower()).strip() == norm_title:
                matched = v
                break
    if matched is None:
        return None

    if isinstance(matched, str):
        txt = matched.strip()
        return {"take": txt, "where_to_start": ""} if txt else None
    if isinstance(matched, dict):
        take_txt = str(matched.get("take") or matched.get("opinion") or matched.get("notes") or "").strip()
        start_txt = str(matched.get("where_to_start") or "").strip()
        if take_txt or start_txt:
            return {"take": take_txt, "where_to_start": start_txt}
    return None


def _check_no_unverified_first_person(text: str, user_take: dict[str, str] | None = None) -> tuple[bool, str]:
    """Reject 'I watched' / 'I read' claims unless they come from the user's own take in takes.json."""
    m = _FIRST_PERSON_CLAIM_RE.search(text or "")
    if not m:
        return True, ""
    phrase = m.group(0).lower()
    take_blob = " ".join(str(v or "") for v in (user_take or {}).values()).lower()
    if take_blob and phrase in take_blob:
        return True, ""
    return False, f"unverified first-person claim '{m.group(0)}' without takes.json entry"


def _call_gemini_json(
    prompt: str,
    *,
    tag: str = "Script",
    temperature: float = 0.7,
    max_output_tokens: int = 1600,
) -> dict[str, Any] | None:
    """Shared Gemini JSON call reusing the repo's keys, model fallback chain, RPM pacer, and 429/503 backoff."""
    global _STICKY_SCRIPT_MODEL
    keys = get_gemini_keys()
    if not keys:
        return None

    for model in _get_script_model_order():
        for key_idx, key in enumerate(keys, start=1):
            if (model, key_idx) in _EXHAUSTED_MODEL_KEYS:
                continue
            for attempt in range(len(_BACKOFF_503_SEC) + 1):
                try:
                    _pace_gemini_call(is_tts=False, key_idx=key_idx)
                    _QUOTA_STATS["script_calls"] += 1
                    _QUOTA_STATS["keys_used"].add(key_idx)
                    client = _make_client(key)
                    resp = client.models.generate_content(
                        model=model,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=temperature,
                            max_output_tokens=max_output_tokens,
                        ),
                    )
                    if model != _STICKY_SCRIPT_MODEL:
                        _STICKY_SCRIPT_MODEL = model
                        if model != SCRIPT_MODEL_CHAIN[0]:
                            print(f"[{tag}] Sticky text fallback activated: {model}")
                    data = json.loads(resp.text or "{}")
                    if isinstance(data, list) and data and isinstance(data[0], dict):
                        data = data[0]
                    if isinstance(data, dict):
                        return data
                    break
                except Exception as err:
                    if _is_daily_quota_429(err):
                        _EXHAUSTED_MODEL_KEYS.add((model, key_idx))
                        print(f"[{tag}] key#{key_idx} daily quota exhausted (429) on {model} -> skipping for rest of run; switching to next key")
                        break
                    if _is_rate_limit(err):
                        retry_s = _extract_retry_delay_sec(err)
                        wait_s = min(retry_s + 0.5, 15.0) if (retry_s is not None and retry_s <= 15.0 and len(keys) == 1) else 1.5
                        print(f"[{tag}] key#{key_idx} rate-limited (429) on {model} -> rotating key ({wait_s:.1f}s)")
                        time.sleep(wait_s)
                        break
                    if _is_503_unavailable(err) and attempt < len(_BACKOFF_503_SEC):
                        wait_s = _sleep_503_backoff(attempt)
                        print(f"[{tag}] {model} key#{key_idx} 503 unavailable -> backing off {wait_s}s")
                        continue
                    if _is_http_or_sdk_error(err):
                        print(f"[{tag}] {model} key#{key_idx} error: {_format_sdk_error(err)[:160]}")
                    else:
                        print(f"[{tag}] warning ({model}): {_format_sdk_error(err)[:160]}")
                    break
    return None


def select_series_with_gemini(
    candidates: list[dict[str, Any]],
    category: str = "jp_anime",
    blocked_titles: list[str] | None = None,
    today_ist: str = "",
) -> dict[str, Any] | None:
    """Use Gemini to pick the candidate that best fits today's slot and was not used recently."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    if not get_gemini_keys():
        return None

    cand_lines = []
    by_id: dict[int, dict[str, Any]] = {}
    for c in candidates[:12]:
        cid = c.get("id")
        if cid is None:
            continue
        by_id[int(cid)] = c
        t_obj = c.get("title") or {}
        cname = (t_obj.get("english") or t_obj.get("romaji") or c.get("title_str") or "Unknown").strip()
        genres = ", ".join((c.get("genres") or [])[:4])
        fmt = c.get("format") or "TV"
        score = c.get("averageScore") or "N/A"
        eps = c.get("episodes") or c.get("chapters") or "N/A"
        desc = re.sub(r"<[^>]+>", " ", str(c.get("description") or "")).strip()[:220]
        cand_lines.append(
            f"- id={cid} | title={cname} | format={fmt} | genres={genres} | score={score} | len={eps} | synopsis={desc}"
        )

    if not by_id:
        return None
    recent_block = ", ".join((blocked_titles or [])[:40]) or "(none)"
    cat_label = "Chinese donghua (countryOfOrigin=CN)" if category == "cn_donghua" else "Japanese anime (countryOfOrigin=JP)"
    prompt = (
        f"Pick ONE series from the candidates below for today's KomaVelt Short ({today_ist or 'today'} IST, {cat_label}).\n"
        f"Recently used titles (DO NOT pick or repeat): {recent_block}\n\n"
        f"CANDIDATES:\n" + "\n".join(cand_lines) + "\n\n"
        "Choose the candidate with the strongest hook potential, timely relevance, and zero overlap with recently used titles.\n"
        'Return ONLY valid JSON: {"selected_id": 12345, "reason": "one short sentence"}'
    )
    data = _call_gemini_json(prompt, tag="TitlePick", temperature=0.2, max_output_tokens=200)
    if not data:
        return None
    try:
        sel_id = int(data.get("selected_id"))
    except (TypeError, ValueError):
        return None
    chosen = by_id.get(sel_id)
    if chosen:
        print(f"[TitlePick] Gemini selected id={sel_id}: {data.get('reason', '')}")
    return chosen


_BANNED_HOOK_PHRASES = (
    "did you know",
    "in this video",
    "let's dive in",
    "lets dive in",
    "fascinating",
    "subscribe",
    "like and follow",
    "hit the bell",
    "hey guys",
    "today we",
    "today,",
    "most viewers skip",
    "is an anime about",
    "is a donghua about",
    "is a manga about",
    "is a manhua about",
)
_BANNED_CTA_PHRASES = (
    "like and subscribe",
    "hit the bell",
    "save this reel",
    "link in bio",
    "link on our channel page",
    "link's in description",
)
_TEXTBOOK_YEAR_OPENER_RE = re.compile(r"^(?:in|back in)\s+(?:19|20)\d{2}\b", re.IGNORECASE)
_STUDIO_OR_YEAR_START_RE = re.compile(r"^(?:studio\s+|by\s+|(?:19|20)\d{2}\b)", re.IGNORECASE)


def _hook_starts_with_title(hook_text: str, title: str = "") -> bool:
    low_h = re.sub(r"[^a-z0-9\s]", "", (hook_text or "").lower()).strip()
    low_t = re.sub(r"[^a-z0-9\s]", "", (title or "").lower()).strip()
    if not low_h or not low_t:
        return False
    if low_h.startswith(low_t):
        return True
    t_words = [w for w in low_t.split() if len(w) > 2]
    return bool(len(t_words) >= 2 and low_h.startswith(" ".join(t_words[:2])))


def _validate_short_script(
    beats: list[dict[str, Any]],
    series_title: str = "",
    hook_pattern: str = "",
    recent_hook_patterns: list[str] | None = None,
    hook_master_active: bool = False,
) -> tuple[bool, str]:
    """Validate hook (<10 words, or 6-13 words for Hook Master; no title/studio/year start), closer/ending, and banned filler."""
    if not isinstance(beats, list) or len(beats) < 3:
        return False, "need at least 3 beats"
    hook_disp = str(beats[0].get("display_text") or "").strip()
    hook_words = hook_disp.split()
    if hook_master_active:
        if not (6 <= len(hook_words) <= 13):
            return False, f"hook_master hook must be 6-13 words (got {len(hook_words)})"
    elif not hook_words or len(hook_words) >= 10:
        return False, f"hook must be under 10 words (got {len(hook_words)})"
    low_hook = hook_disp.lower()
    for bad in _BANNED_HOOK_PHRASES:
        if bad in low_hook:
            return False, f"hook contains banned filler '{bad}'"
    if _TEXTBOOK_YEAR_OPENER_RE.search(hook_disp) or _STUDIO_OR_YEAR_START_RE.search(hook_disp):
        return False, "hook must not start with a studio name or release year"
    if _hook_starts_with_title(hook_disp, series_title):
        return False, "hook must not start with the series title"
    closer_beat = next((b for b in beats if str(b.get("id") or "").lower() == "closer"), None)
    if closer_beat is not None:
        closer_words = str(closer_beat.get("display_text") or "").split()
        if not closer_words or len(closer_words) >= 15:
            return False, f"closer must be under 15 words (got {len(closer_words)})"
    cta_beat = next((b for b in beats if str(b.get("id") or "").lower() in ("cta", "loop")), beats[-1] if len(beats) >= 4 else None)
    if cta_beat is not None:
        cta_disp = str(cta_beat.get("display_text") or "").strip()
        cta_words = cta_disp.split()
        if not cta_words or len(cta_words) >= 18:
            return False, f"ending beat must be under 18 words (got {len(cta_words)})"
        if cta_disp.rstrip().lower().endswith(("because", "because...", "because,", "since", "when")):
            return False, "ending beat must be a complete natural sentence, not a trailing fragment"
        low_cta = cta_disp.lower()
        for bad_cta in _BANNED_CTA_PHRASES:
            if bad_cta in low_cta:
                return False, f"ending beat contains banned filler/link '{bad_cta}'"
    if recent_hook_patterns and hook_pattern:
        if hook_pattern.strip().lower() in [p.lower() for p in recent_hook_patterns[-2:]]:
            return False, f"hook_pattern '{hook_pattern}' was reused from recent videos"
    return True, "ok"


def _auto_trim_short_beat(beat: dict[str, Any], max_words: int) -> bool:
    """Trim an oversized beat cleanly without cutting mid-word."""
    changed = False
    disp = str(beat.get("display_text") or "").strip()
    words = disp.split()
    if len(words) > max_words:
        trimmed = " ".join(words[:max_words]).rstrip(",;:-—")
        if trimmed and trimmed[-1] not in ".!?":
            trimmed += "."
        beat["display_text"] = trimmed
        changed = True
    spok = str(beat.get("spoken_text") or "").strip()
    spok_words = spok.split()
    if len(spok_words) > max_words:
        sp_trim = " ".join(spok_words[:max_words]).rstrip(",;:-—")
        if sp_trim and sp_trim[-1] not in ".!?":
            sp_trim += "."
        beat["spoken_text"] = sp_trim
        changed = True
    return changed


def _auto_trim_short_hook(beats: list[dict[str, Any]], max_words: int = 9) -> bool:
    """Trim oversized hook (and closer if present) cleanly without cutting mid-word."""
    if not beats:
        return False
    changed = _auto_trim_short_beat(beats[0], max_words)
    closer_beat = next((b for b in beats if str(b.get("id") or "").lower() == "closer"), None)
    if closer_beat is not None and _auto_trim_short_beat(closer_beat, 14):
        changed = True
    return changed


def generate_short_script(
    title: str,
    genres: str,
    score: int | None,
    synopsis: str,
    media_label: str = "DONGHUA",
    is_movie: bool = False,
    release_date: str = "",
    is_upcoming: bool = False,
    days_since_release: int | None = None,
    source_meta: dict[str, Any] | None = None,
    user_take: dict[str, str] | None = None,
    retry_feedback: str = "",
    allow_fallback: bool = True,
    recent_hook_patterns: list[str] | None = None,
) -> dict[str, Any] | None:
    """Generate a 22-35s (~80-118 words) 5-beat SKILL.md script with banners, series badge, and hooking CTA."""
    global _STICKY_SCRIPT_MODEL
    keys = get_gemini_keys()
    if not keys:
        return _fallback_script(
            title,
            genres,
            score,
            synopsis,
            media_label,
            is_movie=is_movie,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
        )

    kind = "donghua (Chinese anime)" if media_label == "DONGHUA" else "manga and anime"
    default_badge = _default_series_badge(
        genres,
        media_label,
        is_movie=is_movie,
        release_date=release_date,
        is_upcoming=is_upcoming,
        days_since_release=days_since_release,
    )
    movie_prompt_block = ""
    if is_movie:
        phase, _, default_hook, default_cta = _movie_cta_and_badge(
            media_label,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
        )
        if phase == "upcoming":
            kind += f" feature film / movie ({release_date or 'upcoming'})"
            movie_prompt_block = (
                f"\nUPCOMING MOVIE PACKAGING (NOT_YET_RELEASED — {release_date or 'Upcoming Release'}):\n"
                f"- series_badge MUST be \"{default_badge}\", and hook_banner MUST be \"{default_hook}\" (NEVER \"OUT THIS MONTH\" or imply it is already out today).\n"
                f"- Mention the upcoming release timing ({release_date or 'upcoming release'}) accurately, and make Beat 5 (cta) an anticipation debate (e.g. '{default_cta}').\n"
            )
        elif phase == "catalog":
            kind += f" feature film / movie ({release_date or 'already released'})"
            movie_prompt_block = (
                f"\nRELEASED MOVIE PACKAGING ({release_date or 'Already Released'} — {days_since_release} days since release):\n"
                f"- series_badge MUST be \"{default_badge}\", and hook_banner MUST be \"{default_hook}\" or \"HIDDEN MOVIE GEM\" (NEVER \"OUT THIS MONTH\" and NEVER say \"in theaters now\" or \"waiting for streaming\").\n"
                f"- Frame it accurately as an already-released film worth discovering, and make Beat 5 (cta): \"{default_cta}\".\n"
            )
        else:
            kind += f" feature film / movie ({release_date or 'releasing now'})"
            movie_prompt_block = (
                f"\nMOVIE PACKAGING ({release_date or 'Out This Month'}):\n"
                f"- series_badge MUST be \"{default_badge}\", and hook_banner should be \"{default_hook}\" or \"OUT THIS MONTH\".\n"
                f"- Make the hook and stakes feel like a theatrical/streaming movie event, and make Beat 5 (cta) a plot-specific theater-vs-streaming debate (e.g. '{default_cta}').\n"
            )
    source_meta = source_meta or {}
    fmt = source_meta.get("format") or ("MOVIE" if is_movie else "TV")
    status = str(source_meta.get("status") or "").strip()
    unreleased = bool(is_upcoming or status.upper() == "NOT_YET_RELEASED")
    episodes = None if unreleased else source_meta.get("episodes")
    chapters = None if unreleased else source_meta.get("chapters")
    eff_score = None if unreleased else score
    source_facts = [
        f"Title: {title}",
        f"Format: {fmt}",
        f"Genres: {genres or 'Action, Fantasy'}",
        f"AniList Score: {f'{eff_score}%' if eff_score is not None else 'N/A (unreleased)'}",
    ]
    if episodes:
        source_facts.append(f"Episodes: {episodes}")
    if chapters:
        source_facts.append(f"Chapters: {chapters}")
    if status:
        source_facts.append(f"Status: {status}")
    if release_date:
        source_facts.append(f"Release Date: {release_date}")
    source_facts.append(f"Synopsis: {synopsis or 'N/A'}")
    source_block = "\n".join(source_facts)
    unreleased_rule = (
        "\nUNRELEASED TITLE RULE: This title is NOT_YET_RELEASED / upcoming. NEVER mention any rating percentage or episode count.\n"
        if unreleased
        else ""
    )

    take_block = ""
    if user_take and (user_take.get("take") or user_take.get("where_to_start")):
        take_block = (
            "\nOPTIONAL USER TAKE (from takes.json — you may reference this perspective):\n"
            f"- Take: {user_take.get('take') or '(none)'}\n"
            f"- Where to start note: {user_take.get('where_to_start') or '(none)'}\n"
        )
    feedback_block = f"\nFIX THIS REJECTION FROM FACT-CHECKER:\n{retry_feedback}\n" if retry_feedback else ""
    patterns_block = ""
    if recent_hook_patterns:
        patterns_block = (
            "\nRECENT HOOK PATTERNS ALREADY USED (DO NOT REUSE these in hook_pattern):\n"
            + ", ".join(recent_hook_patterns[-5:])
            + "\n"
        )

    hm_rules = hook_master.load_hook_rules()
    hm_history = hook_master.load_hook_history()
    hm_category = hook_master.category_from_media_label(media_label)
    hm_allowed_archetypes = hook_master.pick_allowed_archetypes(hm_rules, hm_history, hm_category)
    hm_arch_str = ", ".join(hm_allowed_archetypes) if hm_allowed_archetypes else "hidden_foreshadow"

    prompt = f"""Write a 5-beat vertical short narration script for "{title}" ({kind}).
SOURCE DATA (use ONLY facts from this block — NEVER invent plot points, episode numbers, or claims):
{source_block}
{take_block}{movie_prompt_block}{unreleased_rule}{patterns_block}{feedback_block}

HOOK MASTER CANDIDATES (generate 5 structured options in "hook_master_candidates"):
- Category: {hm_category}. Allowed archetype_id values (use ONLY these, and ONLY if the Synopsis supports them): {hm_arch_str}
- Each candidate MUST have: "archetype_id", "spoken_hook" (6-13 words, statement or question, no "..." or mid-sentence "!"), "screen_text" (2-5 punchy words for thumbnail/banner, NOT a verbatim copy of spoken_hook), "entity_named" (concrete named character/artifact/place from Synopsis, ideally in first 5 words of spoken_hook), "source_line" (EXACT verbatim substring from the Synopsis text ONLY — NEVER metadata like Format/Status/Genres, and NEVER join lines with "...").
- No invented secrets, twists, or spoilers. NEVER use "theater or wait?".

STRICT RULES:
1. Total length: STRICTLY 40 to 55 words across all 5 beats combined (must fit under 22 seconds). Keep every sentence crisp, natural English.
2. Beat 1 ("hook"): MUST be the winning "spoken_hook" (6-13 words, statement or question). HARD BAN on: "Did you know", "Hey guys", "In [year]...", "Today...", "Most viewers skip...", "[Title] is an anime/donghua about...", or starting with "{title}".
3. Generate 3 distinct escalating "question_candidates" (list of 3 strings), each stronger than the one before (1 -> 2 -> 3), each a specific open-ended question under 14 words ending in "?" that invites viewers to share their own opinion/take grounded ONLY in SOURCE DATA. NEVER include spoilers, false claims, or "theater or wait?" / "in theaters or streaming?" / "wait for streaming?".
4. Pick the strongest comment question via "selected_question_index" (0-2).
5. Set "thumbnail_hook" and "hook_banner" (UPPERCASE) to the winning 2-5 word "screen_text" (NOT Beat 1's spoken_hook).
6. Beat 2 ("stakes") & Beat 3 ("escalation"): Deepen the conflict/danger from SOURCE DATA WITHOUT giving away the answer yet.
7. Beat 4 ("turn"): Deliver the key reveal/payoff + a natural verdict grounded in SOURCE DATA.
8. Beat 5 ("closer"): MUST match the selected question from "question_candidates" (under 14 words, ending with "?"). DO NOT force the hook into the last line and NEVER end with "because..." or an incomplete clause. NO spoken channel link, NO "Link on our channel page", NO "like and subscribe", NO pause or outro.
10. NEVER invent any plot point, character detail, power, number, episode count, rating, or claim not explicitly in SOURCE DATA.
11. NEVER write "I watched", "I've watched", "I read", "I've read", "I saw" unless that exact personal experience is in OPTIONAL USER TAKE above.
12. NEVER put bracketed stage directions like [excitedly] inside display_text or spoken_text. Put delivery tone ONLY in speech_metadata.style.
13. "display_text" MUST ALWAYS be the FULL verbatim spoken sentence with standard anime/manga spelling and normal numbers.
14. Provide "end_screen_cta" (3-6 words for on-screen text in the last 2 seconds only, e.g., "Full watch guide on channel" or movie release-accurate CTA), "hook_banner" (the 2-5 word screen_text in UPPERCASE), "series_badge" (2-3 word UPPERCASE episodic tag), "series_header" ("{title}"), "verdict", "where_to_start", "youtube_title" (<= 60 chars, includes #Shorts, NO "..." truncation, and ONLY include "Watch Guide" if the video gives a watch order or starting point), "youtube_description" (2 concise factual sentences from SOURCE DATA + verdict + where to start), and "hashtags" (4-6 relevant hashtags including #Shorts).
15. Provide "phonetic_map": phonetic English respellings for "{title}" and any Chinese/Japanese/Korean protagonist names or terms.

Return ONLY valid JSON:
{{
  "hook_master_candidates": [
    {{
      "archetype_id": "{hm_allowed_archetypes[0] if hm_allowed_archetypes else 'hidden_foreshadow'}",
      "spoken_hook": "He hid his true power to survive among ordinary students.",
      "screen_text": "HIDDEN TRUE POWER",
      "entity_named": "protagonist",
      "source_line": "exact verbatim sentence from Synopsis"
    }}
  ],
  "question_candidates": [
    "Would you risk that power in Episode 1?",
    "Who would you trust if your own brother turned?",
    "Which side is actually lying here, and why?"
  ],
  "selected_question_index": 2,
  "hook_pattern": "{hm_allowed_archetypes[0] if hm_allowed_archetypes else 'hidden_foreshadow'}",
  "thumbnail_hook": "HIDDEN TRUE POWER",
  "end_screen_cta": "Full watch guide on channel",
  "hook_banner": "HIDDEN TRUE POWER",
  "series_badge": "{default_badge}",
  "series_header": "{title}",
  "verdict": "Natural 1-sentence recommendation...",
  "where_to_start": "Start with Episode 1...",
  "youtube_title": "{title[:45]} #Shorts",
  "youtube_description": "Two concise sentences from source data...",
  "hashtags": "#anime #komavelt #shorts",
  "phonetic_map": {{"Term": "Pho-net-ic"}},
  "beats": [
    {{"id": "hook", "style": "confident storyteller voice, fast and punchy", "display_text": "He hid his true power to survive among ordinary students."}},
    {{"id": "stakes", "style": "warm, conversational, intrigued", "display_text": "Full spoken stakes sentence..."}},
    {{"id": "escalation", "style": "urgent, tense, curious", "display_text": "Full spoken escalation sentence..."}},
    {{"id": "turn", "style": "low, serious voice, building tension", "display_text": "Payoff + natural verdict..."}},
    {{"id": "closer", "style": "crisp, confident, natural ending", "display_text": "Would you survive Episode 1, or skip it?"}}
  ]
}}"""

    data = _call_gemini_json(prompt, tag="Script", temperature=0.65, max_output_tokens=1800)
    if data:
        raw_beats = data.get("beats") or []
        if len(raw_beats) >= 3:
            phonetic_map = data.get("phonetic_map") or {}
            beats = []
            for idx, b in enumerate(raw_beats[:5]):
                dt = strip_stage_tags(str(b.get("display_text", "")))
                if not dt:
                    continue
                sp = _strip_inline_directions(str(b.get("spoken_text") or "").strip())
                sp = sp if sp else _apply_pronunciation_map(dt, phonetic_map)
                sp_no_tags = strip_stage_tags(sp)
                if len(dt.split()) < 0.6 * len(sp_no_tags.split()):
                    dt = _clean_spoken_for_display(sp)
                dt = strip_stage_tags(dt)
                style = str(b.get("style") or "warm, conversational storyteller").strip()
                beats.append({
                    "id": str(b.get("id") or f"beat_{idx + 1}"),
                    "speech_metadata": {"style": style},
                    "display_text": dt,
                    "spoken_text": sp,
                })
            hook_pattern = str(data.get("hook_pattern") or "").strip().lower()
            hm_ranked: list[dict[str, Any]] = []
            hm_winner: dict[str, Any] | None = None
            hm_active = False
            raw_hm = data.get("hook_master_candidates")
            thin_synopsis = hook_master.is_synopsis_too_thin(synopsis)
            if thin_synopsis and len(beats) >= 3:
                beats[0]["display_text"] = SAFE_FALLBACK_HOOK
                beats[0]["spoken_text"] = _apply_pronunciation_map(SAFE_FALLBACK_HOOK, phonetic_map)
                hook_pattern = "safe_fallback"
                hm_active = True
            elif raw_hm is not None and len(beats) >= 3:
                hm_parsed = hook_master.parse_candidates(raw_hm)
                hm_ranked = hook_master.rank_candidates(
                    hm_parsed,
                    hm_rules,
                    history=hm_history,
                    allowed_archetypes=hm_allowed_archetypes,
                    synopsis=synopsis,
                    title=title,
                )
                if hm_ranked:
                    hm_winner = hm_ranked[0]
                    beats[0]["display_text"] = hm_winner["spoken_hook"]
                    beats[0]["spoken_text"] = _apply_pronunciation_map(hm_winner["spoken_hook"], phonetic_map)
                    hook_pattern = hm_winner["archetype_id"] or hook_pattern
                    hm_active = True
                else:
                    beats[0]["display_text"] = SAFE_FALLBACK_HOOK
                    beats[0]["spoken_text"] = _apply_pronunciation_map(SAFE_FALLBACK_HOOK, phonetic_map)
                    hook_pattern = "safe_fallback"
                    hm_active = True
            if len(beats) >= 3:
                ok_hook, hook_reason = _validate_short_script(
                    beats,
                    series_title=title,
                    hook_pattern=hook_pattern,
                    recent_hook_patterns=recent_hook_patterns,
                    hook_master_active=hm_active,
                )
                if not hm_active and not ok_hook and ("hook must be under 10 words" in hook_reason or "closer must be under 15 words" in hook_reason):
                    _auto_trim_short_hook(beats, max_words=9)
                    ok_hook, hook_reason = _validate_short_script(
                        beats,
                        series_title=title,
                        hook_pattern=hook_pattern,
                        recent_hook_patterns=recent_hook_patterns,
                        hook_master_active=hm_active,
                    )
                if not ok_hook:
                    print(f"[Script] Rejected '{title}' hook/CTA validation: {hook_reason}")
                    if not allow_fallback:
                        return None
                    beats = []
            if len(beats) >= 3:
                yt_title = str(data.get("youtube_title") or "").strip()
                if yt_title and "#shorts" not in yt_title.lower():
                    yt_title = f"{yt_title[:52].rstrip()} #Shorts"
                if hm_winner:
                    unified_q = str(hm_winner["screen_text"]).strip().upper()
                    hook_upper = unified_q
                elif hm_active:
                    unified_q = SAFE_FALLBACK_SCREEN_TEXT
                    hook_upper = unified_q
                else:
                    sc_raw = str(data.get("thumbnail_hook") or data.get("hook_banner") or "").strip()
                    unified_q = (sc_raw or SAFE_FALLBACK_SCREEN_TEXT).upper()
                    hook_upper = unified_q
                hook_cands = (
                    [
                        {
                            "text": c["spoken_hook"],
                            "pattern": c["archetype_id"],
                            "screen_text": c["screen_text"],
                            "score": c["score"],
                        }
                        for c in hm_ranked
                    ]
                    if hm_ranked
                    else (data.get("hook_candidates") or [])
                )
                out_script: dict[str, Any] = {
                    "title": title,
                    "hook_candidates": hook_cands,
                    "question_candidates": data.get("question_candidates") or [],
                    "selected_hook_index": data.get("selected_hook_index", 0),
                    "selected_question_index": data.get("selected_question_index", 0),
                    "hook_pattern": hook_pattern,
                    "thumbnail_hook": unified_q,
                    "end_screen_cta": str(data.get("end_screen_cta") or "Full watch guide on channel").strip(),
                    "hook_banner": hook_upper,
                    "series_badge": _normalize_banner_words(
                        str(data.get("series_badge") or ""), max_words=3, fallback=default_badge
                    ),
                    "series_header": str(data.get("series_header") or title).strip(),
                    "verdict": str(data.get("verdict") or "").strip(),
                    "where_to_start": str(data.get("where_to_start") or "").strip(),
                    "youtube_title": yt_title[:60],
                    "youtube_description": str(data.get("youtube_description") or "").strip(),
                    "hashtags": str(data.get("hashtags") or "").strip(),
                    "phonetic_map": phonetic_map,
                    "beats": beats,
                }
                if hm_active:
                    out_script["hook_master_category"] = hm_category
                    out_script["hook_master_allowed_archetypes"] = hm_allowed_archetypes
                    out_script["synopsis"] = synopsis
                    out_script["hook_master_ranked"] = hm_ranked
                    out_script["hook_master_winner"] = hm_winner
                    if hm_ranked:
                        out_script["hook_judge"] = {
                            "rounds": hook_master.build_hook_judge_rounds(hm_ranked),
                        }
                return out_script

    if not allow_fallback:
        return None
    return _fallback_script(
        title,
        genres,
        score,
        synopsis,
        media_label,
        is_movie=is_movie,
        release_date=release_date,
        is_upcoming=is_upcoming,
        days_since_release=days_since_release,
    )


def _extract_synopsis_from_source_data(source_data: str) -> str:
    """Extract the Synopsis block from formatted source_data (or return source_data if unformatted)."""
    txt = str(source_data or "")
    m = re.search(r"(?:^|\n)Synopsis:\s*(.*)$", txt, flags=re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else txt.strip()


def _source_line_matches_sources(source_line: str, source_data: str, reject_ellipsis: bool = False) -> bool:
    """Return True when source_line is a real multi-word phrase/line present in source_data."""
    raw = str(source_line or "").strip()
    if reject_ellipsis and ("..." in raw or "…" in raw):
        return False
    norm_line = " ".join(re.sub(r"[^\w\s]", " ", raw.lower()).split())
    if not norm_line or norm_line in {"none", "n a", "null", "unknown"}:
        return False
    if len(norm_line.split()) < 2 or len(norm_line) < 8:
        return False
    norm_sources = " ".join(re.sub(r"[^\w\s]", " ", str(source_data or "").lower()).split())
    return norm_line in norm_sources


def verify_claims_against_source_lines(
    items: list[dict[str, Any]],
    source_data: str = "",
) -> dict[str, tuple[bool, str]]:
    """Batch Gemini verifier: verify multiple hook/question claims against their source_lines in ONE call.

    Each item in `items` has: {"id": str, "claim": str, "source_line": str, "is_question": bool}.
    Returns {id: (supported, reason)}.
    """
    results: dict[str, tuple[bool, str]] = {}
    pending: list[dict[str, Any]] = []
    for raw in items:
        cid = str(raw.get("id") or "")
        c = str(raw.get("claim") or "").strip()
        s_line = str(raw.get("source_line") or "").strip()
        is_q = bool(raw.get("is_question", False))
        if not c or not s_line:
            results[cid] = (False, "missing claim or source_line")
            continue
        if source_data and not _source_line_matches_sources(s_line, source_data):
            results[cid] = (False, "source_line not found in source_data")
            continue
        pending.append({"id": cid, "claim": c, "source_line": s_line, "is_question": is_q})

    if not pending:
        return results
    if not get_gemini_keys():
        for p in pending:
            results[p["id"]] = (False, "no GEMINI_API_KEY configured for claim verifier")
        return results

    payload = [
        {
            "id": p["id"],
            "type": "opinion_comment_question" if p["is_question"] else "hook_or_factual_claim",
            "claim": p["claim"],
            "source_line": p["source_line"],
        }
        for p in pending
    ]
    prompt = (
        "You are a strict literal claim-to-source-line verifier.\n"
        "Verify EVERY item below independently against its own SOURCE LINE.\n"
        f"ITEMS:\n{json.dumps(payload, ensure_ascii=False)}\n\n"
        "RULES:\n"
        "- For type 'opinion_comment_question': do NOT reject for asking an opinion, hypothetical choice, or viewer take "
        "(e.g., 'Would you...', 'Which side...', 'Hero or villain?'). Check ONLY the factual claims or factual premises stated or presupposed in it.\n"
        "- For every item, REJECT (supported=false) if the claim:\n"
        "  1. Invents a motive, purpose, or 'just to ...' goal not in its SOURCE LINE "
        "(e.g. claiming 'just to pilot a warship' when the source line only says 'wakes up inside a sci-fi game').\n"
        "  2. Changes, exaggerates, or contradicts any detail in its SOURCE LINE.\n"
        "  3. Adds unsupported facts not present in its SOURCE LINE.\n"
        "- A question form IS supported if its factual premise matches its SOURCE LINE (or if it is a pure opinion question with no false factual claims).\n"
        'Return ONLY valid JSON: {"results": [{"id": "...", "supported": true/false, "reason": "short specific reason"}]}'
    )
    res = _call_gemini_json(prompt, tag="ClaimVerifyBatch", temperature=0.0, max_output_tokens=700)
    if not isinstance(res, dict):
        for p in pending:
            results[p["id"]] = (False, "claim verifier unavailable")
        return results
    raw_list = res.get("results")
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw_list, list):
        for entry in raw_list:
            if isinstance(entry, dict) and entry.get("id") is not None:
                by_id[str(entry["id"])] = entry
    for p in pending:
        entry = by_id.get(p["id"])
        if entry is None:
            results[p["id"]] = (False, "claim verifier omitted item")
        else:
            sup = bool(entry.get("supported", False))
            rsn = str(entry.get("reason") or ("supported" if sup else "unsupported")).strip()
            results[p["id"]] = (sup, rsn)
    return results


def verify_claim_against_source_line(
    claim: str,
    source_line: str,
    source_data: str = "",
    is_question: bool = False,
) -> tuple[bool, str]:
    """Verify a single claim against its source_line via the batch verifier."""
    out = verify_claims_against_source_lines(
        [{"id": "0", "claim": claim, "source_line": source_line, "is_question": is_question}],
        source_data=source_data,
    )
    return out.get("0", (False, "claim verifier unavailable"))


def fact_check_script(
    script_meta: dict[str, Any],
    source_data: str,
    recent_scripts: list[str] | None = None,
    user_take: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Separate Gemini call to fact-check script against source data, recent scripts, and takes.json rules."""
    beats = script_meta.get("beats") or []
    full_text = " ".join(str(b.get("display_text") or "") for b in beats).strip()
    verdict_txt = str(script_meta.get("verdict") or "").strip()
    start_txt = str(script_meta.get("where_to_start") or "").strip()
    yt_title = str(script_meta.get("youtube_title") or "").strip()
    yt_desc = str(script_meta.get("youtube_description") or "").strip()
    combined = f"{full_text} {verdict_txt} {start_txt} {yt_title} {yt_desc}"

    ok_fp, fp_reason = _check_no_unverified_first_person(combined, user_take=user_take)
    if not ok_fp:
        return {"pass": False, "checked": True, "reason": fp_reason, "issues": [fp_reason]}

    if not verdict_txt or len(verdict_txt) < 10:
        msg = "missing natural verdict"
        return {"pass": False, "checked": True, "reason": msg, "issues": [msg]}

    if not get_gemini_keys():
        return {"pass": False, "checked": False, "reason": "no GEMINI_API_KEY configured for fact-check", "issues": ["unchecked"]}

    recent_block = "\n".join(f"- {s[:240]}" for s in (recent_scripts or [])[-15:]) or "(none)"
    take_str = json.dumps(user_take, ensure_ascii=False) if user_take else "(none)"
    thumb_hook = str(script_meta.get("thumbnail_hook") or "").strip()
    hook_banner = str(script_meta.get("hook_banner") or "").strip()
    first_line = str((beats[0] if beats else {}).get("display_text") or "").strip()
    comment_question = str(
        script_meta.get("question")
        or (beats[4].get("display_text") if len(beats) >= 5 else "")
        or ""
    ).strip()
    prompt = (
        "You are a strict FACT-CHECKER for KomaVelt anime/donghua Shorts (facts only — do NOT check hook word count, format, or question marks).\n"
        f"SOURCE DATA:\n{source_data}\n\n"
        f"USER TAKE (takes.json):\n{take_str}\n\n"
        f"RECENT SCRIPTS (reject repeats or close paraphrases):\n{recent_block}\n\n"
        "SCRIPT TO CHECK:\n"
        f"Title: {yt_title}\n"
        f"Thumbnail Hook: {thumb_hook}\n"
        f"On-screen Hook: {hook_banner}\n"
        f"First Line (Beat 1): {first_line}\n"
        f"Comment Question: {comment_question}\n"
        f"Description: {yt_desc}\n"
        f"Verdict: {verdict_txt}\n"
        f"Where to start: {start_txt}\n"
        f"Narration: {full_text}\n\n"
        "REJECT (pass=false) if ANY of the following is true:\n"
        "1. Any claim, number, episode/chapter count, rating, release date, character name, power, or plot/ending detail is invented or NOT explicitly supported by SOURCE DATA.\n"
        "2. ANY factual claim, premise, cause, motive, setting, action, or outcome in the Hook (Thumbnail Hook / On-screen Hook / Beat 1) OR in the Comment Question does NOT match an explicit line in SOURCE DATA (e.g., inventing a motive or swapping 'wakes up inside a game' for 'to pilot a warship'). Note: Do NOT reject an opinion question for asking a hypothetical/viewer take; check ONLY the factual claims in it.\n"
        "3. It repeats or closely paraphrases any entry in RECENT SCRIPTS.\n"
        "4. It says 'I watched' or 'I read' (or similar first-person viewing/reading claim) when not present in USER TAKE.\n"
        "5. It is missing a clear verdict/recommendation or 'where to start' guidance.\n"
        "6. The source data says Score or Episodes is N/A (unreleased), yet the script or thumbnail mentions a rating percentage or episode count.\n\n"
        "Set script_pass=true if the title, verdict, where_to_start, and narration body (excluding Beat 1 hook and Beat 5 comment question) have zero false/invented claims, repeats, or missing required rules. A problem with the Hook (Thumbnail Hook / On-screen Hook / Beat 1) or Comment Question MUST ONLY set hook_ok=false or question_ok=false — NEVER set script_pass=false for a hook or question issue.\n"
        "For hook_source_line and question_source_line, copy the EXACT verbatim line/sentence from the Synopsis in SOURCE DATA (not metadata, not joined with '...') that proves every claim in the hook and comment question (or \"\" if unsupported).\n"
        'Return ONLY valid JSON: {"pass": true/false, "script_pass": true/false, "hook_ok": true/false, "question_ok": true/false, "reason": "short summary", "issues": ["..."], "hook_source_line": "...", "question_source_line": "..."}'
    )
    data = _call_gemini_json(prompt, tag="FactCheck", temperature=0.1, max_output_tokens=500)
    if data is None:
        return {
            "pass": False,
            "checked": False,
            "script_pass": False,
            "hook_ok": False,
            "question_ok": False,
            "reason": "Gemini fact-check failed or quota exhausted",
            "issues": ["fact_check_unavailable"],
        }
    passed = bool(data.get("pass", False))
    hook_ok = bool(data["hook_ok"]) if "hook_ok" in data else passed
    question_ok = bool(data["question_ok"]) if "question_ok" in data else passed
    if "script_pass" in data:
        script_pass = bool(data["script_pass"])
    elif ("hook_ok" in data or "question_ok" in data) and not passed:
        script_pass = True
    else:
        script_pass = passed
    reason = str(data.get("reason") or ("ok" if passed else "rejected by fact-checker")).strip()
    issues = [str(i) for i in (data.get("issues") if isinstance(data.get("issues"), list) else [])]
    if not script_pass and (not hook_ok or not question_ok):
        combined_err = f"{reason} {' '.join(issues)}".lower()
        body_markers = ("beat 2", "beat 3", "beat 4", "verdict", "where to start", "where_to_start", "narration", "description", "title", "false_claim", "false claim", "episode count", "rating", "i watched", "i read", "repeat")
        hook_markers = ("hook", "question", "rule 6", "beat 1", "first line", "thumbnail", "on-screen")
        if any(hm in combined_err for hm in hook_markers) and not any(bm in combined_err for bm in body_markers):
            script_pass = True
    hook_src = str(data.get("hook_source_line") or "").strip()
    q_src = str(data.get("question_source_line") or "").strip()
    hook_claim = first_line or thumb_hook or hook_banner
    is_backup_hook = hook_claim.strip().lower() == SAFE_FALLBACK_HOOK.lower()
    is_backup_q = comment_question.strip().lower() == SAFE_FALLBACK_QUESTION.lower()
    if is_backup_hook and not hook_ok and script_pass:
        hook_ok = True
    if is_backup_q and not question_ok and script_pass:
        question_ok = True
    if script_pass and hook_ok and question_ok and not passed:
        passed = True
        reason = "ok"
    synopsis_only = _extract_synopsis_from_source_data(source_data)
    verify_batch: list[dict[str, Any]] = []
    if passed and hook_claim and not is_backup_hook:
        if hook_master._METADATA_LINE_RE.match(hook_src) or not _source_line_matches_sources(hook_src, synopsis_only, reject_ellipsis=True):
            passed = False
            hook_ok = False
            reason = "hook claim does not match any synopsis source line"
            issues.append(reason)
        else:
            verify_batch.append({"id": "hook", "claim": hook_claim, "source_line": hook_src, "is_question": False})
    if passed and comment_question and not is_backup_q:
        if not _source_line_matches_sources(q_src, source_data, reject_ellipsis=True):
            passed = False
            question_ok = False
            reason = "comment question claim does not match any source line"
            issues.append(reason)
        else:
            verify_batch.append({"id": "question", "claim": comment_question, "source_line": q_src, "is_question": True})
    if verify_batch:
        v_res = verify_claims_against_source_lines(verify_batch, source_data=source_data)
        reasons_v: list[str] = []
        if "hook" in v_res and not v_res["hook"][0]:
            passed = False
            hook_ok = False
            r_h = f"hook claim not supported by source line: {v_res['hook'][1]}"
            reasons_v.append(r_h)
            issues.append(r_h)
        if "question" in v_res and not v_res["question"][0]:
            passed = False
            question_ok = False
            r_q = f"comment question not supported by source line: {v_res['question'][1]}"
            reasons_v.append(r_q)
            issues.append(r_q)
        if reasons_v:
            reason = "; ".join(reasons_v)
    print(
        f"[FactCheck] '{script_meta.get('title', '')}' -> pass={passed} ({reason}) | "
        f"hook_source_line={hook_src!r} | question_source_line={q_src!r}"
    )
    return {
        "pass": passed,
        "checked": True,
        "script_pass": script_pass,
        "hook_ok": hook_ok,
        "question_ok": question_ok,
        "reason": reason,
        "issues": issues,
        "hook_source_line": hook_src if (passed and hook_ok) else "",
        "question_source_line": q_src if (passed and question_ok) else "",
    }


SAFE_FALLBACK_HOOK = "Should this be on your watchlist?"
SAFE_FALLBACK_SCREEN_TEXT = "WORTH WATCHING?"
SAFE_FALLBACK_QUESTION = "Would you watch this or skip it?"


def resolve_hook_question_fact_check(script_meta: dict[str, Any], fc_res: dict[str, Any]) -> dict[str, Any]:
    """When only the hook or question fails fact-check, swap to the next verified one or a plain safe one (0 extra calls)."""
    if not fc_res.get("checked") or fc_res.get("pass"):
        return fc_res
    if not fc_res.get("script_pass", False):
        return fc_res

    beats = script_meta.get("beats") or []
    rounds = ((script_meta.get("hook_judge") or {}).get("rounds")) or []
    phonetic_map = script_meta.get("phonetic_map") or {}
    changed: list[str] = []

    if not fc_res.get("hook_ok", True):
        bad_hook = str((beats[0] if beats else {}).get("display_text") or script_meta.get("thumbnail_hook") or "").strip().lower()
        verified_hooks = [
            h for r in rounds for h in (r.get("hooks") or [])
            if h.get("valid") and str(h.get("text") or "").strip()
            and str(h.get("text") or "").strip().lower() != bad_hook
        ]
        if not verified_hooks:
            for c in (script_meta.get("hook_master_ranked") or []):
                txt = str(c.get("spoken_hook") or "").strip()
                if txt and txt.lower() != bad_hook:
                    verified_hooks.append({
                        "text": txt,
                        "pattern": str(c.get("archetype_id") or "hook_master"),
                        "screen_text": str(c.get("screen_text") or "").strip(),
                        "score": int(c.get("score") or 0),
                    })
        verified_hooks.sort(key=lambda x: int(x.get("score") or 0), reverse=True)
        chosen_h = verified_hooks[0] if verified_hooks else {
            "text": SAFE_FALLBACK_HOOK,
            "pattern": "safe_fallback",
            "screen_text": SAFE_FALLBACK_SCREEN_TEXT,
        }
        new_hook = str(chosen_h["text"]).strip()
        if beats:
            beats[0]["display_text"] = new_hook
            beats[0]["spoken_text"] = _apply_pronunciation_map(new_hook, phonetic_map)
        if chosen_h.get("screen_text"):
            screen_up = str(chosen_h["screen_text"]).strip().upper()
            script_meta["thumbnail_hook"] = screen_up
            script_meta["hook_banner"] = screen_up
            script_meta["hook_master_winner"] = chosen_h
        else:
            script_meta["thumbnail_hook"] = new_hook
            script_meta["hook_banner"] = new_hook.upper()
        if chosen_h.get("pattern"):
            script_meta["hook_pattern"] = chosen_h["pattern"]
        changed.append(f"hook->{'next_verified' if verified_hooks else 'safe_plain'}:{new_hook!r}")
        print(f"[FactCheck] Hook failed verification; using {'next verified' if verified_hooks else 'plain safe'} hook: {new_hook!r}")

    if not fc_res.get("question_ok", True):
        bad_q = str(script_meta.get("question") or (beats[4].get("display_text") if len(beats) >= 5 else "") or "").strip().lower()
        verified_qs = [
            q for r in rounds for q in (r.get("questions") or [])
            if q.get("valid") and str(q.get("text") or "").strip()
            and str(q.get("text") or "").strip().lower() != bad_q
        ]
        verified_qs.sort(key=lambda x: int(x.get("score") or 0), reverse=True)
        new_q = str(verified_qs[0]["text"]).strip() if verified_qs else SAFE_FALLBACK_QUESTION
        if len(beats) >= 5:
            beats[4]["display_text"] = new_q
            beats[4]["spoken_text"] = _apply_pronunciation_map(new_q, phonetic_map)
        script_meta["question"] = new_q
        changed.append(f"question->{'next_verified' if verified_qs else 'safe_plain'}:{new_q!r}")
        print(f"[FactCheck] Question failed verification; using {'next verified' if verified_qs else 'plain safe'} question: {new_q!r}")

    if changed:
        out = dict(fc_res)
        out["pass"] = True
        out["hook_ok"] = True
        out["question_ok"] = True
        out["reason"] = f"ok (recovered {'; '.join(changed)})"
        return out
    return fc_res


_THEATER_WAIT_RE = re.compile(
    r"\b(?:in\s+)?theaters?\s+or\s+(?:wait|streaming)\b|\btheater\s+or\s+wait\b|\bwait\s+for\s+streaming\b",
    re.IGNORECASE,
)


def _prefilter_hook_candidates(candidates: list[Any], title: str = "") -> list[dict[str, str]]:
    """Filter hook candidates before scoring (3-13w statement or question, no title/banned starts)."""
    out: list[dict[str, str]] = []
    for c in candidates or []:
        if isinstance(c, dict):
            txt = strip_stage_tags(str(c.get("text") or "")).strip()
            pat = str(c.get("pattern") or "conflict").strip().lower()
        else:
            txt = strip_stage_tags(str(c or "")).strip()
            pat = "conflict"
        if not txt:
            continue
        words = [w for w in txt.split() if w]
        if not (3 <= len(words) <= 13):
            continue
        if _hook_starts_with_title(txt, title) or any(txt.lower().startswith(b) for b in _BANNED_HOOK_PHRASES):
            continue
        if re.search(r"\bI(?:'ve| have)?\s+(?:watched|read|seen)\b", txt, re.IGNORECASE):
            continue
        out.append({"text": txt, "pattern": pat})
    return out


def _prefilter_question_candidates(candidates: list[Any]) -> list[str]:
    """Filter comment questions before scoring (throw out 'theater or wait?', unverified, >14w)."""
    out: list[str] = []
    for q in candidates or []:
        raw = q.get("text") if isinstance(q, dict) else q
        txt = strip_stage_tags(str(raw or "")).strip()
        if not txt or not txt.endswith("?"):
            continue
        if _THEATER_WAIT_RE.search(txt):
            continue
        if re.search(r"\bI(?:'ve| have)?\s+(?:watched|read|seen)\b", txt, re.IGNORECASE):
            continue
        if len([w for w in txt.split() if w]) > 14:
            continue
        out.append(txt)
    return out


def _judge_hooks_and_questions_once(
    hooks: list[dict[str, str]],
    questions: list[str],
    source_data: str,
    title: str = "",
) -> dict[str, Any]:
    """Separate Gemini judge call scoring hooks (keep watching) and questions (open comments) 1-10."""
    hook_payload = [
        {"index": i, "spoken_hook": h["text"], **({"screen_text": h["screen_text"]} if h.get("screen_text") else {}), **({"source_line": h["source_line"]} if h.get("source_line") else {})}
        for i, h in enumerate(hooks)
    ]
    prompt = f"""You are a strict, independent Short retention & comment-engagement judge.
Series: {title}
VERIFIED SOURCE DATA (ONLY these facts are true):
{source_data or '(none)'}

HOOK CANDIDATES (spoken_hook can be a 6-13 word statement or question; screen_text is 2-5 words):
{json.dumps(hook_payload, ensure_ascii=False)}

COMMENT QUESTION CANDIDATES:
{json.dumps(questions, ensure_ascii=False)}

RULES (FOLLOW STRICTLY):
1. BEFORE SCORING, THROW OUT (set "valid": false, "score": 0, "source_line": "") any hook or question that:
   - Makes ANY factual claim, premise, cause, motive, setting, action, or outcome NOT explicitly supported by a line in VERIFIED SOURCE DATA (never invent motives or swap details). Do NOT reject a hook for being a statement instead of a question or for being 6-13 words. For comment questions, do NOT reject opinion/hypothetical phrasing (e.g. "Would you...", "Which side..."); check ONLY the factual claims in them.
   - Contains an ending/plot spoiler.
   - Asks "theater or wait?" or any "theaters vs streaming/wait" variant.
2. For EVERY valid hook, copy the EXACT verbatim line/sentence from the Synopsis in VERIFIED SOURCE DATA (never metadata like Format/Status/Genres, and never lines joined with "...") into "source_line". For EVERY valid question, copy the EXACT verbatim line from VERIFIED SOURCE DATA into "source_line". If no line matches every claim, set "valid": false, "score": 0, "source_line": "".
3. HOOK TEST (score 1-10 for valid hooks):
   Ask ONLY: "Do I have to keep watching?"
4. QUESTION TEST (the ONLY score for valid questions, 1-10):
   Ask: "Does this invite viewers to share their own opinion in the comments, and make me curious to read what others said?"

Return ONLY valid JSON:
{{
  "hooks": [{{"index": 0, "valid": true, "source_line": "exact verbatim line from Synopsis", "reason": "short reason", "score": 8}}],
  "questions": [{{"index": 0, "valid": true, "source_line": "exact verbatim line from VERIFIED SOURCE DATA", "reason": "short reason", "score": 8}}],
  "winner_hook_index": 0,
  "winner_question_index": 0
}}"""
    return _call_gemini_json(prompt, tag="HookJudge", temperature=0.1, max_output_tokens=1024) or {}


def _regenerate_hooks_or_questions(
    need_hooks: bool,
    need_questions: bool,
    source_data: str,
    title: str,
    recent_hook_patterns: list[str] | None = None,
    retry_num: int = 1,
    hm_category: str = "jp_anime",
    hm_rules: dict[str, Any] | None = None,
    hm_history: list[dict[str, Any]] | None = None,
    hm_allowed_archetypes: list[str] | None = None,
    synopsis: str = "",
) -> tuple[list[dict[str, Any]], list[str]]:
    """Generate Hook Master hooks and/or comment questions when prior round scored < 8."""
    rules = hm_rules if hm_rules is not None else hook_master.load_hook_rules()
    history = hm_history if hm_history is not None else hook_master.load_hook_history()
    allowed = hm_allowed_archetypes if hm_allowed_archetypes is not None else hook_master.pick_allowed_archetypes(rules, history, hm_category)
    arch_str = ", ".join(allowed) if allowed else "hidden_foreshadow"
    eff_synopsis = synopsis or _extract_synopsis_from_source_data(source_data)

    if need_hooks and hook_master.is_synopsis_too_thin(eff_synopsis):
        need_hooks = False

    hook_block = ""
    if need_hooks:
        hook_block = (
            f'HOOK MASTER CANDIDATES (generate 5 structured options in "hook_master_candidates"):\n'
            f'- Category: {hm_category}. Allowed archetype_id values (use ONLY these): {arch_str}\n'
            f'- Each candidate MUST have: "archetype_id", "spoken_hook" (6-13 words, statement or question, no "..." or mid-sentence "!"), '
            f'"screen_text" (2-5 punchy words, NOT a verbatim copy of spoken_hook), '
            f'"entity_named" (concrete named character/artifact/place from Synopsis, ideally in first 5 words of spoken_hook), '
            f'"source_line" (EXACT verbatim substring from Synopsis ONLY — NEVER metadata and NEVER joined with "...").\n'
        )
    q_block = ""
    if need_questions:
        q_block = (
            'COMMENT QUESTIONS (generate 3 escalating strings in "question_candidates"):\n'
            '- Each under 14 words, ending in "?", inviting viewers to share their own opinion/take in comments.\n'
        )

    prompt = f"""Write stronger replacements for '{title}' using ONLY VERIFIED SOURCE DATA (retry {retry_num}/2).
VERIFIED SOURCE DATA:
{source_data or '(none)'}

{hook_block}{q_block}
Rules:
- Use ONLY verified facts. Zero spoilers, zero false claims, NEVER "theater or wait?".
Return ONLY JSON:
{{
  "hook_master_candidates": [{{"archetype_id": "{allowed[0] if allowed else 'hidden_foreshadow'}", "spoken_hook": "...", "screen_text": "...", "entity_named": "...", "source_line": "..."}}],
  "question_candidates": ["...", "...", "..."]
}}"""
    res = _call_gemini_json(prompt, tag="HookJudgeRetry", temperature=0.7, max_output_tokens=1200) or {}
    h: list[dict[str, Any]] = []
    if need_hooks:
        raw_hm = res.get("hook_master_candidates")
        if raw_hm is not None:
            parsed_hm = hook_master.parse_candidates(raw_hm)
            ranked_hm = hook_master.rank_candidates(
                parsed_hm,
                rules,
                history=history,
                allowed_archetypes=allowed,
                synopsis=eff_synopsis,
                title=title,
            )
            h = [
                {
                    "text": str(c.get("spoken_hook") or "").strip(),
                    "pattern": str(c.get("archetype_id") or "hook_master").strip(),
                    "screen_text": str(c.get("screen_text") or "").strip(),
                    "source_line": str(c.get("source_line") or "").strip(),
                    "hm_score": int(c.get("score") or 0),
                }
                for c in ranked_hm
                if str(c.get("spoken_hook") or "").strip()
            ]
    q = _prefilter_question_candidates(res.get("question_candidates") or []) if need_questions else []
    return h, q


def _scores_escalating(records: list[dict[str, Any]]) -> bool | None:
    """Return True if valid scores strictly increase across candidates (1 < 2 < 3), False if not, None if <2 valid."""
    valid_scores = [int(r.get("score") or 0) for r in records if r.get("valid")]
    if len(valid_scores) < 2:
        return None
    return all(valid_scores[i] < valid_scores[i + 1] for i in range(len(valid_scores) - 1))


def judge_and_select_hooks_questions(
    script_meta: dict[str, Any],
    source_data: str,
    title: str = "",
    recent_hook_patterns: list[str] | None = None,
    min_score: int = 8,
    max_retries: int = 1,
) -> dict[str, Any]:
    """Judge 3 hooks & 3 questions in a separate call; verify all in 1 batch call per round; retry once if <8."""
    beats = script_meta.get("beats") or []
    hm_ranked = script_meta.get("hook_master_ranked") or []
    if hm_ranked:
        hooks = [
            {
                "text": str(c.get("spoken_hook") or "").strip(),
                "pattern": str(c.get("archetype_id") or "hook_master").strip(),
                "screen_text": str(c.get("screen_text") or "").strip(),
                "source_line": str(c.get("source_line") or "").strip(),
                "hm_score": int(c.get("score") or 0),
            }
            for c in hm_ranked
            if str(c.get("spoken_hook") or "").strip()
        ]
    else:
        hooks = _prefilter_hook_candidates(script_meta.get("hook_candidates") or [], title)
        if not hooks and beats:
            hooks = _prefilter_hook_candidates([{"text": beats[0].get("display_text", ""), "pattern": script_meta.get("hook_pattern") or "conflict"}], title)
        if not hooks and beats:
            hooks = [{"text": strip_stage_tags(str(beats[0].get("display_text") or "")), "pattern": str(script_meta.get("hook_pattern") or "conflict")}]

    raw_q_cands = list(script_meta.get("question_candidates") or [])
    if not raw_q_cands and len(beats) >= 5 and beats[4].get("display_text"):
        raw_q_cands.append(beats[4]["display_text"])
    questions = _prefilter_question_candidates(raw_q_cands)
    if not questions and len(beats) >= 5 and beats[4].get("display_text"):
        q_fb = strip_stage_tags(str(beats[4]["display_text"])).strip()
        if not _THEATER_WAIT_RE.search(q_fb):
            questions = [q_fb]

    best_hook = {"text": hooks[0]["text"] if hooks else "", "pattern": hooks[0]["pattern"] if hooks else "conflict", "score": 0, "reason": "default", "source_line": hooks[0].get("source_line", "") if hooks else ""}
    best_question = {"text": questions[0] if questions else "", "score": 0, "reason": "default", "source_line": ""}
    rounds_log: list[dict[str, Any]] = []

    hm_category = str(script_meta.get("hook_master_category") or "jp_anime")
    hm_allowed = script_meta.get("hook_master_allowed_archetypes")
    synopsis_only = str(script_meta.get("synopsis") or _extract_synopsis_from_source_data(source_data))
    hm_active_meta = bool("hook_master_category" in script_meta)

    cur_hooks, cur_questions = hooks, questions
    last_h_esc: bool | None = None
    last_q_esc: bool | None = None
    for attempt in range(max_retries + 1):
        need_h = best_hook["score"] < min_score and not (hm_active_meta and not hm_ranked)
        need_q = best_question["score"] < min_score
        if attempt > 0:
            if not (need_h or need_q):
                break
            new_h, new_q = _regenerate_hooks_or_questions(
                need_hooks=need_h,
                need_questions=need_q,
                source_data=source_data,
                title=title,
                recent_hook_patterns=recent_hook_patterns,
                retry_num=attempt,
                hm_category=hm_category,
                hm_allowed_archetypes=hm_allowed,
                synopsis=synopsis_only,
            )
            if need_h and new_h:
                cur_hooks = new_h
            if need_q and new_q:
                cur_questions = new_q

        jres = _judge_hooks_and_questions_once(cur_hooks, cur_questions, source_data, title=title)
        to_verify: list[dict[str, Any]] = []
        hook_candidates_meta: list[tuple[int, bool, str, str, int]] = []
        for pos, item in enumerate(jres.get("hooks") or []):
            idx = int(item.get("index", pos))
            if 0 <= idx < len(cur_hooks):
                item_src = str(item.get("source_line") or "").strip()
                cand_src = str(cur_hooks[idx].get("source_line") or "").strip()
                hook_match_target = synopsis_only if hm_active_meta else source_data
                if item_src and not hook_master._METADATA_LINE_RE.match(item_src) and _source_line_matches_sources(item_src, hook_match_target, reject_ellipsis=True):
                    src_line = item_src
                elif cand_src and not hook_master._METADATA_LINE_RE.match(cand_src) and _source_line_matches_sources(cand_src, hook_match_target, reject_ellipsis=True):
                    src_line = cand_src
                else:
                    src_line = ""
                raw_valid = bool(item.get("valid", True))
                matched = raw_valid and bool(src_line)
                reason = str(item.get("reason") or "")
                if raw_valid and not matched:
                    reason = (reason + " (missing/unmatched source_line)").strip()
                elif matched:
                    to_verify.append({"id": f"h_{idx}", "claim": cur_hooks[idx]["text"], "source_line": src_line, "is_question": False})
                    if cur_hooks[idx].get("screen_text"):
                        to_verify.append({"id": f"hs_{idx}", "claim": cur_hooks[idx]["screen_text"], "source_line": src_line, "is_question": False})
                hook_candidates_meta.append((idx, matched, src_line, reason, int(item.get("score") or 0)))

        q_candidates_meta: list[tuple[int, bool, str, str, int]] = []
        for pos, item in enumerate(jres.get("questions") or []):
            idx = int(item.get("index", pos))
            if 0 <= idx < len(cur_questions):
                src_line = str(item.get("source_line") or "").strip()
                raw_valid = bool(item.get("valid", True))
                matched = raw_valid and _source_line_matches_sources(src_line, source_data, reject_ellipsis=True)
                reason = str(item.get("reason") or "")
                if raw_valid and not matched:
                    reason = (reason + " (missing/unmatched source_line)").strip()
                elif matched:
                    to_verify.append({"id": f"q_{idx}", "claim": cur_questions[idx], "source_line": src_line, "is_question": True})
                q_candidates_meta.append((idx, matched, src_line, reason, int(item.get("score") or 0)))

        batch_verified = verify_claims_against_source_lines(to_verify, source_data=source_data) if to_verify else {}

        h_scores: list[dict[str, Any]] = []
        for idx, matched, src_line, reason, raw_sc in hook_candidates_meta:
            valid = matched
            if valid:
                ok_v, v_reason = batch_verified.get(f"h_{idx}", (False, "missing verification"))
                if ok_v and cur_hooks[idx].get("screen_text"):
                    ok_sc, sc_reason = batch_verified.get(f"hs_{idx}", (False, "missing screen_text verification"))
                    if not ok_sc:
                        ok_v, v_reason = False, f"screen_text unsupported: {sc_reason}"
                if not ok_v:
                    valid = False
                    reason = (reason + f" (unsupported by source_line: {v_reason})").strip()
            if not valid:
                print(
                    f"[HookJudge] Rejected hook candidate #{idx + 1} for '{title}' "
                    f"(round {attempt}, pattern={cur_hooks[idx].get('pattern')!r}, "
                    f"hook={cur_hooks[idx]['text']!r}): {reason or 'rejected'}"
                )
            sc = raw_sc if valid else 0
            rec = {
                "text": cur_hooks[idx]["text"],
                "pattern": cur_hooks[idx]["pattern"],
                "valid": valid,
                "score": sc,
                "reason": reason,
                "source_line": src_line if valid else "",
            }
            if cur_hooks[idx].get("screen_text"):
                rec["screen_text"] = cur_hooks[idx]["screen_text"]
            h_scores.append(rec)
            if valid and sc > best_hook["score"]:
                best_hook = rec

        q_scores: list[dict[str, Any]] = []
        for idx, matched, src_line, reason, raw_sc in q_candidates_meta:
            valid = matched
            if valid:
                ok_v, v_reason = batch_verified.get(f"q_{idx}", (False, "missing verification"))
                if not ok_v:
                    valid = False
                    reason = (reason + f" (unsupported by source_line: {v_reason})").strip()
            if not valid:
                print(
                    f"[HookJudge] Rejected hook candidate #{idx + 1} for '{title}' "
                    f"(round {attempt}, pattern={cur_hooks[idx].get('pattern')!r}, "
                    f"hook={cur_hooks[idx]['text']!r}): {reason or 'rejected'}"
                )
            sc = raw_sc if valid else 0
            rec = {
                "text": cur_questions[idx],
                "valid": valid,
                "score": sc,
                "reason": reason,
                "source_line": src_line if valid else "",
            }
            q_scores.append(rec)
            if valid and sc > best_question["score"]:
                best_question = rec

        last_h_esc = _scores_escalating(h_scores)
        last_q_esc = _scores_escalating(q_scores)
        rounds_log.append({
            "round": attempt,
            "hooks": h_scores,
            "questions": q_scores,
            "hooks_escalating": last_h_esc,
            "questions_escalating": last_q_esc,
        })
        if best_hook["score"] >= min_score and best_question["score"] >= min_score:
            break

    passed = best_hook["score"] >= min_score and best_question["score"] >= min_score
    print(
        f"[HookJudge] '{title}' -> hook={best_hook['score']}/10 ({best_hook['text']!r}) "
        f"[source_line={best_hook.get('source_line', '')!r}], "
        f"question={best_question['score']}/10 ({best_question['text']!r}) "
        f"[source_line={best_question.get('source_line', '')!r}], "
        f"rounds={len(rounds_log)}, passed>={min_score}={passed}"
    )

    if hm_active_meta and best_hook["score"] == 0:
        best_hook = {
            "text": SAFE_FALLBACK_HOOK,
            "pattern": "safe_fallback",
            "screen_text": SAFE_FALLBACK_SCREEN_TEXT,
            "score": 0,
            "reason": "backup_hook",
            "source_line": "",
        }
    elif str(best_hook.get("text") or "").strip().lower() == SAFE_FALLBACK_HOOK.lower():
        best_hook["screen_text"] = SAFE_FALLBACK_SCREEN_TEXT

    if hm_ranked and not any(r.get("hooks") for r in rounds_log):
        rounds_log = hook_master.build_hook_judge_rounds(hm_ranked)

    phonetic_map = script_meta.get("phonetic_map") or {}
    if best_hook["text"] and beats:
        beats[0]["display_text"] = best_hook["text"]
        beats[0]["spoken_text"] = _apply_pronunciation_map(best_hook["text"], phonetic_map)
        if best_hook.get("screen_text") or hm_ranked:
            sc_txt = str(best_hook.get("screen_text") or (hm_ranked[0].get("screen_text") if hm_ranked else "") or "").strip()
            if sc_txt:
                script_meta["thumbnail_hook"] = sc_txt.upper()
                script_meta["hook_banner"] = sc_txt.upper()
            else:
                script_meta["thumbnail_hook"] = best_hook["text"]
                script_meta["hook_banner"] = best_hook["text"].upper()
        else:
            script_meta["thumbnail_hook"] = best_hook["text"]
            script_meta["hook_banner"] = best_hook["text"].upper()
        script_meta["hook_pattern"] = best_hook.get("pattern") or script_meta.get("hook_pattern") or "conflict"
    if best_question["text"] and len(beats) >= 5:
        beats[4]["display_text"] = best_question["text"]
        beats[4]["spoken_text"] = _apply_pronunciation_map(best_question["text"], phonetic_map)
        script_meta["question"] = best_question["text"]

    script_meta["hook_judge"] = {
        "passed_threshold": passed,
        "min_score": min_score,
        "retries_used": max(0, len(rounds_log) - 1),
        "winner_hook": best_hook,
        "winner_question": best_question,
        "winner_hook_source_line": best_hook.get("source_line", ""),
        "winner_question_source_line": best_question.get("source_line", ""),
        "hooks_escalating": rounds_log[-1].get("hooks_escalating") if rounds_log else None,
        "questions_escalating": rounds_log[-1].get("questions_escalating") if rounds_log else None,
        "rounds": rounds_log,
    }
    return script_meta


def generate_and_fact_check_script(
    title: str,
    genres: str,
    score: int | None,
    synopsis: str,
    media_label: str = "DONGHUA",
    is_movie: bool = False,
    release_date: str = "",
    is_upcoming: bool = False,
    days_since_release: int | None = None,
    source_meta: dict[str, Any] | None = None,
    recent_scripts: list[str] | None = None,
    user_take: dict[str, str] | None = None,
    recent_hook_patterns: list[str] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Generate script and run separate Gemini fact-check; retry once on failure, then fail-closed."""
    source_meta = source_meta or {}
    unreleased = bool(is_upcoming or str(source_meta.get("status") or "").upper() == "NOT_YET_RELEASED")
    eff_score = None if unreleased else score
    eff_eps = None if unreleased else source_meta.get("episodes")
    eff_chaps = None if unreleased else source_meta.get("chapters")
    source_data = (
        f"Title: {title}\n"
        f"Format: {source_meta.get('format') or ('MOVIE' if is_movie else 'TV')}\n"
        f"Status: {source_meta.get('status') or 'N/A'}\n"
        f"Genres: {genres}\n"
        f"Score: {f'{eff_score}%' if eff_score is not None else 'N/A (unreleased)'}\n"
        f"Episodes: {eff_eps or 'N/A'} | Chapters: {eff_chaps or 'N/A'}\n"
        f"Release Date: {release_date or 'N/A'}\n"
        f"Synopsis: {synopsis or 'N/A'}"
    )
    script = generate_short_script(
        title,
        genres,
        score,
        synopsis,
        media_label=media_label,
        is_movie=is_movie,
        release_date=release_date,
        is_upcoming=is_upcoming,
        days_since_release=days_since_release,
        source_meta=source_meta,
        user_take=user_take,
        allow_fallback=False,
        recent_hook_patterns=recent_hook_patterns,
    )
    if not script:
        last_fc = {"pass": False, "checked": False, "reason": "Gemini script generation failed or quota exhausted", "issues": ["script_unavailable"]}
        print(f"[FactCheck] Skipping '{title}': {last_fc['reason']}")
        return None, last_fc

    script = judge_and_select_hooks_questions(
        script,
        source_data,
        title=title,
        recent_hook_patterns=recent_hook_patterns,
    )
    fc = fact_check_script(script, source_data, recent_scripts=recent_scripts, user_take=user_take)
    fc = resolve_hook_question_fact_check(script, fc)
    if fc.get("pass") and fc.get("checked"):
        return script, fc
    print(f"[FactCheck] Failed for '{title}' ({fc.get('reason') or 'failed fact-check'}); skipping video.")
    return None, fc


def build_multipart_tts_contents(beats: list[dict[str, Any]]) -> list[types.Content]:
    """Build 1 single Content payload with N beat Parts carrying speech_metadata.style."""
    parts: list[types.Part] = []
    for idx, beat in enumerate(beats):
        clean_spoken = _strip_inline_directions(str(beat.get("spoken_text") or ""))
        if not clean_spoken:
            continue
        if idx > 0 and not clean_spoken.lower().startswith("<short pause>"):
            clean_spoken = f"<short pause> {clean_spoken}"
        style = str((beat.get("speech_metadata") or {}).get("style") or beat.get("style") or "").strip()
        parts.append(
            types.Part(text=clean_spoken, speech_metadata=types.SpeechMetadata(style=style))
            if style
            else types.Part(text=clean_spoken)
        )
    return [types.Content(role="user", parts=parts)] if parts else []


def _write_trimmed_tts_wav(audio_bytes: bytes, out_wav: Path) -> None:
    raw_tmp = out_wav.with_suffix(".raw.wav")
    if audio_bytes[:4] == b"RIFF":
        raw_tmp.write_bytes(audio_bytes)
    else:
        with wave.open(str(raw_tmp), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(audio_bytes)

    # Trim ONLY leading silence >0.05s (preserve consonant attack) and keep 0.35s tail pad
    r = subprocess.run(
        [
            "ffmpeg", "-i", str(raw_tmp),
            "-af", "silencedetect=noise=-45dB:d=0.05",
            "-f", "null", "-",
        ],
        capture_output=True, text=True,
    )
    starts = [float(x) for x in re.findall(r"silence_start:\s*(\d+(?:\.\d+)?)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*(\d+(?:\.\d+)?)", r.stderr)]
    trim_start = 0.0
    if starts and ends and starts[0] < 0.05 and ends[0] > 0.05:
        trim_start = max(0.0, ends[0] - 0.05)

    filters = []
    if trim_start > 0.0:
        filters.append(f"atrim=start={trim_start:.3f}")
        filters.append("asetpts=PTS-STARTPTS")
    filters.append("apad=pad_dur=0.35")

    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(raw_tmp),
            "-af", ",".join(filters),
            "-ar", str(SAMPLE_RATE), "-ac", "1", str(out_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    raw_tmp.unlink(missing_ok=True)


def _fit_wav_to_max_duration(
    wav_path: Path,
    words: list[dict[str, Any]],
    max_dur: float = 21.5,
    max_limit: float = 22.0,
    max_tempo: float = 1.18,
    tail_pad: float = 0.35,
) -> tuple[float, list[dict[str, Any]]]:
    """Gently speed up slightly-over-limit TTS WAVs via atempo so 22s Shorts limit isn't wasted."""
    cur_dur = _wav_duration(wav_path)
    if cur_dur <= max_limit:
        return cur_dur, words
    target_dur = min(max_dur, max_limit - 0.5)
    tempo = cur_dur / max(target_dur, 12.0)
    if tempo > max_tempo:
        return cur_dur, words
    tmp_wav = wav_path.with_suffix(".fittmp.wav")
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(wav_path),
                "-af", f"atempo={tempo:.4f}",
                "-ar", str(SAMPLE_RATE), "-ac", "1", str(tmp_wav),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.replace(str(tmp_wav), str(wav_path))
    except Exception:
        if tmp_wav.exists():
            tmp_wav.unlink()
        return cur_dur, words

    scaled: list[dict[str, Any]] = []
    for w in words:
        nw = dict(w)
        if "s" in nw:
            nw["s"] = round(float(nw["s"]) / tempo, 3)
        if "e" in nw:
            nw["e"] = round(float(nw["e"]) / tempo, 3)
        scaled.append(nw)
    last_end = float(scaled[-1]["e"]) if scaled else _wav_duration(wav_path)
    new_dur = _ensure_tail_pad(wav_path, last_word_end=last_end, tail_pad=tail_pad)
    print(f"[VoiceEngine] Paced borderline audio {cur_dur:.2f}s -> {new_dur:.2f}s (atempo={tempo:.3f}x)")
    return new_dur, scaled


def _ensure_tail_pad(wav_path: Path, last_word_end: float, tail_pad: float = 0.35) -> float:
    """Ensure master voice WAV ends at >= last_word_end + tail_pad so final words never clip."""
    cur_dur = _wav_duration(wav_path)
    target_min = last_word_end + tail_pad
    if cur_dur >= target_min and cur_dur <= last_word_end + 0.70:
        return cur_dur

    tmp_wav = wav_path.with_suffix(".tailtmp.wav")
    if cur_dur < target_min:
        pad_needed = max(0.05, target_min - cur_dur)
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(wav_path),
                "-af", f"apad=pad_dur={pad_needed:.3f}",
                "-ar", str(SAMPLE_RATE), "-ac", "1", str(tmp_wav),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        trim_to = round(target_min, 3)
        fade_st = max(0.0, trim_to - 0.015)
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(wav_path),
                "-af", f"atrim=start=0:end={trim_to:.3f},asetpts=PTS-STARTPTS,afade=t=out:st={fade_st:.3f}:d=0.015",
                "-ar", str(SAMPLE_RATE), "-ac", "1", str(tmp_wav),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    tmp_wav.replace(wav_path)
    return _wav_duration(wav_path)


def _extract_audio_bytes(resp: Any, model: str) -> bytes:
    for cand in resp.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            inline = getattr(part, "inline_data", None)
            if inline and getattr(inline, "data", None):
                data = inline.data
                return base64.b64decode(data) if isinstance(data, str) else bytes(data)
    raise RuntimeError(f"{model} returned empty audio payload")


_LAST_TTS_FINISH_REASON: str | None = None


def _synth_tts_multipart(
    beats: list[dict[str, Any]],
    out_wav: Path,
    voice_name: str = DEFAULT_VOICE_NAME,
) -> tuple[str, bool]:
    """Synthesize all script beats in 1 single generate_content TTS call.

    Returns ("ok", True), ("fallback_400", False), or ("failed", False).
    """
    global _STICKY_TTS_MODEL, _TTS_RR_IDX, _LAST_TTS_FINISH_REASON
    _LAST_TTS_FINISH_REASON = None
    keys = get_gemini_keys()
    if not keys:
        return ("failed", False)

    contents = build_multipart_tts_contents(beats)
    if not contents:
        return ("failed", False)

    models = _get_tts_model_order()
    tts_config = _build_tts_config(voice_name=voice_name)
    start_idx = _TTS_RR_IDX % len(keys)
    if len(keys) > 1:
        _TTS_RR_IDX = (_TTS_RR_IDX + 1) % len(keys)

    for model in models:
        for offset in range(len(keys)):
            idx0 = (start_idx + offset) % len(keys)
            key_idx = idx0 + 1
            key = keys[idx0]
            if (model, key_idx) in _EXHAUSTED_MODEL_KEYS:
                continue
            for attempt in range(len(_BACKOFF_503_SEC) + 1):
                try:
                    _pace_gemini_call(is_tts=True, key_idx=key_idx)
                    _QUOTA_STATS["tts_calls"] += 1
                    _QUOTA_STATS["keys_used"].add(key_idx)
                    client = _make_client(key)
                    resp = client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=tts_config,
                    )
                    for cand in getattr(resp, "candidates", []) or []:
                        fr = getattr(cand, "finish_reason", None)
                        if fr is not None:
                            _LAST_TTS_FINISH_REASON = str(fr)
                    audio_bytes = _extract_audio_bytes(resp, model)
                    _write_trimmed_tts_wav(audio_bytes, out_wav)
                    if model != _STICKY_TTS_MODEL:
                        _STICKY_TTS_MODEL = model
                        if model != TTS_PRIMARY_MODEL:
                            print(f"[VoiceEngine] Sticky TTS fallback activated: {model}")
                    return ("ok", True)
                except Exception as err:
                    if _is_400_invalid_argument(err):
                        print(f"[TTS] Multi-part speech_metadata rejected (400) on {model} -> falling back to per-beat TTS")
                        return ("fallback_400", False)
                    if _is_daily_quota_429(err):
                        _EXHAUSTED_MODEL_KEYS.add((model, key_idx))
                        print(f"[TTS] key#{key_idx} daily quota exhausted (429) on {model} -> skipping for rest of run; switching to next key")
                        break
                    if _is_rate_limit(err):
                        retry_s = _extract_retry_delay_sec(err)
                        wait_s = min(retry_s + 0.5, 15.0) if (retry_s is not None and retry_s <= 15.0 and len(keys) == 1) else 1.5
                        print(f"[TTS] key#{key_idx} rate-limited (429) on {model} -> rotating key ({wait_s:.1f}s)")
                        time.sleep(wait_s)
                        break
                    if _is_503_unavailable(err) and attempt < len(_BACKOFF_503_SEC):
                        wait_s = _sleep_503_backoff(attempt)
                        print(f"[TTS] {model} key#{key_idx} 503 unavailable -> backing off {wait_s}s")
                        continue
                    if _is_http_or_sdk_error(err):
                        print(f"[TTS] {model} key#{key_idx} error: {_format_sdk_error(err)[:160]}")
                    else:
                        print(f"[VoiceEngine] TTS multipart warning ({model}, key #{key_idx}): {_format_sdk_error(err)[:160]}")
                    if _is_model_unavailable_error(err):
                        break
                    break
    return ("failed", False)


def _synth_tts_beat(
    spoken_text: str,
    style: str,
    out_wav: Path,
    voice_name: str = DEFAULT_VOICE_NAME,
) -> bool:
    """Synthesize one beat via Gemini 3.8 Studio TTS (with sticky fallback) and trim silences safely."""
    global _STICKY_TTS_MODEL
    keys = get_gemini_keys()
    if not keys:
        return False

    clean_spoken = _strip_inline_directions(spoken_text)
    if not clean_spoken:
        return False

    part = (
        types.Part(text=clean_spoken, speech_metadata=types.SpeechMetadata(style=style))
        if style
        else types.Part(text=clean_spoken)
    )
    contents = [types.Content(role="user", parts=[part])]
    models = _get_tts_model_order()
    tts_config = _build_tts_config(voice_name=voice_name)

    for model in models:
        for key_idx, key in enumerate(keys, start=1):
            if (model, key_idx) in _EXHAUSTED_MODEL_KEYS:
                continue
            for attempt in range(len(_BACKOFF_503_SEC) + 1):
                try:
                    _pace_gemini_call(is_tts=True, key_idx=key_idx)
                    _QUOTA_STATS["tts_calls"] += 1
                    _QUOTA_STATS["keys_used"].add(key_idx)
                    client = _make_client(key)
                    resp = client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=tts_config,
                    )
                    for cand in getattr(resp, "candidates", []) or []:
                        fr = getattr(cand, "finish_reason", None)
                        if fr is not None:
                            _LAST_TTS_FINISH_REASON = str(fr)
                    audio_bytes = _extract_audio_bytes(resp, model)
                    _write_trimmed_tts_wav(audio_bytes, out_wav)
                    if model != _STICKY_TTS_MODEL:
                        _STICKY_TTS_MODEL = model
                        if model != TTS_PRIMARY_MODEL:
                            print(f"[VoiceEngine] Sticky TTS fallback activated: {model}")
                    return True
                except Exception as err:
                    if _is_daily_quota_429(err):
                        _EXHAUSTED_MODEL_KEYS.add((model, key_idx))
                        print(f"[TTS] key#{key_idx} daily quota exhausted (429) on {model} -> skipping for rest of run; switching to next key")
                        break
                    if _is_rate_limit(err):
                        retry_s = _extract_retry_delay_sec(err)
                        wait_s = min(retry_s + 0.5, 15.0) if (retry_s is not None and retry_s <= 15.0 and len(keys) == 1) else 1.5
                        print(f"[TTS] key#{key_idx} rate-limited (429) on {model} -> rotating key ({wait_s:.1f}s)")
                        time.sleep(wait_s)
                        break
                    if _is_503_unavailable(err) and attempt < len(_BACKOFF_503_SEC):
                        wait_s = _sleep_503_backoff(attempt)
                        print(f"[TTS] {model} key#{key_idx} 503 unavailable -> backing off {wait_s}s")
                        continue
                    if _is_http_or_sdk_error(err):
                        print(f"[TTS] {model} key#{key_idx} error: {_format_sdk_error(err)[:160]}")
                    else:
                        print(f"[VoiceEngine] TTS warning ({model}, key #{key_idx}): {_format_sdk_error(err)[:160]}")
                    if _is_model_unavailable_error(err):
                        break
                    break
    return False


def _wav_duration(wav_path: Path) -> float:
    with wave.open(str(wav_path), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


def _concat_beats_to_voice(beat_wavs: list[tuple[dict[str, Any], Path, float]], out_voice_wav: Path) -> None:
    """Concatenate beat WAVs with crisp 0.14-0.20s inter-beat pauses into a single 48kHz mono WAV."""
    parts: list[str] = []
    filter_inputs: list[str] = []
    for idx, (_beat, wav_path, _dur) in enumerate(beat_wavs):
        parts.extend(["-i", str(wav_path)])
        gap = 0.20 if idx == 0 else 0.14
        if idx < len(beat_wavs) - 1:
            filter_inputs.append(f"[{idx}:a]apad=pad_dur={gap}[a{idx}];")
        else:
            filter_inputs.append(f"[{idx}:a]anull[a{idx}];")

    concat_str = "".join(f"[a{i}]" for i in range(len(beat_wavs)))
    filter_complex = "".join(filter_inputs) + f"{concat_str}concat=n={len(beat_wavs)}:v=0:a=1[out]"
    subprocess.run(
        [
            "ffmpeg", "-y", *parts,
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-ar", str(SAMPLE_RATE), "-ac", "1",
            str(out_voice_wav),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _get_whisper_model():
    global _WHISPER_MODEL
    if _WHISPER_MODEL is None:
        from faster_whisper import WhisperModel
        _WHISPER_MODEL = WhisperModel("small.en", device="cpu", compute_type="int8")
    return _WHISPER_MODEL


def _clean_caption_word(word: str) -> str:
    """Drop outer punctuation/quotes per SKILL.md Section 9 while keeping internal apostrophes."""
    cleaned = re.sub(r'^["\'“”‘’.,!?;:()\[\]]+|["\'“”‘’.,!?;:()\[\]]+$', "", word.strip())
    return cleaned


def tokenize_display_words(text: str) -> list[str]:
    """Split clean display_text (after stripping all <...> and [...] tags) on whitespace and hyphens/dashes."""
    return [tok for tok, _ in tokenize_display_words_with_sent_end(text)]


def tokenize_display_words_with_sent_end(text: str) -> list[tuple[str, bool]]:
    """Split clean display_text into (word, ends_sentence) pairs."""
    clean_text = strip_stage_tags(text)
    tokens: list[tuple[str, bool]] = []
    for piece in re.split(r"[\s\-—–]+", clean_text):
        raw_p = piece.strip()
        ends_sent = bool(re.search(r'[.!?]["\'”’)]*$', raw_p))
        cleaned = _clean_caption_word(raw_p)
        if cleaned:
            tokens.append((cleaned, ends_sent))
    return tokens


def _load_audio_16k(audio_path: Path):
    """Decode audio to 16kHz mono float32 ndarray via ffmpeg, bypassing PyAV 19 metadata_errors."""
    import numpy as np
    raw = subprocess.run(
        ["ffmpeg", "-v", "quiet", "-i", str(audio_path), "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(raw, np.float32).copy()


def _clean_spoken_for_display(spoken_text: str) -> str:
    """Safeguard: strip all <...> and [...] tags and normalize ALL-CAPS words for caption alignment."""
    txt = strip_stage_tags(spoken_text)
    tokens = []
    for tok in txt.split():
        core = re.sub(r"[^A-Za-z]", "", tok)
        if len(core) > 2 and core.isupper():
            tok = tok.lower()
        tokens.append(tok)
    return " ".join(tokens).strip()


def _ensure_full_display_text(beats: list[dict[str, Any]]) -> None:
    """Runtime safeguard: never allow display_text to shrink to a 2-4 word heading or contain stage tags."""
    for idx, b in enumerate(beats):
        dt = strip_stage_tags(str(b.get("display_text") or ""))
        sp = str(b.get("spoken_text") or "").strip()
        sp_no_tags = strip_stage_tags(sp)
        if sp_no_tags and len(dt.split()) < 0.6 * len(sp_no_tags.split()):
            print(f"[VoiceEngine] Beat {idx} display_text too short ({len(dt.split())}w vs {len(sp_no_tags.split())}w); using cleaned spoken_text.")
            dt = _clean_spoken_for_display(sp)
        b["display_text"] = strip_stage_tags(dt)


def _norm_tok(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _distribute_by_char_weight(tokens: list[str], t_start: float, t_end: float) -> list[tuple[float, float]]:
    """Distribute tokens proportionally by character weight across [t_start, t_end]."""
    if not tokens:
        return []
    span = max(0.06 * len(tokens), t_end - t_start)
    weights = [max(1.0, float(len(_norm_tok(tok)))) + 1.5 for tok in tokens]
    total_w = sum(weights) or 1.0
    out: list[tuple[float, float]] = []
    cur = t_start
    for wt in weights:
        dur = span * (wt / total_w)
        out.append((cur, cur + dur))
        cur += dur
    return out


def enforce_non_overlapping_captions(
    words: list[dict[str, Any]],
    max_dur: float = 1.5,
) -> list[dict[str, Any]]:
    """Hard non-overlap ASS invariant: preserve sequential spoken order, clamp start >= prev_end, clamp dur in [0.06, 1.5s]."""
    if not words:
        return []
    cleaned: list[dict[str, Any]] = []
    prev_end = 0.0
    for ev in words:
        tok = str(ev.get("w", ev.get("word", ""))).strip()
        if not tok:
            continue
        raw_s = float(ev.get("s", ev.get("start", 0.0)))
        raw_e = float(ev.get("e", ev.get("end", raw_s + 0.06)))
        start = round(max(0.0, raw_s, prev_end), 3)
        word_end = max(start + 0.06, round(raw_e, 3))
        end = round(min(word_end, start + max_dur), 3)
        if end < start + 0.06:
            end = round(start + 0.06, 3)
        prev_end = end
        item_out = {"w": tok, "s": start, "e": end}
        if ev.get("sent_end"):
            item_out["sent_end"] = True
        cleaned.append(item_out)

    for i in range(len(cleaned) - 1):
        assert cleaned[i]["e"] <= cleaned[i + 1]["s"], (
            f"ASS overlap invariant violated at {i}: {cleaned[i]['e']} > {cleaned[i + 1]['s']}"
        )
    return cleaned


def _transcribe_whisper_words(voice_wav: Path, initial_prompt: str | None = None) -> list[tuple[str, float, float]]:
    """Run faster-whisper (`small.en`, vad_filter=False) once and flatten to (word, start, end) tuples."""
    try:
        model = _get_whisper_model()
        audio_np = _load_audio_16k(voice_wav)
        if audio_np.size == 0:
            return []
        segments, _info = model.transcribe(
            audio_np,
            word_timestamps=True,
            vad_filter=False,
            language="en",
            initial_prompt=initial_prompt,
        )
        recognized: list[tuple[str, float, float]] = []
        for seg in segments:
            for w in seg.words or []:
                parts = tokenize_display_words(w.word or "")
                if not parts:
                    continue
                ws = max(0.0, float(w.start))
                we = max(ws + 0.04, float(w.end))
                if len(parts) == 1:
                    recognized.append((parts[0], ws, we))
                else:
                    step = (we - ws) / len(parts)
                    for k, p in enumerate(parts):
                        recognized.append((p, ws + k * step, ws + (k + 1) * step))
        return recognized
    except Exception as err:
        print(f"[VoiceEngine] faster-whisper transcribe fallback: {err}")
        return []


def detect_tts_truncation(
    beats: list[dict[str, Any]],
    recognized: list[tuple[str, float, float]],
    finish_reason: str | None = None,
) -> tuple[bool, int]:
    """Check finish_reason + Whisper word count + CTA tail presence. Return (is_truncated, resume_beat_idx)."""
    if len(beats) <= 1:
        return (False, 0)
    _ensure_full_display_text(beats)
    expected_tokens: list[str] = []
    beat_ranges: list[tuple[int, int]] = []
    for b in beats:
        toks = tokenize_display_words(b.get("display_text") or b.get("spoken_text") or "")
        s_idx = len(expected_tokens)
        expected_tokens.extend(toks)
        beat_ranges.append((s_idx, len(expected_tokens)))

    if not expected_tokens:
        return (False, 0)

    fr_upper = str(finish_reason or "").upper()
    hit_max_tokens = "MAX_TOKENS" in fr_upper
    low_coverage = len(recognized) < 0.82 * len(expected_tokens)

    last_s, last_e = beat_ranges[-1]
    cta_norm = {_norm_tok(t) for t in expected_tokens[last_s:last_e] if len(_norm_tok(t)) >= 3}
    tail_start = max(0, int(len(recognized) * 0.65))
    tail_norm = {_norm_tok(w[0]) for w in recognized[tail_start:]}
    cta_missing = bool(cta_norm) and len(cta_norm & tail_norm) == 0

    if not cta_missing and not hit_max_tokens:
        return (False, len(beats))

    if not (hit_max_tokens or low_coverage or cta_missing):
        return (False, len(beats))

    d_norm = [_norm_tok(t) for t in expected_tokens]
    w_norm = [_norm_tok(w[0]) for w in recognized]
    sm = SequenceMatcher(None, d_norm, w_norm, autojunk=False)
    last_matched_d = -1
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal" and i2 > i1:
            last_matched_d = max(last_matched_d, i2 - 1)

    resume_idx = len(beats)
    for b_idx, (bs, be) in enumerate(beat_ranges):
        if last_matched_d < be - 1:
            resume_idx = max(1, b_idx) if last_matched_d >= 0 else 0
            break
    if resume_idx >= len(beats):
        if not cta_missing:
            return (False, len(beats))
        resume_idx = len(beats) - 1
    print(
        f"[VoiceEngine] TTS truncation detected (finish_reason={finish_reason}, "
        f"whisper={len(recognized)}/{len(expected_tokens)}, cta_missing={cta_missing}); "
        f"synthesizing remaining beats [{resume_idx}..{len(beats) - 1}] in 1 follow-up call."
    )
    return (True, resume_idx)


def _concat_wavs_with_silence(wav_a: Path, wav_b: Path, out_wav: Path, silence_sec: float = 0.18) -> None:
    """Concatenate two WAVs cleanly with a 0.18s silence bridge via ffmpeg."""
    cmd = [
        "ffmpeg", "-y",
        "-i", str(wav_a),
        "-i", str(wav_b),
        "-filter_complex",
        f"[0:a]aresample=24000,aformat=sample_fmts=s16:channel_layouts=mono[a0];"
        f"aevalsrc=0:d={silence_sec:.3f}:s=24000:c=mono[sil];"
        f"[1:a]aresample=24000,aformat=sample_fmts=s16:channel_layouts=mono[a1];"
        f"[a0][sil][a1]concat=n=3:v=0:a=1[out]",
        "-map", "[out]",
        "-c:a", "pcm_s16le",
        str(out_wav),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg silence concat failed: {res.stderr[-300:]}")


def _align_with_faster_whisper(
    voice_wav: Path,
    beats: list[dict[str, Any]],
    recognized: list[tuple[str, float, float]] | None = None,
) -> list[dict[str, Any]] | None:
    """Direct Whisper-anchored monotonic alignment with <60% / >1.8s sanity guards."""
    _ensure_full_display_text(beats)
    token_pairs = [
        pair
        for b in beats
        for pair in tokenize_display_words_with_sent_end(b["display_text"])
    ]
    display_tokens = [p[0] for p in token_pairs]
    sent_ends = [p[1] for p in token_pairs]
    if not display_tokens:
        return None

    try:
        if recognized is None:
            recognized = _transcribe_whisper_words(voice_wav, initial_prompt=" ".join(display_tokens))
        total_dur = _wav_duration(voice_wav)
        speech_start = max(0.0, float(recognized[0][1])) if recognized else 0.0
        speech_end = min(max(total_dur, 0.4), float(recognized[-1][2])) if recognized else max(total_dur, 0.4)
        if speech_end <= speech_start + 0.1:
            speech_start = 0.0
            speech_end = max(total_dur, 0.4)

        if len(recognized) < max(3, int(len(display_tokens) * 0.60)):
            print(
                f"[VoiceEngine] Whisper coverage low ({len(recognized)}/{len(display_tokens)} < 60%); "
                f"distributing proportionally across [{speech_start:.2f}s..{speech_end:.2f}s]."
            )
            spans = _distribute_by_char_weight(display_tokens, speech_start, speech_end)
            raw = [{"w": tok, "s": s, "e": e} for tok, (s, e) in zip(display_tokens, spans)]
            return enforce_non_overlapping_captions(raw, max_dur=1.5)

        disp_lower = [_norm_tok(t) for t in display_tokens]
        rec_lower = [_norm_tok(r[0]) for r in recognized]
        matcher = SequenceMatcher(None, disp_lower, rec_lower, autojunk=False)

        aligned: list[tuple[float, float, bool] | None] = [None] * len(display_tokens)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for k in range(i2 - i1):
                    aligned[i1 + k] = (recognized[j1 + k][1], recognized[j1 + k][2], True)
            elif tag == "replace" and (i2 - i1) > 0 and (j2 - j1) > 0:
                span_start = recognized[j1][1]
                span_end = recognized[j2 - 1][2]
                spans = _distribute_by_char_weight(display_tokens[i1:i2], span_start, span_end)
                for k, (s, e) in enumerate(spans):
                    aligned[i1 + k] = (s, e, False)

        # Interpolate unmatched spans ONLY across [prev_anchor.end, next_anchor.start]
        i = 0
        while i < len(aligned):
            if aligned[i] is not None:
                i += 1
                continue
            j = i
            while j < len(aligned) and aligned[j] is None:
                j += 1
            t_start = aligned[i - 1][1] if i > 0 and aligned[i - 1] else speech_start
            t_end = aligned[j][0] if j < len(aligned) and aligned[j] else speech_end
            if t_end <= t_start:
                t_end = min(max(total_dur, speech_end), t_start + 0.18 * (j - i))
            spans = _distribute_by_char_weight(display_tokens[i:j], t_start, t_end)
            for k, (s, e) in enumerate(spans):
                aligned[i + k] = (s, e, False)
            i = j

        # Sanity guard: if any single word exceeds 1.8s, warn and redistribute unmatched spans across speech bounds
        if any((ts[1] - ts[0]) > 1.8 for ts in aligned if ts is not None):
            print("[VoiceEngine] Alignment sanity guard triggered (word > 1.8s); redistributing unmatched spans across speech bounds.")
            anchored_idx = [idx for idx, ts in enumerate(aligned) if ts and ts[2] and (ts[1] - ts[0]) <= 1.8]
            if len(anchored_idx) < max(2, int(0.40 * len(display_tokens))):
                spans = _distribute_by_char_weight(display_tokens, speech_start, speech_end)
                raw = [{"w": tok, "s": s, "e": e} for tok, (s, e) in zip(display_tokens, spans)]
                return enforce_non_overlapping_captions(raw, max_dur=1.5)
            re_aligned: list[tuple[float, float] | None] = [
                (aligned[idx][0], aligned[idx][1]) if (aligned[idx] and aligned[idx][2] and (aligned[idx][1] - aligned[idx][0]) <= 1.8) else None
                for idx in range(len(display_tokens))
            ]
            anchored_dur = sum(x[1] - x[0] for x in re_aligned if x is not None)
            unmatched_count = sum(1 for x in re_aligned if x is None)
            avg_unmatched = max(0.12, min(0.55, (speech_end - speech_start - anchored_dur) / max(1, unmatched_count)))
            i = 0
            while i < len(re_aligned):
                if re_aligned[i] is not None:
                    i += 1
                    continue
                j = i
                while j < len(re_aligned) and re_aligned[j] is None:
                    j += 1
                t_start = re_aligned[i - 1][1] if i > 0 and re_aligned[i - 1] else speech_start
                t_end = re_aligned[j][0] if j < len(re_aligned) and re_aligned[j] else speech_end
                if (t_end - t_start) > 1.8 * (j - i):
                    t_end = min(t_end, t_start + avg_unmatched * (j - i))
                if t_end <= t_start:
                    t_end = t_start + 0.16 * (j - i)
                spans = _distribute_by_char_weight(display_tokens[i:j], t_start, t_end)
                for k, (s, e) in enumerate(spans):
                    re_aligned[i + k] = (s, e)
                i = j
            if any(
                re_aligned[k] is not None and re_aligned[k - 1] is not None and (re_aligned[k][0] - re_aligned[k - 1][1]) > 2.5
                for k in range(1, len(re_aligned))
            ):
                spans = _distribute_by_char_weight(display_tokens, speech_start, speech_end)
                raw = [{"w": tok, "s": s, "e": e} for tok, (s, e) in zip(display_tokens, spans)]
                return enforce_non_overlapping_captions(raw, max_dur=1.5)
            raw = [{"w": tok, "s": ts[0], "e": ts[1]} for tok, ts in zip(display_tokens, re_aligned) if ts is not None]
            return enforce_non_overlapping_captions(raw, max_dur=1.5)

        raw = [
            {"w": tok, "s": ts[0], "e": ts[1], "sent_end": sent_ends[idx]}
            for idx, (tok, ts) in enumerate(zip(display_tokens, aligned))
            if ts is not None
        ]
        return enforce_non_overlapping_captions(raw, max_dur=1.5)
    except Exception as err:
        print(f"[VoiceEngine] faster-whisper alignment fallback: {err}")
        print(traceback.format_exc())
        return None


def _align_proportional(beat_wavs: list[tuple[dict[str, Any], Path, float]]) -> list[dict[str, Any]]:
    """Deterministic proportional word alignment fallback per beat WAV duration."""
    words_out: list[dict[str, Any]] = []
    cursor = 0.0
    for idx, (beat, _wav, dur) in enumerate(beat_wavs):
        pairs = tokenize_display_words_with_sent_end(beat["display_text"])
        tokens = [p[0] for p in pairs]
        weights = [max(1, len(re.sub(r"[^A-Za-z0-9']", "", t))) + 1.5 for t in tokens]
        total_w = sum(weights) or 1.0
        t = cursor
        for (tok, s_end), wt in zip(pairs, weights):
            wd = dur * (wt / total_w)
            words_out.append({"w": tok, "s": round(t, 3), "e": round(t + wd, 3), "sent_end": s_end})
            t += wd
        cursor += dur + (0.20 if idx == 0 else 0.14)
    return words_out


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _wrap_caption_two_lines(text: str, max_line_chars: int = 22) -> str:
    """Wrap caption text onto at most 2 balanced lines using ASS \\N so it never leaves the screen."""
    words = (text or "").split()
    if not words:
        return ""
    joined = " ".join(words)
    if len(joined) <= max_line_chars or len(words) == 1:
        return joined
    best_split = 1
    best_diff = 10**9
    for idx in range(1, len(words)):
        l1 = " ".join(words[:idx])
        l2 = " ".join(words[idx:])
        diff = abs(len(l1) - len(l2)) + (100 if max(len(l1), len(l2)) > max_line_chars else 0)
        if diff < best_diff:
            best_diff = diff
            best_split = idx
    return " ".join(words[:best_split]) + r"\N" + " ".join(words[best_split:])


def group_words_into_caption_chunks(
    words: list[dict[str, Any]],
    min_words: int = 3,
    max_words: int = 5,
    max_dur: float = 1.80,
    max_gap: float = 0.45,
) -> list[dict[str, Any]]:
    """Group word timings into 3-5 word non-overlapping caption chunks without crossing sentence boundaries."""
    cleaned_in: list[dict[str, Any]] = []
    for item in words or []:
        raw_item = str(item.get("w") or item.get("word") or "")
        w_str = strip_stage_tags(raw_item)
        if not w_str:
            continue
        sent_end = bool(item.get("sent_end")) or bool(re.search(r'[.!?]["\'”’)]*$', w_str.strip()))
        cleaned_in.append({**item, "w": w_str, "sent_end": sent_end})
    single_events = enforce_non_overlapping_captions(cleaned_in, max_dur=1.5)
    if not single_events:
        return []

    chunks: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    for ev in single_events:
        if not cur:
            cur.append(ev)
            continue
        gap = float(ev["s"]) - float(cur[-1]["e"])
        span = float(ev["e"]) - float(cur[0]["s"])
        prev_sent_end = bool(cur[-1].get("sent_end"))
        if prev_sent_end or len(cur) >= max_words or (len(cur) >= min_words and (gap > max_gap or span > max_dur)):
            c_start = float(cur[0]["s"])
            c_end = min(float(cur[-1]["e"]), c_start + max_dur)
            chunks.append({
                "w": " ".join(str(x["w"]) for x in cur),
                "s": round(c_start, 3),
                "e": round(max(c_start + 0.08, c_end), 3),
            })
            cur = [ev]
        else:
            cur.append(ev)
    if cur:
        c_start = float(cur[0]["s"])
        c_end = min(float(cur[-1]["e"]), c_start + max_dur)
        chunks.append({
            "w": " ".join(str(x["w"]) for x in cur),
            "s": round(c_start, 3),
            "e": round(max(c_start + 0.08, c_end), 3),
        })
    for i in range(len(chunks) - 1):
        if chunks[i]["e"] > chunks[i + 1]["s"]:
            chunks[i]["e"] = round(max(chunks[i]["s"] + 0.05, chunks[i + 1]["s"]), 3)
    return chunks


def build_ass_subtitles(words: list[dict[str, Any]], out_ass_path: str, final_duration: float | None = None) -> str:
    """Write 3-5 word-at-a-time ASS subtitles wrapped to <=2 lines with side margins."""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        # Alignment=2 (bottom-center), MarginV=680 -> ~64% down frame, Fontsize=48 + MarginL/R=90 prevents clipping
        "Style: WordCap,DejaVu Sans,48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,8,3,2,90,90,680,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    cleaned = group_words_into_caption_chunks(words, min_words=3, max_words=5, max_dur=1.80)
    if cleaned and final_duration is not None and float(final_duration) > 0.30:
        max_end = round(float(final_duration) - 0.15, 3)
        for ev in cleaned:
            if float(ev["e"]) > max_end:
                ev["e"] = max_end
            if float(ev["s"]) >= float(ev["e"]):
                ev["s"] = round(max(0.0, float(ev["e"]) - 0.08), 3)
        for i in range(len(cleaned) - 1, 0, -1):
            if float(cleaned[i - 1]["e"]) > float(cleaned[i]["s"]):
                cleaned[i - 1]["e"] = round(max(0.0, float(cleaned[i]["s"])), 3)
                if float(cleaned[i - 1]["s"]) >= float(cleaned[i - 1]["e"]):
                    cleaned[i - 1]["s"] = round(max(0.0, float(cleaned[i - 1]["e"]) - 0.06), 3)
    for i in range(len(cleaned) - 1):
        assert cleaned[i]["e"] <= cleaned[i + 1]["s"]

    events: list[str] = []
    for item in cleaned:
        word = str(item.get("w", "")).strip()
        if not word:
            continue
        start = float(item["s"])
        end_ts = float(item["e"])
        safe_word = _wrap_caption_two_lines(word.replace("{", "").replace("}", "").replace("\\", ""), max_line_chars=18)
        events.append(f"Dialogue: 0,{_fmt_ass_time(start)},{_fmt_ass_time(end_ts)},WordCap,,0,0,0,,{safe_word}")

    Path(out_ass_path).write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_ass_path


def synthesize_short_voiceover(
    title: str,
    genres: str,
    score: int | None,
    synopsis: str,
    media_label: str,
    out_voice_wav: str,
    out_ass_path: str,
    is_movie: bool = False,
    release_date: str = "",
    is_upcoming: bool = False,
    days_since_release: int | None = None,
    source_meta: dict[str, Any] | None = None,
    recent_scripts: list[str] | None = None,
    user_take: dict[str, str] | None = None,
    require_fact_check: bool = True,
    script_override: dict[str, Any] | None = None,
    max_duration_sec: float = 22.0,
) -> dict[str, Any] | None:
    """End-to-end voiceover + word-aligned ASS subtitle generation.

    Returns metadata dict on success, or None if no Gemini API key / fact-check fails / TTS fails.
    """
    if not get_gemini_keys():
        print("[VoiceEngine] No GEMINI_API_KEY set; cannot generate verified voiceover.")
        return None

    fact_check_result: dict[str, Any] | None = None
    if script_override is not None:
        script = script_override
    elif require_fact_check:
        script, fact_check_result = generate_and_fact_check_script(
            title,
            genres,
            score,
            synopsis,
            media_label=media_label,
            is_movie=is_movie,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
            source_meta=source_meta,
            recent_scripts=recent_scripts,
            user_take=user_take,
        )
        if not script:
            return None
    else:
        script = generate_short_script(
            title,
            genres,
            score,
            synopsis,
            media_label=media_label,
            is_movie=is_movie,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
            source_meta=source_meta,
            user_take=user_take,
            allow_fallback=False,
        )
        if not script:
            return None

    beats = script.get("beats") or []
    if not beats:
        return None

    voice_path = Path(out_voice_wav)
    with tempfile.TemporaryDirectory(prefix="aniguide_tts_") as tmpdir:
        tmp_path = Path(tmpdir)
        status, ok = _synth_tts_multipart(beats, voice_path)
        beat_wavs: list[tuple[dict[str, Any], Path, float]] = []
        if not ok:
            if status != "fallback_400":
                print("[VoiceEngine] Failed synthesizing multi-part voiceover; falling back to music-only reel.")
                return None
            for idx, beat in enumerate(beats):
                b_wav = tmp_path / f"beat_{idx}.wav"
                b_ok = _synth_tts_beat(
                    beat["spoken_text"],
                    beat["speech_metadata"]["style"],
                    b_wav,
                )
                if not b_ok:
                    print(f"[VoiceEngine] Failed synthesizing beat {idx}; falling back to music-only reel.")
                    return None
                beat_wavs.append((beat, b_wav, _wav_duration(b_wav)))
            _concat_beats_to_voice(beat_wavs, voice_path)

        _ensure_full_display_text(beats)
        full_prompt = " ".join(b.get("display_text") or "" for b in beats).strip()
        recognized: list[tuple[str, float, float]] | None = None
        if ok:
            first_fr = _LAST_TTS_FINISH_REASON
            recognized = _transcribe_whisper_words(voice_path, initial_prompt=full_prompt)
            is_trunc, resume_idx = detect_tts_truncation(beats, recognized, finish_reason=first_fr)
            if is_trunc and resume_idx < len(beats):
                tail_wav = tmp_path / "tail.wav"
                merged_wav = tmp_path / "merged.wav"
                t_status, t_ok = _synth_tts_multipart(beats[resume_idx:], tail_wav)
                if t_ok and tail_wav.exists():
                    _concat_wavs_with_silence(voice_path, tail_wav, merged_wav, silence_sec=0.18)
                    shutil.copyfile(merged_wav, voice_path)
                    recognized = _transcribe_whisper_words(voice_path, initial_prompt=full_prompt)

        duration = _wav_duration(voice_path)
        words = _align_with_faster_whisper(voice_path, beats, recognized=recognized)
        align_mode = "faster-whisper"
        if not words:
            if not beat_wavs:
                per_dur = duration / max(1, len(beats))
                beat_wavs = [(b, voice_path, per_dur) for b in beats]
            words = enforce_non_overlapping_captions(_align_proportional(beat_wavs), max_dur=1.5)
            align_mode = "proportional"

        last_word_end = float(words[-1]["e"]) if words else duration
        duration = _ensure_tail_pad(voice_path, last_word_end=last_word_end, tail_pad=0.35)
        if duration > max_duration_sec:
            duration, words = _fit_wav_to_max_duration(
                voice_path,
                words,
                max_dur=max(12.0, max_duration_sec - 0.5),
                max_limit=max_duration_sec,
                max_tempo=1.18,
                tail_pad=0.35,
            )
            last_word_end = float(words[-1]["e"]) if words else duration
        if duration > max_duration_sec:
            print(f"[VoiceEngine] Rejected '{title}': audio duration {duration:.2f}s exceeds {max_duration_sec:.2f}s limit.")
            return None

        build_ass_subtitles(words, out_ass_path, final_duration=duration)
        print(
            f"[VoiceEngine] Synthesized '{title}' ({duration:.2f}s, last_word={last_word_end:.2f}s, {len(words)} words, align={align_mode})"
        )
        return {
            "duration_sec": round(duration, 2),
            "last_word_end": round(last_word_end, 3),
            "words_count": len(words),
            "align_mode": align_mode,
            "script": script,
            "fact_check": fact_check_result,
        }


def self_check_tts_schema() -> dict[str, Any]:
    """Dry-run schema & dependency self-check for google-genai TTS, faster-whisper, av<19, and ffmpeg."""
    cfg = _build_tts_config(DEFAULT_VOICE_NAME)
    dumped = cfg.model_dump(exclude_none=True)
    if dumped.get("response_modalities") != ["AUDIO"]:
        raise AssertionError(f"Invalid response_modalities in TTS config: {dumped}")
    voice_cfg = ((dumped.get("speech_config") or {}).get("voice_config") or {}).get("prebuilt_voice_config") or {}
    if not voice_cfg.get("voice_name"):
        raise AssertionError(f"Missing voice_name in TTS speech_config: {dumped}")

    dummy_client = _make_client("self_check_dummy")
    api_version = getattr(getattr(getattr(dummy_client, "_api_client", None), "_http_options", None), "api_version", None)
    if api_version != "v1beta":
        raise AssertionError(f"Expected google-genai api_version='v1beta', got {api_version!r}")

    keys = get_gemini_keys()
    av_ver = None
    try:
        import av  # type: ignore
        av_ver = getattr(av, "__version__", "unknown")
    except Exception as err:
        av_ver = f"unavailable ({err})"

    fw_ok = False
    try:
        import faster_whisper  # noqa: F401
        fw_ok = True
    except Exception:
        fw_ok = False

    ffmpeg_ok = False
    try:
        res = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10)
        ffmpeg_ok = res.returncode == 0
    except Exception:
        ffmpeg_ok = False

    report = {
        "sdk_schema_ok": True,
        "api_version": api_version,
        "tts_models": list(_get_tts_model_order()),
        "voice_name": DEFAULT_VOICE_NAME,
        "gemini_keys_count": len(keys),
        "faster_whisper_installed": fw_ok,
        "av_version": av_ver,
        "ffmpeg_available": ffmpeg_ok,
        "config": dumped,
    }
    print(f"[VoiceEngine] Self-check OK: {json.dumps(report)}")
    return report


if __name__ == "__main__":
    import sys

    if "--self-check" in sys.argv:
        self_check_tts_schema()
