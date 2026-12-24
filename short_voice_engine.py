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
        cta = "Are you hyped for this in theaters or waiting for streaming? Drop your pick — link's in description."
        return ("upcoming", badge, hook, cta)
    if days_since_release is not None and days_since_release > 45:
        badge = f"{yr} {region} MOVIE" if yr else f"{region} ANIME MOVIE"
        hook = f"{yr} {region} FILM" if yr else "HIDDEN MOVIE GEM"
        cta = "Have you watched this masterpiece yet? Drop your rating — link's in description!"
        return ("catalog", badge, hook, cta)
    badge = f"NEW {region} MOVIE"
    hook = "NEW CN MOVIE" if media_label == "DONGHUA" else "NEW ANIME MOVIE"
    cta = "Watching this in theaters or waiting for streaming? Drop your pick — link's in description."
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

    score_phrase = f"rated {score} percent by fans" if score else "one of the sharpest hidden gems out right now"
    if is_movie:
        phase, _, hook_banner, cta_text = _movie_cta_and_badge(
            media_label,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
        )
        rel_phrase = f" ({release_date})" if release_date else ""
        if phase == "catalog":
            hook_text = f"{title}{rel_phrase} is the {kind} movie too many fans somehow missed."
        else:
            hook_text = f"{title}{rel_phrase} is the new {kind} movie everyone is talking about."
        closer_text = f"Save {title} now before spoilers flood your feed."
    else:
        hook_text = f"Most viewers skip {title} in the first minute, and miss an unforgettable twist."
        closer_text = f"Save this now and grab the exact {title} watch order in the link."
        cta_text = f"Would you survive {title} on Day 1 or quit immediately? Drop your pick — watch order's in description."
        hook_banner = "STOP SCROLLING NOW"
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
        "phonetic_map": {},
        "beats": beats,
    }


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
) -> dict[str, Any]:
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
    prompt = f"""Write a 5-beat vertical short narration script for "{title}" ({kind}).
Genres: {genres or 'Action, Fantasy'}
AniList Score: {score or 'N/A'}%
Synopsis: {synopsis or 'N/A'}
{movie_prompt_block}

STRICT RULES (master-animated-shorts SKILL.md):
1. Total length: 80 to 118 words (22 to 34 seconds at 215 WPM).
2. Beat 1 ("hook"): UNDER 18 words. Concrete plot tension or strange premise from the story. ZERO "Did you know", ZERO "Hey guys", ZERO generic filler.
3. Beat 2 ("stakes"): Re-ground the viewer ("You see," or "Imagine") with what makes the conflict or world brutal/unique.
4. Beat 3 ("turn"): Escalate the hidden twist, power system, or emotional stakes without spoiling the ending.
5. Beat 4 ("closer"): One crisp, punchy line telling viewers to save this and check the watch order link.
6. Beat 5 ("cta"): ask ONE plot-specific debate or personal-choice question + short share/description pointer UNDER 16 words (e.g., "Would you survive Day 1 or quit immediately? Drop your pick — watch order's in description."). HARD BAN on generic "like and subscribe" begging.
7. NEVER put bracketed stage directions like [excitedly] inside display_text or spoken_text. Put delivery tone ONLY in speech_metadata.style.
8. "display_text" MUST ALWAYS be the FULL verbatim spoken sentence with standard anime/manga spelling and normal numbers (e.g. "In 2008, Takehiko Inoue revealed..."), NEVER a 2-4 word title or heading. Put short banner headers in "hook_banner".
9. Provide "hook_banner" (2-4 punchy UPPERCASE curiosity words for 0-4.5s, e.g. "BETTER THAN YOUR JOB" or "THE FORBIDDEN DAO"), "series_badge" (2-3 word UPPERCASE episodic tag like "DARK CULTIVATION", "HIDDEN ANIME GEM", or "TOP DONGHUA"), and "series_header" ("{title}").
10. Provide "phonetic_map": phonetic English respellings for "{title}" and any Chinese/Japanese/Korean protagonist names or terms (e.g. "Xian Ni": "Shyen Nee", "Donghua": "Dong-wah").

Return ONLY valid JSON:
{{
  "hook_banner": "THE FORBIDDEN DAO",
  "series_badge": "{default_badge}",
  "series_header": "{title}",
  "phonetic_map": {{"Term": "Pho-net-ic"}},
  "beats": [
    {{"id": "hook", "style": "confident storyteller voice, fast and punchy", "display_text": "Full spoken hook sentence..."}},
    {{"id": "stakes", "style": "warm, conversational, intrigued", "display_text": "Full spoken stakes sentence..."}},
    {{"id": "turn", "style": "low, serious voice, building tension", "display_text": "Full spoken turn sentence..."}},
    {{"id": "closer", "style": "crisp, confident, inviting", "display_text": "Full spoken closer sentence..."}},
    {{"id": "cta", "style": "engaging curious storyteller, warm inviting punch, crisp ending", "display_text": "Full spoken plot-specific debate/choice CTA..."}}
  ]
}}"""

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
                            temperature=0.7,
                            max_output_tokens=1400,
                        ),
                    )
                    if model != _STICKY_SCRIPT_MODEL:
                        _STICKY_SCRIPT_MODEL = model
                        if model != SCRIPT_MODEL_CHAIN[0]:
                            print(f"[Script] Sticky text fallback activated: {model}")
                    data = json.loads(resp.text or "{}")
                    raw_beats = data.get("beats") or []
                    if len(raw_beats) < 3:
                        break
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
                    if len(beats) >= 3:
                        return {
                            "title": title,
                            "hook_banner": _normalize_banner_words(
                                str(data.get("hook_banner") or ""), max_words=4, fallback="THE HIDDEN TRUTH"
                            ),
                            "series_badge": _normalize_banner_words(
                                str(data.get("series_badge") or ""), max_words=3, fallback=default_badge
                            ),
                            "series_header": str(data.get("series_header") or title).strip(),
                            "phonetic_map": phonetic_map,
                            "beats": beats,
                        }
                    break
                except Exception as err:
                    if _is_daily_quota_429(err):
                        _EXHAUSTED_MODEL_KEYS.add((model, key_idx))
                        print(f"[Script] key#{key_idx} daily quota exhausted (429) on {model} -> skipping for rest of run; switching to next key")
                        break
                    if _is_rate_limit(err):
                        retry_s = _extract_retry_delay_sec(err)
                        wait_s = min(retry_s + 0.5, 15.0) if (retry_s is not None and retry_s <= 15.0 and len(keys) == 1) else 1.5
                        print(f"[Script] key#{key_idx} rate-limited (429) on {model} -> rotating key ({wait_s:.1f}s)")
                        time.sleep(wait_s)
                        break
                    if _is_503_unavailable(err) and attempt < len(_BACKOFF_503_SEC):
                        wait_s = _sleep_503_backoff(attempt)
                        print(f"[Script] {model} key#{key_idx} 503 unavailable -> backing off {wait_s}s")
                        continue
                    if _is_http_or_sdk_error(err):
                        print(f"[Script] {model} key#{key_idx} error: {_format_sdk_error(err)[:160]}")
                    else:
                        print(f"[VoiceEngine] Script generation warning ({model}): {_format_sdk_error(err)[:160]}")
                    break

    return _fallback_script(title, genres, score, synopsis, media_label, is_movie=is_movie, release_date=release_date)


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
    clean_text = strip_stage_tags(text)
    tokens: list[str] = []
    for piece in re.split(r"[\s\-—–]+", clean_text):
        cleaned = _clean_caption_word(piece)
        if cleaned:
            tokens.append(cleaned)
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
    """Hard non-overlap ASS invariant: sort, clamp start >= prev_end, clamp dur in [0.06, 1.5s]."""
    if not words:
        return []
    indexed = sorted(
        enumerate(words),
        key=lambda pair: (max(0.0, float(pair[1].get("s", pair[1].get("start", 0.0)))), pair[0]),
    )
    cleaned: list[dict[str, Any]] = []
    prev_end = 0.0
    for _, ev in indexed:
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
        cleaned.append({"w": tok, "s": start, "e": end})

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

    if not (hit_max_tokens or low_coverage or cta_missing):
        return (False, len(beats))

    d_norm = [_norm_tok(t) for t in expected_tokens]
    w_norm = [_norm_tok(w[0]) for w in recognized]
    sm = SequenceMatcher(None, d_norm, w_norm, autojunk=False)
    last_matched_d = -1
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal" and i2 > i1:
            last_matched_d = max(last_matched_d, i2 - 1)

    resume_idx = len(beats) - 1
    for b_idx, (bs, be) in enumerate(beat_ranges):
        if last_matched_d < be - 1:
            resume_idx = max(1, b_idx) if last_matched_d >= 0 else 0
            break
    resume_idx = min(resume_idx, len(beats) - 1)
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
    display_tokens = [
        tok
        for b in beats
        for tok in tokenize_display_words(b["display_text"])
    ]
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
                    if i == 0:
                        t_start = max(speech_start, t_end - avg_unmatched * (j - i))
                    else:
                        t_end = min(t_end, t_start + avg_unmatched * (j - i))
                if t_end <= t_start:
                    t_end = t_start + 0.16 * (j - i)
                spans = _distribute_by_char_weight(display_tokens[i:j], t_start, t_end)
                for k, (s, e) in enumerate(spans):
                    re_aligned[i + k] = (s, e)
                i = j
            raw = [{"w": tok, "s": ts[0], "e": ts[1]} for tok, ts in zip(display_tokens, re_aligned) if ts is not None]
            return enforce_non_overlapping_captions(raw, max_dur=1.5)

        raw = [
            {"w": tok, "s": ts[0], "e": ts[1]}
            for tok, ts in zip(display_tokens, aligned)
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
        tokens = tokenize_display_words(beat["display_text"])
        weights = [max(1, len(re.sub(r"[^A-Za-z0-9']", "", t))) + 1.5 for t in tokens]
        total_w = sum(weights) or 1.0
        t = cursor
        for tok, wt in zip(tokens, weights):
            wd = dur * (wt / total_w)
            words_out.append({"w": tok, "s": round(t, 3), "e": round(t + wd, 3)})
            t += wd
        cursor += dur + (0.20 if idx == 0 else 0.14)
    return words_out


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def build_ass_subtitles(words: list[dict[str, Any]], out_ass_path: str, final_duration: float | None = None) -> str:
    """Write SKILL.md Section 9 one-word-at-a-time ASS subtitles with hard non-overlap invariant."""
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        # Alignment=2 (bottom-center), MarginV=690 -> baseline at 1920-690=1230 (~64% down frame)
        "Style: WordCap,DejaVu Sans,65,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,10,3,2,60,60,690,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    cleaned_in: list[dict[str, Any]] = []
    for item in words or []:
        w_str = strip_stage_tags(str(item.get("w") or item.get("word") or ""))
        if not w_str:
            continue
        cleaned_in.append({**item, "w": w_str})
    cleaned = enforce_non_overlapping_captions(cleaned_in, max_dur=1.5)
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
        safe_word = word.replace("{", "").replace("}", "").replace("\\", "")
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
) -> dict[str, Any] | None:
    """End-to-end voiceover + word-aligned ASS subtitle generation.

    Returns metadata dict on success, or None if no Gemini API key / TTS fails
    so callers can gracefully fall back to music-only high-motion reels.
    """
    if not get_gemini_keys():
        print("[VoiceEngine] No GEMINI_API_KEY set; falling back to music-only high-motion reel.")
        return None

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
    )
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
