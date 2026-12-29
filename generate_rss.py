import html
import glob
import io
import json
import os
import random
import re
import subprocess
import textwrap
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from content_filter import (
    check_media_allowed,
    load_blocklist,
)

IST = ZoneInfo("Asia/Kolkata")
SHORTS_HISTORY_KEY = "_shorts_posts"
SHORTS_DAILY_QUOTA = {"jp_anime": 1, "cn_donghua": 1}
TELEGRAM_HISTORY_KEY = "telegram_posts"
TELEGRAM_DAILY_CAP = {"jp_anime": 3, "cn_donghua": 3}
TELEGRAM_TOTAL_DAILY_CAP = 3

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat
except ImportError:  # Allows generate_sitemap() to run without Pillow
    Image = ImageDraw = ImageFilter = ImageFont = ImageOps = ImageStat = None

SITE_URL = "https://aniguide.aniguide-hub.workers.dev/"
RAW_BASE = "https://koushikshety.github.io/aniguide/"
ANILIST_API = "https://graphql.anilist.co"
PINS_DIR = "pins"
REELS_DIR = "reels"
HISTORY_FILE = "posted_history.json"
NO_REPEAT_DAYS = 30
TELEGRAM_CHAT_ID = "@KomaVeltDeals"
INSTAGRAM_HANDLE = "@komavelt_manga_hub"
INSTAGRAM_URL = "https://www.instagram.com/komavelt_manga_hub/"

QUERY = """
query ($page: Int, $perPage: Int, $sort: [MediaSort]) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { hasNextPage }
    media(type: MANGA, countryOfOrigin: "JP", sort: $sort, isAdult: false) {
      id
      isAdult
      title { english romaji }
      synonyms
      description(asHtml: false)
      coverImage { extraLarge large }
      genres
      tags { name isMediaSpoiler }
      averageScore
    }
  }
}
"""

def sanitize_text(text):
    text = html.unescape(text or "")
    text = re.sub(
        r"</?(?:br|i|b|p|em|strong|a|span|div|h[1-6]|ul|ol|li)\b[^>]*>",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = text.replace("<", "").replace(">", "").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()

def strip_editorial_notes(text):
    """Remove editorial disclaimers like 'Note: ... subject to change.' and '(Source: ...)'."""
    s = str(text or "")
    s = re.sub(r"\(?\bNote\s*:[^.)]*?subject to change[^.)]*\.?\)?", " ", s, flags=re.IGNORECASE)
    s = re.sub(
        r"\(?\bNote\s*:[^.)]*?(?:schedule|release\s*date|airing\s*date|episode\s*count)[^.)]*\.?\)?",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s*\((?:Source|Written by|Note)\s*:[^)]+\)", " ", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def clean_hook_sentence(text, max_chars=155):
    """Trim to a natural, complete sentence or clean phrase (no awkward mid-word cuts)."""
    text = strip_editorial_notes(sanitize_text(text))
    if len(text) <= max_chars:
        return text
    chunk = text[:max_chars]
    for sep in (". ", "! ", "? "):
        idx = chunk.rfind(sep)
        if idx >= 70:
            return chunk[: idx + 1].strip()
    return chunk.rsplit(" ", 1)[0].rstrip(",;:") + "..."

def pick_hook_badge(genres, score, media_label="MANGA"):
    """Strong 3-second on-screen text hook based on rating/genre."""
    g = (genres or "").lower()
    if score and int(score) >= 85:
        return f"{score}% RATED • DON'T SKIP THIS"
    if any(k in g for k in ("horror", "thriller", "psychological", "mystery")):
        return f"DARK {media_label} YOU CAN'T PUT DOWN"
    if any(k in g for k in ("action", "fantasy", "adventure")):
        action_verb = "MUST WATCH" if media_label == "DONGHUA" else "MUST READ"
        return f"NEXT {media_label} OBSESSION • {action_verb}"
    if any(k in g for k in ("romance", "drama", "slice of life")):
        return f"THIS {media_label} HITS DIFFERENT"
    return "STOP SCROLLING • WATCH THIS NEXT" if media_label == "DONGHUA" else "STOP SCROLLING • READ THIS NEXT"

def load_history():
    if not os.path.exists(HISTORY_FILE):
        return {}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def save_history(history):
    """Persist full post history forever across all platforms and categories."""
    preserved = {}
    for k, v in (history or {}).items():
        if k == "_recent_bgm" and isinstance(v, list):
            preserved[k] = [str(x) for x in v[-3:] if isinstance(x, str)]
        elif k == "_recent_scripts" and isinstance(v, list):
            preserved[k] = [str(x) for x in v[-30:] if isinstance(x, str)]
        else:
            preserved[k] = v
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(preserved, f, indent=2, ensure_ascii=False)


def get_ist_now():
    return datetime.now(IST)


def _entry_is_published(entry):
    if not isinstance(entry, dict):
        return False
    return bool(
        entry.get("youtube")
        or entry.get("youtube_id")
        or entry.get("instagram")
        or entry.get("instagram_id")
    )


def is_queued_entry_blocked(entry, history, date_ist, lock=None):
    """True when an unpublished queued Short is blocked by flag, blocklist, safety filter, or prior post history."""
    if not isinstance(entry, dict):
        return True
    if entry.get("blocked_duplicate"):
        return True
    allowed, _ = check_media_allowed(entry)
    if not allowed:
        return True
    if _entry_is_published(entry):
        return False
    if entry.get("repost_fallback"):
        return False

    # Check YouTube & Instagram upload titles (exact normalized title match so seasons/movies stay distinct)
    yt_titles = (lock or {}).get("yt_titles") or set()
    ig_titles = (lock or {}).get("ig_titles") or set()
    platform_titles = yt_titles | ig_titles
    aliases = []
    norm_t = normalize_title(entry.get("title"))
    if norm_t:
        aliases.append(norm_t)
    for ct in entry.get("canonical_titles") or []:
        norm_ct = normalize_title(ct)
        if norm_ct and norm_ct not in aliases:
            aliases.append(norm_ct)

    for alias in aliases:
        if alias in platform_titles:
            return True

    # Check all prior-day (< date_ist) AniList IDs and titles in posted_history.json (forever)
    eid = entry.get("anilist_id") or entry.get("id")
    if eid is not None:
        prev_date = (history or {}).get(str(eid))
        if isinstance(prev_date, str) and prev_date < date_ist:
            return True

    for map_key in (SHORTS_HISTORY_KEY, "_donghua_posts", TELEGRAM_HISTORY_KEY):
        pmap = (history or {}).get(map_key)
        if isinstance(pmap, list):
            items_iter = [(str(r.get("date_ist") or ""), [r]) for r in pmap if isinstance(r, dict)]
        elif isinstance(pmap, dict):
            items_iter = pmap.items()
        else:
            continue
        for d_str, items in items_iter:
            if not isinstance(d_str, str) or d_str >= date_ist:
                continue
            elist = [items] if isinstance(items, dict) else (items if isinstance(items, list) else [])
            for prev in elist:
                if not isinstance(prev, dict) or prev.get("blocked_duplicate"):
                    continue
                prev_id = prev.get("anilist_id") or prev.get("id")
                if eid is not None and prev_id is not None and str(eid) == str(prev_id):
                    return True
                prev_aliases = {normalize_title(prev.get("title"))} | {
                    normalize_title(ct) for ct in (prev.get("canonical_titles") or [])
                }
                prev_aliases.discard("")
                if any(a in prev_aliases for a in aliases):
                    return True
    return False


def count_daily_shorts_by_category(history, date_ist, lock=None):
    counts = {"jp_anime": 0, "cn_donghua": 0}
    seen_keys = set()
    shorts_map = history.get(SHORTS_HISTORY_KEY) or {}
    entries = shorts_map.get(date_ist) or []
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict) or is_queued_entry_blocked(entry, history, date_ist, lock=lock):
                continue
            cat = entry.get("category")
            if cat in counts:
                key = (cat, entry.get("id"))
                if key not in seen_keys:
                    seen_keys.add(key)
                    counts[cat] += 1
    donghua_raw = (history.get("_donghua_posts") or {}).get(date_ist)
    donghua_list = [donghua_raw] if isinstance(donghua_raw, dict) else (donghua_raw if isinstance(donghua_raw, list) else [])
    for entry in donghua_list:
        if isinstance(entry, dict) and not is_queued_entry_blocked(entry, history, date_ist, lock=lock):
            key = ("cn_donghua", entry.get("id"))
            if key not in seen_keys:
                seen_keys.add(key)
                counts["cn_donghua"] += 1
    return counts

_CATEGORY_TAG_RE = re.compile(r"\s*\((?:donghua|anime|manga)\)\s*$", re.IGNORECASE)
_HOOK_PREFIX_RE = re.compile(r"^[^\w]*(?:stop\s+sleeping\s+on|don'?t\s+sleep\s+on)\s+", re.IGNORECASE)
_YT_SUFFIX_RE = re.compile(
    r"\s*[—–-]\s*(?:(?:anime|donghua)(?:\s+watch\s+guide)?|watch\s+guide)\s*$",
    re.IGNORECASE,
)


def clean_title_for_lock(raw_t):
    """Clean old post titles and new candidates identically: strip #Shorts, ' — Anime', and hook text; keep season/part/movie."""
    s = str(raw_t or "").strip()
    if not s:
        return ""
    had_hook_prefix = bool(_HOOK_PREFIX_RE.match(s))
    s = _HOOK_PREFIX_RE.sub("", s).strip()
    if had_hook_prefix:
        s = re.sub(r"\s*\([^)]*\)\s*!*$", "", s).rstrip("! ").strip()
    s = re.sub(r"\s*#Shorts\b", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"(?:\s+#[a-z0-9_]+)+\s*$", "", s, flags=re.IGNORECASE).strip()
    if "|" in s:
        left = s.split("|", 1)[0].strip()
        if left:
            s = left
    if re.search(r"\s+[—–]\s+", s):
        left = re.split(r"\s+[—–]\s+", s, maxsplit=1)[0].strip()
        if left:
            s = left
    s = _YT_SUFFIX_RE.sub("", s).strip()
    s = _CATEGORY_TAG_RE.sub("", s).strip()
    return s


def _clean_youtube_title_for_lock(raw_t):
    return clean_title_for_lock(raw_t)


def normalize_title(title):
    """Normalize a title for deduplication while keeping seasons, parts, and movies distinct."""
    s = clean_title_for_lock(title).lower().strip()
    if not s:
        return ""
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def extract_canonical_titles(media, extra=""):
    if not media and not extra:
        return []
    t = (media or {}).get("title") or {}
    primary_list = []
    for candidate in (t.get("english"), t.get("romaji"), extra):
        if isinstance(candidate, str) and candidate.strip():
            primary_list.append(candidate.strip())
    syn_list = []
    for syn in (media or {}).get("synonyms") or []:
        if isinstance(syn, str) and syn.strip():
            syn_list.append(syn.strip())
    out = []
    seen = set()
    for r in primary_list:
        norm = normalize_title(r)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    for r in syn_list:
        norm = normalize_title(r)
        if norm and len(norm) >= 3 and not norm.isdigit() and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def fetch_youtube_recent_uploads(days=None, max_items=500):
    """Read uploaded titles from connected YouTube channel (fail-open if unavailable)."""
    cid = os.getenv("YT_CLIENT_ID", "").strip()
    csec = os.getenv("YT_CLIENT_SECRET", "").strip()
    rtok = os.getenv("YT_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        print("[DupLock] YouTube uploads read: 0 titles (credentials missing; fail-open).")
        return []
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials(
            None,
            refresh_token=rtok,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=cid,
            client_secret=csec,
        )
        yt = build("youtube", "v3", credentials=creds)
        ch_resp = yt.channels().list(part="contentDetails", mine=True).execute()
        items = ch_resp.get("items") or []
        if not items:
            return []
        uploads_id = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
        if not uploads_id:
            return []
        cutoff_dt = (datetime.now(timezone.utc) - timedelta(days=days)) if days is not None else None
        titles = []
        page_token = None
        while len(titles) < max_items:
            pl_resp = yt.playlistItems().list(
                part="snippet",
                playlistId=uploads_id,
                maxResults=min(50, max_items - len(titles)),
                pageToken=page_token,
            ).execute()
            for pl_item in pl_resp.get("items") or []:
                snip = pl_item.get("snippet") or {}
                pub_str = snip.get("publishedAt") or ""
                if cutoff_dt is not None and pub_str:
                    try:
                        pub_dt = datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
                        if pub_dt < cutoff_dt:
                            return titles
                    except Exception:
                        pass
                raw_t = _clean_youtube_title_for_lock(snip.get("title") or "")
                if raw_t:
                    titles.append(raw_t)
            page_token = pl_resp.get("nextPageToken")
            if not page_token:
                break
        print(f"[DupLock] YouTube uploads read: {len(titles)} titles.")
        return titles
    except Exception as err:
        print(f"[DupLock] YouTube uploads check skipped (fail-open): {str(err)[:160]}")
        return []


def fetch_instagram_recent_posts(days=None, max_items=200):
    """Read posted Reels/media from connected Instagram account (fail-open if unavailable)."""
    token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    uid = os.getenv("IG_USER_ID", "").strip()
    if not (token and uid):
        print("[DupLock] Instagram posts read: 0 titles (credentials missing; fail-open).")
        return []
    try:
        import requests
        cutoff_dt = (datetime.now(timezone.utc) - timedelta(days=days)) if days is not None else None
        results = []
        next_url = f"https://graph.facebook.com/v22.0/{uid}/media"
        params = {
            "fields": "id,caption,timestamp",
            "limit": min(50, max_items),
            "access_token": token,
        }
        while next_url and len(results) < max_items:
            resp = requests.get(next_url, params=params, timeout=12)
            params = None  # paging.next already includes query params
            if not resp.ok:
                print(f"[DupLock] Instagram history check skipped (HTTP {resp.status_code}).")
                break
            payload = resp.json() if hasattr(resp, "json") else {}
            for post in payload.get("data") or []:
                ts = str(post.get("timestamp") or "")
                if cutoff_dt is not None and ts:
                    try:
                        p_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        if p_dt < cutoff_dt:
                            return results
                    except Exception:
                        pass
                cap = str(post.get("caption") or "").strip()
                id_m = re.search(r"[?&]anime=(\d+)", cap)
                anime_id = int(id_m.group(1)) if id_m else None
                first_line = cap.splitlines()[0].strip() if cap else ""
                t_clean = clean_title_for_lock(first_line)
                if anime_id is not None or t_clean:
                    results.append({
                        "id": anime_id,
                        "title": t_clean,
                        "date": ts[:10] if len(ts) >= 10 else "",
                    })
                if len(results) >= max_items:
                    break
            next_url = ((payload.get("paging") or {}).get("next") or "").strip()
        print(f"[DupLock] Instagram posts read: {len(results)} titles.")
        return results
    except Exception as err:
        print(f"[DupLock] Instagram history check skipped (fail-open): {str(err)[:160]}")
        return []


def _record_lock_date(date_map, key, date_str):
    if key is None or key == "":
        return
    d = str(date_str or "").strip()[:10]
    if len(d) != 10:
        d = "0000-00-00"
    prev = date_map.get(key)
    if prev is None or d > prev:
        date_map[key] = d


def build_blocked_lock(history):
    """Combine full posted_history.json (YT/IG/TG/RSS), blocklist.json, YouTube, Instagram, and Autovideo history."""
    bl = load_blocklist()
    blocked_ids = set(bl.get("ids") or set())
    blocked_titles = set(bl.get("titles") or set())
    yt_titles = set()
    ig_titles = set()
    id_dates = {}
    title_dates = {}

    for k, v in (history or {}).items():
        if str(k).isdigit() and isinstance(v, str):
            try:
                kid = int(k)
                blocked_ids.add(kid)
                _record_lock_date(id_dates, kid, v)
            except Exception:
                pass

    for map_key in (SHORTS_HISTORY_KEY, "_donghua_posts", TELEGRAM_HISTORY_KEY):
        pmap = (history or {}).get(map_key)
        if isinstance(pmap, list):
            items_iter = [(str(r.get("date_ist") or ""), [r]) for r in pmap if isinstance(r, dict)]
        elif isinstance(pmap, dict):
            items_iter = pmap.items()
        else:
            continue
        for d_str, entries in items_iter:
            if not isinstance(d_str, str):
                continue
            elist = [entries] if isinstance(entries, dict) else (entries if isinstance(entries, list) else [])
            for e in elist:
                if not isinstance(e, dict) or e.get("blocked_duplicate"):
                    continue
                for id_key in ("anilist_id", "id"):
                    if e.get(id_key) is not None:
                        try:
                            eid = int(e[id_key])
                            blocked_ids.add(eid)
                            _record_lock_date(id_dates, eid, d_str)
                        except Exception:
                            pass
                for t_field in (e.get("title"), e.get("youtube_title"), *(e.get("canonical_titles") or [])):
                    norm_t = normalize_title(t_field)
                    if norm_t:
                        blocked_titles.add(norm_t)
                        _record_lock_date(title_dates, norm_t, d_str)

    for yt_raw in fetch_youtube_recent_uploads(days=None, max_items=500):
        norm_yt = normalize_title(yt_raw)
        if norm_yt:
            yt_titles.add(norm_yt)
            blocked_titles.add(norm_yt)

    for ig_post in fetch_instagram_recent_posts(days=None, max_items=200):
        if isinstance(ig_post, dict):
            ig_date = str(ig_post.get("date") or "")
            if ig_post.get("id") is not None:
                try:
                    ig_id = int(ig_post["id"])
                    blocked_ids.add(ig_id)
                    _record_lock_date(id_dates, ig_id, ig_date)
                except Exception:
                    pass
            norm_ig = normalize_title(ig_post.get("title"))
            if norm_ig:
                ig_titles.add(norm_ig)
                blocked_titles.add(norm_ig)
                _record_lock_date(title_dates, norm_ig, ig_date)

    # Cross-repo lock: include Autovideo's full history (local sibling or private GitHub raw with token)
    av_hist = None
    sibling_av = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "Autovideo", "history.json"))
    if os.path.exists(sibling_av):
        try:
            with open(sibling_av, "r", encoding="utf-8") as f:
                av_hist = json.load(f)
            av_entries = len(av_hist.get("daily_runs") or []) if isinstance(av_hist, dict) else 0
            print(f"[DupLock] Autovideo history read OK (local sibling): entries={av_entries}")
        except Exception as err:
            print(f"[DupLock] Warning: local sibling Autovideo history read failed: {err}")
            av_hist = None
    if av_hist is None:
        av_token = (
            os.getenv("AUTOVIDEO_HISTORY_TOKEN")
            or os.getenv("GH_PAT")
            or os.getenv("GITHUB_TOKEN")
            or ""
        ).strip()
        av_headers = {"Accept": "application/vnd.github.raw+json", "User-Agent": "KomaVelt-RSS-Bot/1.0"}
        if av_token:
            av_headers["Authorization"] = f"Bearer {av_token}"
        try:
            import requests
            av_resp = requests.get(
                "https://raw.githubusercontent.com/koushikshety/Autovideo/main/history.json",
                headers=av_headers,
                timeout=8,
            )
            if av_resp.status_code == 200:
                av_hist = av_resp.json()
                av_entries = len(av_hist.get("daily_runs") or []) if isinstance(av_hist, dict) else 0
                print(
                    f"[DupLock] Autovideo history read OK: HTTP {av_resp.status_code}, "
                    f"entries={av_entries} (token_set={bool(av_token)})."
                )
            else:
                print(
                    f"[DupLock] Warning: could not read private Autovideo history "
                    f"(HTTP {av_resp.status_code}, entries=0; token_set={bool(av_token)})."
                )
        except Exception as err:
            print(f"[DupLock] Warning: Autovideo history fetch failed (entries=0; token_set={bool(av_token)}): {err}")
            av_hist = None
    if isinstance(av_hist, dict):
        for run in av_hist.get("daily_runs") or []:
            if not isinstance(run, dict):
                continue
            d_str = str(run.get("date_ist") or "")
            for id_k in ("anilist_id", "id"):
                if run.get(id_k) is not None:
                    try:
                        av_id = int(run[id_k])
                        blocked_ids.add(av_id)
                        _record_lock_date(id_dates, av_id, d_str)
                    except Exception:
                        pass
            for t_cand in [run.get("title"), run.get("youtube_title"), *(run.get("canonical_titles") or [])]:
                norm_av = normalize_title(t_cand)
                if norm_av:
                    blocked_titles.add(norm_av)
                    _record_lock_date(title_dates, norm_av, d_str)

    print(
        f"[DupLock] Full history lock: {len(blocked_ids)} AniList IDs, "
        f"{len(blocked_titles)} normalized titles ({len(yt_titles)} YouTube, {len(ig_titles)} Instagram)."
    )
    return {
        "ids": blocked_ids,
        "titles": blocked_titles,
        "yt_titles": yt_titles,
        "ig_titles": ig_titles,
        "id_dates": id_dates,
        "title_dates": title_dates,
    }


def get_last_posted_date(item_id, history, media=None, lock=None):
    """Return latest YYYY-MM-DD date this item/title was posted, or '' if never posted."""
    dates = []
    if item_id is not None:
        try:
            mid = int(item_id)
            d = (lock or {}).get("id_dates", {}).get(mid)
            if d:
                dates.append(d)
        except Exception:
            pass
        hd = (history or {}).get(str(item_id))
        if isinstance(hd, str) and len(hd) >= 10:
            dates.append(hd[:10])
    if media is not None and lock:
        t_dates = lock.get("title_dates") or {}
        for alias in extract_canonical_titles(media):
            if alias in t_dates:
                dates.append(t_dates[alias])
    return max(dates) if dates else ""


def is_recently_posted(manga_id, history, media=None, lock=None):
    """True if blocked by safety/blocklist or ever posted across YT/IG/TG/RSS/Autovideo."""
    allowed, _ = check_media_allowed(media if media is not None else manga_id)
    if not allowed:
        return True
    if manga_id is not None:
        try:
            mid = int(manga_id)
            if lock and mid in (lock.get("ids") or set()):
                return True
        except Exception:
            pass
    last_date_str = (history or {}).get(str(manga_id))
    if isinstance(last_date_str, str) and last_date_str.strip():
        return True
    if lock and media is not None:
        all_titles = (
            (lock.get("titles") or set())
            | (lock.get("yt_titles") or set())
            | (lock.get("ig_titles") or set())
        )
        for alias in extract_canonical_titles(media):
            if alias in all_titles:
                return True
    return False

def load_font(size, bold=True):
    path = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    )
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()

MOOD_BGM_POOLS = {
    "epic": [
        "bgm24.mp3", "bgm18.mp3", "bgm23.mp3", "bgm14.mp3", "bgm22.mp3",
        "bgm6.mp3", "bgm20.mp3", "bgm4.mp3", "bgm17.mp3", "bgm.mp3",
    ],
    "dark": [
        "bgm21.mp3", "bgm19.mp3", "bgm15.mp3", "bgm2.mp3", "bgm13.mp3",
        "bgm16.mp3", "bgm9.mp3",
    ],
    "chill": ["bgm1.mp3", "bgm6.mp3", "bgm2.mp3"],
}


def _classify_bgm_mood(genres=""):
    if isinstance(genres, (list, tuple)):
        g = ", ".join(str(x) for x in genres).lower()
    else:
        g = str(genres or "").lower()
    # Priority 1: dark
    if any(k in g for k in ("horror", "thriller", "psychological", "mystery", "dark fantasy", "supernatural", "seinen", "dark")):
        return "dark"
    # Priority 2: epic
    if any(k in g for k in ("action", "adventure", "fantasy", "cultivation", "shonen", "sci-fi", "mecha", "martial arts", "sports", "competition", "boxing", "basketball", "volleyball", "football")):
        return "epic"
    # Priority 3: chill (only if neither dark nor epic matched)
    if any(k in g for k in ("slice of life", "romance", "comedy", "music", "iyashikei", "drama")):
        return "chill"
    return "epic"


def pick_bgm(genres="", history=None):
    """Select a mood-matched BGM track from Music/, avoiding the last 3 used tracks."""
    mood = _classify_bgm_mood(genres)
    pool_files = MOOD_BGM_POOLS.get(mood, MOOD_BGM_POOLS["epic"])
    existing = [os.path.join("Music", fn) for fn in pool_files if os.path.exists(os.path.join("Music", fn))]

    if not existing:
        existing = [
            p for p in (glob.glob("Music/*.mp3") + glob.glob("music/*.mp3"))
            if os.path.exists(p)
        ]
    if not existing:
        return "bgm.mp3" if os.path.exists("bgm.mp3") else None

    recent = []
    if isinstance(history, dict):
        recent = [str(x) for x in (history.get("_recent_bgm") or [])[-3:]]

    candidates = [p for p in existing if os.path.basename(p) not in recent]
    if not candidates:
        candidates = existing

    chosen = random.choice(candidates)
    if isinstance(history, dict):
        updated = (recent + [os.path.basename(chosen)])[-3:]
        history["_recent_bgm"] = updated
    print(f"[BGM] Mood='{mood}' -> selected '{os.path.basename(chosen)}' (recent={recent})")
    return chosen

def draw_pill(draw, W, y, text, font, bg_color, text_color=(255, 255, 255, 255), pad_x=30, pad_y=12):
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x1, x2 = (W - tw) // 2 - pad_x, (W + tw) // 2 + pad_x
    y2 = y + th + pad_y * 2
    draw.rounded_rectangle([x1, y, x2, y2], radius=24, fill=bg_color)
    draw.text(((W - tw) // 2, y + pad_y - 2), text, font=font, fill=text_color)
    return y2

def fit_cover_image(img, target_w, target_h, focal_x=0.5, focal_y=0.5):
    """Aspect-preserving scale-to-cover + focal crop so wide banners never stretch/squish."""
    fx = max(0.0, min(1.0, float(focal_x)))
    fy = max(0.0, min(1.0, float(focal_y)))
    return ImageOps.fit(
        img,
        (int(target_w), int(target_h)),
        method=Image.Resampling.LANCZOS,
        centering=(fx, fy),
    )


def score_cover_candidate(img, prefer_portrait=True):
    """Deterministically score a candidate cover image on resolution, aspect ratio, richness, and borders."""
    if img is None or Image is None:
        return -1e9
    try:
        w, h = img.size
    except Exception:
        return -1e9
    if w <= 0 or h <= 0:
        return -1e9

    # 1. Resolution score (favor high-res extraLarge posters; penalize tiny thumbnails)
    area = float(w * h)
    res_score = min(area / 1_400_000.0, 1.5) * 40.0
    if min(w, h) < 300:
        res_score -= 25.0

    # 2. Aspect ratio score (strongly favor portrait 0.65-0.80 key visuals when prefer_portrait=True)
    ratio = w / float(h)
    if prefer_portrait:
        if 0.55 <= ratio <= 0.85:
            aspect_score = 45.0 - abs(ratio - 0.70) * 30.0
        elif ratio <= 1.20:
            if ratio > 0.85:
                aspect_score = 15.0 - (ratio - 0.85) * 50.0
            else:
                aspect_score = 10.0 - min((0.55 - ratio) * 40.0, 40.0)
        else:
            aspect_score = -40.0 - min((ratio - 1.20) * 25.0, 60.0)
    else:
        aspect_score = 40.0 - min(abs(ratio - 1.50) * 25.0, 80.0)

    # 3. Contrast & sharpness richness (avoid flat/washed-out frames)
    gray = img.convert("L")
    sample = gray.copy()
    sample.thumbnail((320, 320))
    contrast = ImageStat.Stat(sample).stddev[0]
    edges = sample.filter(ImageFilter.FIND_EDGES)
    sharpness = ImageStat.Stat(edges).mean[0]
    richness_score = min(contrast / 55.0, 1.2) * 15.0 + min(sharpness / 25.0, 1.2) * 10.0
    if contrast < 10.0:
        richness_score -= 25.0

    # 4. Dark letterbox / pillarbox border penalty
    sw, sh = sample.size
    border_penalty = 0.0
    if sw >= 20 and sh >= 20:
        pad_x = max(2, int(sw * 0.06))
        pad_y = max(2, int(sh * 0.06))
        top_s = ImageStat.Stat(sample.crop((0, 0, sw, pad_y)))
        bot_s = ImageStat.Stat(sample.crop((0, sh - pad_y, sw, sh)))
        left_s = ImageStat.Stat(sample.crop((0, 0, pad_x, sh)))
        right_s = ImageStat.Stat(sample.crop((sw - pad_x, 0, sw, sh)))
        if (top_s.mean[0] < 18.0 and top_s.stddev[0] < 8.0) or (bot_s.mean[0] < 18.0 and bot_s.stddev[0] < 8.0):
            border_penalty += 12.5
        if (left_s.mean[0] < 18.0 and left_s.stddev[0] < 8.0) or (right_s.mean[0] < 18.0 and right_s.stddev[0] < 8.0):
            border_penalty += 12.5

    return round(res_score + aspect_score + richness_score - border_penalty, 4)


def select_best_cover_image(candidates, prefer_portrait=True):
    """Select the highest-scoring official artwork candidate."""
    valid = [im for im in (candidates or []) if im is not None and hasattr(im, "size")]
    if not valid:
        return None
    return max(valid, key=lambda im: score_cover_candidate(im, prefer_portrait=prefer_portrait))


def _resolve_brand_asset(filename):
    """Locate a KomaVelt brand asset in aniguide/assets or /sdcard/Download."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    for cand in (
        os.path.join(base_dir, "assets", filename),
        os.path.join("/sdcard/Download", filename),
    ):
        if os.path.exists(cand):
            return cand
    return None


def _fit_font_lines(
    draw,
    text,
    font_path,
    start_size,
    min_size,
    max_width,
    max_lines=2,
    stroke_width=6,
    uppercase=True,
):
    """Wrap text into <=max_lines and shrink font size until every line fits max_width."""
    clean = " ".join(str(text or "").strip().split())
    if uppercase:
        clean = clean.upper()
    if not clean:
        return ImageFont.load_default(), []

    def _wrap_for_font(font_obj):
        words = clean.split(" ")
        lines, cur = [], ""
        for w in words:
            cand = f"{cur} {w}".strip()
            bbox = draw.textbbox((0, 0), cand, font=font_obj, stroke_width=stroke_width)
            if bbox[2] - bbox[0] <= max_width or not cur:
                cur = cand
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines

    for sz in range(start_size, min_size - 1, -2):
        font = ImageFont.truetype(font_path, sz) if (font_path and os.path.exists(font_path)) else ImageFont.load_default()
        lines = _wrap_for_font(font)
        if len(lines) <= max_lines and all(
            (draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_width)[2] - draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_width)[0]) <= max_width
            for ln in lines
        ):
            return font, lines

    # Fallback: shrink further if needed and allow one extra line rather than truncating words.
    for sz in range(max(14, min_size - 2), 13, -2):
        font = ImageFont.truetype(font_path, sz) if (font_path and os.path.exists(font_path)) else ImageFont.load_default()
        lines = _wrap_for_font(font)
        if len(lines) <= max_lines + 1 and all(
            (draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_width)[2] - draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_width)[0]) <= max_width
            for ln in lines
        ):
            return font, lines

    font = ImageFont.truetype(font_path, min_size) if (font_path and os.path.exists(font_path)) else ImageFont.load_default()
    lines = _wrap_for_font(font)
    return font, lines[:max_lines + 1]


NOIR_HYPE_SERIES_LABELS = (
    "NEW SEASON",
    "NEW MOVIE",
    "ANIME MOVIE",
    "NEW ANIME",
    "NEW DONGHUA",
    "TOP DONGHUA",
    "COMPLETE SERIES",
    "HIDDEN GEM",
    "WATCH ORDER",
    "SIMILAR PICKS",
)
_BANNED_BADGE_TERMS = ("10/10", "PEAK", "MUST WATCH", "MUST-WATCH", "GOAT")


def _has_cjk(text):
    return bool(re.search(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", str(text or "")))


def _resolve_font_for_text(text, bold=True):
    """Return a TTF/TTC path supporting text (CJK font if available, else DejaVu)."""
    if _has_cjk(text):
        for cand in (
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        ):
            if os.path.exists(cand):
                return cand, True
        return "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", False
    p = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    return p, True


def is_unreleased_media(media_obj=None, is_upcoming=False):
    """Return True if a title is not yet released (no rating or episode count should be shown)."""
    if is_upcoming:
        return True
    m = media_obj or {}
    if str(m.get("status") or "").upper() == "NOT_YET_RELEASED":
        return True
    if str(m.get("format") or "").upper() == "MOVIE" and is_upcoming_movie(m):
        return True
    return False


def derive_noir_hype_series_label(
    category="jp_anime",
    fmt="TV",
    status="",
    season_year=None,
    title="",
    is_watch_order=False,
    is_similar=False,
    episodes=None,
):
    """Return an accurate series label for the title's actual format, status, and category."""
    fmt_u = str(fmt or "").upper()
    st_u = str(status or "").upper()
    title_l = str(title or "").lower()
    is_complete_ona = st_u == "FINISHED" and fmt_u == "ONA" and (episodes is None or int(episodes) > 1)
    if fmt_u == "MOVIE":
        if st_u in ("NOT_YET_RELEASED", "RELEASING") or (season_year and int(season_year) >= 2026):
            return "NEW MOVIE"
        return "ANIME MOVIE"
    if is_watch_order:
        return "WATCH ORDER"
    if is_similar:
        return "SIMILAR PICKS"
    is_sequel = bool(re.search(r"\b(season\s*[2-9]|s[2-9]|part\s*[2-9]|[2-9](?:nd|rd|th)\s+season)\b", title_l))
    if is_sequel and st_u in ("NOT_YET_RELEASED", "RELEASING", ""):
        return "NEW SEASON"
    if str(category or "").lower() in ("cn_donghua", "donghua", "cn"):
        if st_u == "FINISHED":
            return "COMPLETE SERIES" if is_complete_ona else "TOP DONGHUA"
        return "NEW DONGHUA"
    if st_u == "FINISHED":
        return "COMPLETE SERIES" if is_complete_ona else "HIDDEN GEM"
    if st_u in ("NOT_YET_RELEASED", "RELEASING") or (season_year and int(season_year) >= 2026):
        return "NEW ANIME"
    return "HIDDEN GEM"


def sanitize_fact_badge(badge_text="", release_date="", episodes=None, score=None, is_unreleased=False):
    """Return at most one clean source-data fact badge; strip banned hype claims."""
    cand = " ".join(str(badge_text or "").strip().split()).upper()
    if cand and any(b in cand for b in _BANNED_BADGE_TERMS):
        cand = ""
    if not cand:
        if release_date:
            cand = str(release_date).strip().upper()[:24]
        elif episodes and not is_unreleased:
            ep_n = int(episodes)
            cand = "1 EPISODE" if ep_n == 1 else f"{ep_n} EPISODES"
        elif score and not is_unreleased:
            cand = f"{int(score)}% ANILIST"
    if cand and any(b in cand for b in _BANNED_BADGE_TERMS):
        return ""
    return cand[:24]


def _condense_hook_for_thumbnail(hook_text, max_words=5):
    """Return a crisp 2-5 word screen_text hook without cutting mid-phrase."""
    raw = " ".join(str(hook_text or "").strip().split())
    if raw:
        words = [w for w in raw.split() if w]
        if 2 <= len(words) <= max_words:
            return raw
        for sent in re.split(r"(?<=[.!?])\s+", raw):
            s = sent.strip()
            s_words = [w for w in s.split() if w]
            if 2 <= len(s_words) <= max_words:
                return s
        if len(words) > max_words:
            return " ".join(words[:max_words])
        return raw
    return "WORTH WATCHING?"


def _draw_noir_hype_background(src, W=1080, H=1920):
    """Dark purple & gold blurred official-art background with soft glow and light red & cyan lightning."""
    import random

    bg = fit_cover_image(src, W, H, focal_x=0.5, focal_y=0.5).filter(ImageFilter.GaussianBlur(34)).convert("RGBA")
    # Dark purple tint
    purple_tint = Image.new("RGBA", (W, H), (22, 9, 40, 178))
    canvas = Image.alpha_composite(bg, purple_tint)

    # Soft gold & purple radial glow
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    for r, a, col in (
        (560, 42, (255, 195, 55)),
        (380, 52, (255, 210, 75)),
        (460, 36, (130, 55, 210)),
    ):
        cx, cy = W // 2, 790
        gdraw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(col[0], col[1], col[2], a))
    glow = glow.filter(ImageFilter.GaussianBlur(65))
    canvas = Image.alpha_composite(canvas, glow)

    # Subtle light red & cyan lightning accents along background edges
    bolts = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(bolts)
    rng = random.Random(42)
    for start_x, col in ((85, (255, 70, 105, 130)), (W - 85, (0, 235, 255, 130))):
        pts = [(start_x, 220)]
        x, y = start_x, 220
        for _ in range(7):
            x += rng.randint(-42, 42)
            y += rng.randint(155, 220)
            pts.append((max(18, min(W - 18, x)), min(H - 180, y)))
        bdraw.line(pts, fill=col, width=4)
    bolts = bolts.filter(ImageFilter.GaussianBlur(1.5))
    return Image.alpha_composite(canvas, bolts)


def validate_noir_hype_thumbnail(
    meta,
    cover_img=None,
    expected_anilist_id=None,
    actual_anilist_id=None,
):
    """Automatically verify AniList ID, full-width unframed art, 3-5 word question hook, and 1080x1440 safe area."""
    reasons = []
    SAFE_TOP, SAFE_BOTTOM, W = 240, 1680, 1080

    if expected_anilist_id is not None and actual_anilist_id is not None:
        if str(expected_anilist_id) != str(actual_anilist_id):
            reasons.append(f"anilist_id_mismatch:{actual_anilist_id}!={expected_anilist_id}")

    if cover_img is None:
        reasons.append("missing_art")
    else:
        sw, sh = cover_img.size
        if sw < 300 or sh < 300:
            reasons.append(f"art_too_small:{sw}x{sh}")

    if not isinstance(meta, dict):
        reasons.append("missing_layout_meta")
        return False, reasons

    if meta.get("has_frame", True):
        reasons.append("cover_has_frame")

    art_box = meta.get("art_box")
    if not art_box or len(art_box) != 4:
        reasons.append("missing_art_box")
    else:
        ax0, ay0, ax1, ay1 = art_box
        if (ax1 - ax0) < 1040:
            reasons.append(f"art_not_full_width:{ax1 - ax0}")
        if (ay1 - ay0) < 240:
            reasons.append(f"rendered_art_too_small:{ax1 - ax0}x{ay1 - ay0}")

    hook_txt = str(meta.get("hook_text") or "").strip()
    if meta.get("style") != "simple_fallback":
        h_words = [w for w in hook_txt.split() if w]
        if not (2 <= len(h_words) <= 6):
            reasons.append(f"invalid_thumbnail_hook:{hook_txt!r}")

    for key in ("logo_box", "label_box", "text_box", "wolf_box"):
        bx = meta.get(key)
        if not bx:
            continue
        x0, y0, x1, y1 = bx
        if x0 < 0 or x1 > W or y0 < SAFE_TOP or y1 > SAFE_BOTTOM:
            reasons.append(f"{key}_outside_safe_area:{bx}")

    def _overlaps(b1, b2, pad=0):
        if not b1 or not b2:
            return False
        return not (b1[2] - pad <= b2[0] or b2[2] - pad <= b1[0] or b1[3] - pad <= b2[1] or b2[3] - pad <= b1[1])

    if _overlaps(meta.get("text_box"), meta.get("wolf_box"), pad=2):
        reasons.append("text_overlaps_wolf")

    if meta.get("unreadable_cjk"):
        reasons.append("unreadable_cjk_glyphs")
    if meta.get("text_overflow"):
        reasons.append("text_overflow")

    return len(reasons) == 0, reasons


def build_simple_cover_fallback(cover_img, out_path, anilist_id=None):
    """Simple fallback: uncropped full-width official art on blurred dark bg + small K mark."""
    if cover_img is None or Image is None:
        return None, {"art_box": None}
    W, H = 1080, 1920
    SAFE_TOP = 240
    src = cover_img.convert("RGB")
    canvas = _draw_noir_hype_background(src, W=W, H=H)

    fg_w = W
    fg_h = max(1, int(round(src.height * (W / float(max(1, src.width))))))
    fg = src.resize((fg_w, fg_h), Image.Resampling.LANCZOS).convert("RGBA")
    ay0 = max(210, (1160 - fg_h) // 2) if src.width > src.height else 0
    canvas.alpha_composite(fg, (0, ay0))

    logo_box = None
    logo_path = _resolve_brand_asset("logo_mark.png")
    if logo_path:
        try:
            with Image.open(logo_path) as lm_raw:
                lm = lm_raw.convert("RGBA")
                lw = 132
                lh = max(1, int(round(lm.height * (lw / float(lm.width)))))
                lm = lm.resize((lw, lh), Image.Resampling.LANCZOS)
                lx, ly = 44, SAFE_TOP + 12
                canvas.alpha_composite(lm, (lx, ly))
                logo_box = (lx, ly, lx + lw, ly + lh)
        except Exception:
            pass

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    canvas.convert("RGB").save(out_path, "JPEG", quality=92)
    return out_path, {
        "style": "simple_fallback",
        "has_frame": False,
        "anilist_id": anilist_id,
        "art_box": (0, ay0, fg_w, ay0 + fg_h),
        "logo_box": logo_box,
    }


def build_noir_hype_cover(
    cover_img,
    out_path,
    hook_text="",
    title="",
    series_label="HIDDEN GEM",
    fact_badge="",
    anilist_id=None,
):
    """Render full-width unframed KomaVelt thumbnail matching thumbnail_target.jpg."""
    if cover_img is None or Image is None:
        raise ValueError("cover_img and Pillow are required for build_noir_hype_cover")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)

    W, H = 1080, 1920
    SAFE_TOP, SAFE_BOTTOM = 240, 1680
    src = cover_img.convert("RGB")

    # 1. Base blurred official-art canvas (fills all space if art is wide or short)
    bg = fit_cover_image(src, W, H, focal_x=0.5, focal_y=0.5).filter(ImageFilter.GaussianBlur(30)).convert("RGBA")
    canvas = Image.alpha_composite(bg, Image.new("RGBA", (W, H), (16, 10, 32, 115)))

    # 2. Full-width unframed official art (never crop faces; top-align tall art, center-blur wide art)
    is_wide = src.width > src.height
    fg_w = W
    fg_h = max(1, int(round(src.height * (W / float(max(1, src.width))))))
    fg = src.resize((fg_w, fg_h), Image.Resampling.LANCZOS).convert("RGBA")
    if is_wide:
        ay0 = max(210, (1120 - fg_h) // 2)
        # Soft top/bottom 28px alpha feather so wide art blends seamlessly into blurred art
        alpha_mask = Image.new("L", (fg_w, fg_h), 255)
        am_draw = ImageDraw.Draw(alpha_mask)
        fade_px = min(32, fg_h // 6)
        for dy in range(fade_px):
            a_val = int(255 * (dy + 1) / float(max(1, fade_px)))
            am_draw.line([(0, dy), (fg_w, dy)], fill=a_val)
            am_draw.line([(0, fg_h - 1 - dy), (fg_w, fg_h - 1 - dy)], fill=a_val)
        fg.putalpha(alpha_mask)
    else:
        ay0 = 0
    canvas.alpha_composite(fg, (0, ay0))
    art_box = (0, ay0, fg_w, ay0 + fg_h)

    # 3. Bottom dark gradient fade (y=940..1380 -> solid #100A20 at bottom)
    grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    grad_top, grad_solid = 940, 1380
    for y in range(grad_top, H):
        if y < grad_solid:
            a = int(250 * ((y - grad_top) / float(grad_solid - grad_top)) ** 1.25)
        else:
            a = 252
        gdraw.line([(0, y), (W, y)], fill=(16, 10, 32, a))
    canvas = Image.alpha_composite(canvas, grad)

    # 4. Subtle red (left) & cyan (right) edge neon accents
    edges = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    edraw = ImageDraw.Draw(edges)
    edraw.line([(6, 0), (6, H)], fill=(255, 55, 95, 210), width=5)
    edraw.line([(W - 7, 0), (W - 7, H)], fill=(0, 230, 255, 210), width=5)
    canvas = Image.alpha_composite(canvas, edges)

    # 5. Top-left K mark & Top-right series label pill (inside central 1080x1440)
    logo_box = None
    logo_path = _resolve_brand_asset("logo_mark.png")
    if logo_path:
        try:
            with Image.open(logo_path) as lm_raw:
                lm = lm_raw.convert("RGBA")
                lw = 110
                lh = max(1, int(round(lm.height * (lw / float(lm.width)))))
                lm = lm.resize((lw, lh), Image.Resampling.LANCZOS)
                lx, ly = 44, SAFE_TOP + 10
                canvas.alpha_composite(lm, (lx, ly))
                logo_box = (lx, ly, lx + lw, ly + lh)
        except Exception as err:
            print(f"[Cover] Warning: failed placing logo_mark.png: {err}")

    lbl_txt = str(series_label or "HIDDEN GEM").strip().upper()
    if lbl_txt not in NOIR_HYPE_SERIES_LABELS:
        lbl_txt = "HIDDEN GEM"

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    lbl_font_p, _ = _resolve_font_for_text(lbl_txt, bold=True)
    lbl_font = ImageFont.truetype(lbl_font_p, 32) if os.path.exists(lbl_font_p) else ImageFont.load_default()
    lbb = odraw.textbbox((0, 0), lbl_txt, font=lbl_font)
    lb_w, lb_h = (lbb[2] - lbb[0]) + 40, (lbb[3] - lbb[1]) + 24
    lb_x, lb_y = W - lb_w - 44, SAFE_TOP + 22
    odraw.rounded_rectangle([lb_x, lb_y, lb_x + lb_w, lb_y + lb_h], radius=16, fill=(22, 12, 44, 232), outline=(255, 214, 70, 255), width=3)
    odraw.text((lb_x + 20, lb_y + 10), lbl_txt, font=lbl_font, fill=(255, 214, 70, 255))
    label_box = (lb_x, lb_y, lb_x + lb_w, lb_y + lb_h)
    canvas = Image.alpha_composite(canvas, overlay)

    # 6. Bottom-right wolf inside central 1080x1440
    wolf_w = 230
    wolf_box = None
    wolf_path = _resolve_brand_asset("wolf_clean.png")
    if wolf_path:
        try:
            with Image.open(wolf_path) as wf_raw:
                wf = wf_raw.convert("RGBA")
                bb = wf.getbbox()
                if bb:
                    wf = wf.crop(bb)
                wolf_h = max(1, int(round(wf.height * (wolf_w / float(wf.width)))))
                wf = wf.resize((wolf_w, wolf_h), Image.Resampling.LANCZOS)
                wx = W - wolf_w - 14
                wy = SAFE_BOTTOM - wolf_h - 10
                canvas.alpha_composite(wf, (wx, wy))
                wolf_box = (wx, wy, wx + wolf_w, wy + wolf_h)
        except Exception as err:
            print(f"[Cover] Warning: failed placing wolf_clean.png: {err}")

    # 7. Huge 2-line question (Line 1 white, Line 2 yellow) + Series title below
    text_ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    tdraw = ImageDraw.Draw(text_ov)
    x0 = 52
    max_hook_w = W - x0 * 2
    max_title_w = W - wolf_w - x0 - 30
    y_cur = 1175

    hook_str = _condense_hook_for_thumbnail(hook_text, max_words=6)
    title_str = " ".join(str(title or "").strip().split()).upper()
    unreadable_cjk = False
    text_overflow = False

    if hook_str:
        h_font_p, ok_cjk = _resolve_font_for_text(hook_str, bold=True)
        if not ok_cjk:
            unreadable_cjk = True
        h_words = hook_str.upper().split()
        # Split cleanly into 2 balanced lines
        if len(h_words) >= 4:
            l1 = " ".join(h_words[:2])
            l2 = " ".join(h_words[2:])
            cand_lines = [l1, l2]
        elif len(h_words) == 3:
            cand_lines = [h_words[0], " ".join(h_words[1:])]
        else:
            cand_lines = [hook_str.upper()]
        h_font = ImageFont.load_default()
        for sz in range(92, 42, -4):
            tf = ImageFont.truetype(h_font_p, sz) if os.path.exists(h_font_p) else ImageFont.load_default()
            if all((tdraw.textbbox((0, 0), ln, font=tf, stroke_width=8)[2] - tdraw.textbbox((0, 0), ln, font=tf, stroke_width=8)[0]) <= max_hook_w for ln in cand_lines):
                h_font = tf
                break
        for li, ln in enumerate(cand_lines):
            bb = tdraw.textbbox((0, 0), ln, font=h_font, stroke_width=8)
            if (bb[2] - bb[0]) > max_hook_w:
                text_overflow = True
            fill_col = (255, 255, 255, 255) if li == 0 and len(cand_lines) > 1 else (255, 214, 70, 255)
            tdraw.text((x0, y_cur), ln, font=h_font, fill=fill_col, stroke_width=8, stroke_fill=(10, 6, 20, 255))
            y_cur += (bb[3] - bb[1]) + 18
        y_cur += 14

    if title_str:
        t_font_p, ok_cjk_t = _resolve_font_for_text(title_str, bold=True)
        if not ok_cjk_t:
            unreadable_cjk = True
        t_font, t_lines = _fit_font_lines(
            tdraw,
            title_str,
            t_font_p,
            start_size=40,
            min_size=22,
            max_width=max_title_w,
            max_lines=3,
            stroke_width=4,
            uppercase=True,
        )
        for ln in t_lines:
            bb = tdraw.textbbox((0, 0), ln, font=t_font, stroke_width=4)
            if (bb[2] - bb[0]) > max_title_w:
                text_overflow = True
            tdraw.text((x0, y_cur), ln, font=t_font, fill=(255, 255, 255, 255), stroke_width=4, stroke_fill=(10, 6, 20, 255))
            y_cur += (bb[3] - bb[1]) + 10

    if y_cur > SAFE_BOTTOM - 8:
        text_overflow = True

    canvas = Image.alpha_composite(canvas, text_ov)
    canvas.convert("RGB").save(out_path, "JPEG", quality=92)
    text_box = (x0, 1175, x0 + max_title_w, min(SAFE_BOTTOM - 8, y_cur))
    meta = {
        "style": "noir_hype_v4",
        "has_frame": False,
        "anilist_id": anilist_id,
        "art_box": art_box,
        "logo_box": logo_box,
        "label_box": label_box,
        "text_box": text_box,
        "wolf_box": wolf_box,
        "hook_text": hook_str,
        "series_label": lbl_txt,
        "title": title_str,
        "unreadable_cjk": unreadable_cjk,
        "text_overflow": text_overflow,
    }
    return out_path, meta


def build_noir_hype_with_fallback(
    cover_img,
    out_path,
    hook_text="",
    title="",
    series_label="HIDDEN GEM",
    fact_badge="",
    anilist_id=None,
    expected_anilist_id=None,
):
    """Build Noir Hype thumbnail, auto-check it, fallback to simple art+K mark if needed, or skip fail-open."""
    if cover_img is None:
        print("[Cover] Skipped custom thumbnail: missing_art")
        return None, False, ["missing_art"]
    _, meta = build_noir_hype_cover(
        cover_img,
        out_path,
        hook_text=hook_text,
        title=title,
        series_label=series_label,
        fact_badge=fact_badge,
        anilist_id=anilist_id,
    )
    ok, reasons = validate_noir_hype_thumbnail(
        meta, cover_img=cover_img, expected_anilist_id=expected_anilist_id, actual_anilist_id=anilist_id
    )
    if ok:
        return out_path, True, []
    print(f"[Cover] Primary Noir Hype check failed ({reasons}); trying simple fallback...")
    _, fb_meta = build_simple_cover_fallback(cover_img, out_path, anilist_id=anilist_id)
    fb_ok, fb_reasons = validate_noir_hype_thumbnail(
        fb_meta, cover_img=cover_img, expected_anilist_id=expected_anilist_id, actual_anilist_id=anilist_id
    )
    if fb_ok:
        return out_path, True, reasons
    print(f"[Cover] Fallback cover check also failed ({fb_reasons}); skipping custom thumbnail (video will still post).")
    if os.path.exists(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass
    return None, False, fb_reasons


def build_fullbleed_cover(cover_img, out_path, hook_text="", title="", badge="", subtitle="", art_has_title=None, anilist_id=None):
    """Compatibility wrapper: renders the single KomaVelt Noir Hype thumbnail with auto-validation & fallback."""
    out_p, ok, _ = build_noir_hype_with_fallback(
        cover_img,
        out_path,
        hook_text=hook_text,
        title=title,
        series_label="HIDDEN GEM",
        fact_badge=badge,
        anilist_id=anilist_id,
    )
    return out_p or out_path


def fetch_official_media_visuals(media_obj, pool_imgs=None, max_extra=4):
    """Fetch distinct official AniList banner/character portraits & Jikan pictures (no duplicate cover crops)."""
    visuals = []
    seen_sizes = set()
    for idx, im in enumerate(pool_imgs or []):
        if im is None:
            continue
        w, h = im.size
        ratio_bucket = round(w / max(1, h), 2)
        if idx > 0 and ratio_bucket < 1.0 and any(round(v["img"].size[0] / max(1, v["img"].size[1]), 2) == ratio_bucket for v in visuals):
            continue
        label = "Official Banner" if ratio_bucket >= 1.35 else "Official Key Visual"
        visuals.append({"img": im, "label": label})
        seen_sizes.add((w, h))

    m_obj = media_obj or {}
    extra_candidates = []
    for node in ((m_obj.get("characters") or {}).get("nodes") or []):
        img_url = ((node.get("image") or {}).get("large") or "").strip()
        cname = ((node.get("name") or {}).get("full") or "").strip()
        if img_url and "default.jpg" not in img_url:
            extra_candidates.append((img_url, f"Character: {cname}" if cname else "Featured Character"))

    id_mal = m_obj.get("idMal")
    if id_mal and len(extra_candidates) < max_extra:
        try:
            req = urllib.request.Request(
                f"https://api.jikan.moe/v4/anime/{int(id_mal)}/pictures",
                headers={"User-Agent": "KomaVelt-RSS-Bot/1.0"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                jdata = json.loads(resp.read().decode("utf-8", errors="replace"))
            for pic in (jdata.get("data") or [])[:3]:
                jpg_url = ((pic.get("jpg") or {}).get("large_image_url") or (pic.get("jpg") or {}).get("image_url") or "").strip()
                if jpg_url:
                    extra_candidates.append((jpg_url, "Official Visual"))
        except Exception:
            pass

    added = 0
    for url, lbl in extra_candidates:
        if added >= max_extra:
            break
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "KomaVelt-RSS-Bot/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                im = Image.open(io.BytesIO(resp.read())).convert("RGB")
            if min(im.size) >= 180 and im.size not in seen_sizes:
                visuals.append({"img": im, "label": lbl})
                seen_sizes.add(im.size)
                added += 1
        except Exception:
            pass
    return visuals


def _fit_complete_sentences(text, max_chars=130):
    """Return text ending strictly at a complete sentence boundary (., !, or ?) within max_chars."""
    clean = strip_editorial_notes(sanitize_text(text or ""))
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean if clean[-1] in ".!?" else clean.rstrip(",;:-") + "."
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    picked = ""
    for sent in sentences:
        cand = f"{picked} {sent}".strip() if picked else sent
        if len(cand) <= max_chars:
            picked = cand
        else:
            break
    if picked and picked[-1] in ".!?":
        return picked
    # If even the first sentence exceeds max_chars, trim at clause boundary and end cleanly with '.'
    sub = clean[:max_chars].rsplit(" ", 1)[0].rstrip(",;:-")
    return (sub + ".") if sub else ""


def build_reel_info_cards(
    cover,
    title,
    genres,
    score,
    synopsis,
    out_dir,
    prefix="info",
    media_label="ANIME",
    media_obj=None,
    extra_visuals=None,
):
    """Build genuinely distinct 1080x1920 visual & info cards (complete sentences, zero duplicate ending CTAs)."""
    if cover is None or Image is None:
        return []
    os.makedirs(out_dir, exist_ok=True)
    W, H = 1080, 1920
    accent = (0, 200, 230, 255) if media_label == "DONGHUA" else (230, 30, 65, 255)
    accent_soft = (0, 200, 230, 85) if media_label == "DONGHUA" else (230, 30, 65, 85)
    out_paths = []
    card_idx = 0

    def _base_canvas(src_img):
        bg = fit_cover_image(src_img, W, H, focal_x=0.5, focal_y=0.5).filter(ImageFilter.GaussianBlur(18))
        overlay = Image.new("RGBA", (W, H), (8, 10, 18, 135))
        return Image.alpha_composite(bg.convert("RGBA"), overlay)

    def _draw_lower_safe_bar(draw, heading, body_text):
        # Safe lower-left zone: x=70..900, y=1325..1505 (clear of captions y~1100..1280, YT buttons x>=920, YT title y>=1580)
        draw.rounded_rectangle([70, 1325, 900, 1505], radius=22, fill=(14, 18, 30, 215), outline=accent, width=3)
        h_font_p, _ = _resolve_font_for_text(heading, bold=True)
        h_font, h_lines = _fit_font_lines(
            draw, heading, h_font_p, start_size=28, min_size=20, max_width=775, max_lines=1, stroke_width=0, uppercase=False
        )
        draw.text((100, 1348), h_lines[0] if h_lines else heading[:38], font=h_font, fill=(255, 213, 79, 255))
        b_font_p, _ = _resolve_font_for_text(body_text, bold=True)
        b_font, wrapped = _fit_font_lines(
            draw, body_text, b_font_p, start_size=30, min_size=20, max_width=775, max_lines=2, stroke_width=0, uppercase=False
        )
        for li, line in enumerate(wrapped[:2]):
            draw.text((100, 1396 + li * 40), line, font=b_font, fill=(240, 244, 252, 255))

    # 1. Distinct official visual cards (banner / character portraits / Jikan pictures — skipping duplicate cover)
    for vis in (extra_visuals or [])[1:4]:
        img = vis.get("img")
        lbl = str(vis.get("label") or "Official Visual")
        if img is None:
            continue
        canvas = _base_canvas(img)
        draw = ImageDraw.Draw(canvas)
        is_wide = (img.size[0] / max(1, img.size[1])) >= 1.25
        tw, th = (900, 520) if is_wide else (640, 760)
        cx, cy = (W - tw) // 2, 430 if is_wide else 340
        fitted = fit_cover_image(img, tw, th, focal_x=0.5, focal_y=0.35)
        draw.rounded_rectangle([cx - 8, cy - 8, cx + tw + 8, cy + th + 8], radius=20, fill=accent_soft)
        canvas.paste(fitted, (cx, cy))
        _draw_lower_safe_bar(draw, lbl.upper(), f"{title} features {genres or media_label}.")
        out_p = os.path.join(out_dir, f"{prefix}_vis_{card_idx}.jpg")
        canvas.convert("RGB").save(out_p, "JPEG", quality=90)
        out_paths.append(out_p)
        card_idx += 1

    m_obj = media_obj or {}
    unreleased = is_unreleased_media(m_obj)
    fmt = str(m_obj.get("format") or ("MOVIE" if media_label == "MOVIE" else "SERIES")).upper()
    eps = None if unreleased else m_obj.get("episodes")
    eff_score = None if unreleased else score
    status = str(m_obj.get("status") or "FINISHED").replace("_", " ").title()
    sd = m_obj.get("startDate") or {}
    year = str(sd.get("year") or m_obj.get("seasonYear") or "")
    studios = [s.get("name") for s in ((m_obj.get("studios") or {}).get("nodes") or []) if s.get("name")]
    studio_str = studios[0] if studios else "Official Studio"

    # 2. Info Card A: Story Premise (complete sentences only, official art behind)
    canvas = _base_canvas(cover)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([80, 380, 1000, 960], radius=28, fill=(14, 18, 34, 195), outline=accent, width=3)
    draw.text((125, 420), "STORY PREMISE", font=load_font(34, bold=True), fill=(255, 213, 79, 255))
    premise_clean = _fit_complete_sentences(synopsis or f"{title} is a {genres or media_label} story.", max_chars=105)
    syn_lines = textwrap.wrap(premise_clean, width=30)[:4]
    syn_font = load_font(38, bold=True)
    for li, line in enumerate(syn_lines):
        draw.text((125, 495 + li * 62), line, font=syn_font, fill=(248, 250, 255, 255))
    if genres:
        draw.text((125, 865), f"{genres[:34]}", font=load_font(32, bold=True), fill=(125, 211, 252, 255))
    _draw_lower_safe_bar(draw, f"{media_label} • {fmt}", f"Produced by {studio_str}" + (f" ({year})." if year else "."))
    out_p = os.path.join(out_dir, f"{prefix}_info_{card_idx}.jpg")
    canvas.convert("RGB").save(out_p, "JPEG", quality=90)
    out_paths.append(out_p)
    card_idx += 1

    # 3. Info Card B: Quick Facts (at most 3 short facts, no duplicate CTA box)
    canvas = _base_canvas(cover)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([80, 360, 1000, 1020], radius=28, fill=(10, 30, 46, 195), outline=(125, 211, 252, 255), width=3)
    draw.text((125, 400), "QUICK FACTS", font=load_font(34, bold=True), fill=(125, 211, 252, 255))
    ep_n = int(eps) if eps else 0
    ep_key = "EPISODE" if ep_n == 1 else "EPISODES"
    ep_val = "1 Episode" if ep_n == 1 else f"{ep_n} Episodes"
    facts = [
        ("FORMAT", fmt),
        (ep_key if eps else "STATUS", ep_val if eps else status),
        ("ANILIST SCORE" if eff_score else "STUDIO", f"{eff_score}% Rated" if eff_score else studio_str[:22]),
    ][:3]
    k_font = load_font(26, bold=True)
    v_font = load_font(44, bold=True)
    for fi, (fk, fv) in enumerate(facts):
        fy = 475 + fi * 165
        draw.rounded_rectangle([125, fy, 955, fy + 140], radius=18, fill=(24, 30, 50, 215))
        draw.text((155, fy + 20), fk, font=k_font, fill=(148, 163, 184, 255))
        draw.text((155, fy + 64), fv, font=v_font, fill=(255, 255, 255, 255))
    out_p = os.path.join(out_dir, f"{prefix}_info_{card_idx}.jpg")
    canvas.convert("RGB").save(out_p, "JPEG", quality=90)
    out_paths.append(out_p)
    card_idx += 1

    # 4. Info Card C: Title & Rating Summary (clean visual card, ending CTA handled uniformly at t>=dur-2.0)
    canvas = _base_canvas(cover)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([80, 390, 1000, 990], radius=28, fill=(32, 18, 34, 195), outline=(245, 180, 0, 255), width=3)
    max_card_w = 830
    score_big = f"★ {eff_score}% ON ANILIST" if eff_score else f"{media_label} • {fmt}" + (f" ({year})" if year else "")
    sc_font_p, _ = _resolve_font_for_text(score_big, bold=True)
    sc_font, sc_lines = _fit_font_lines(
        draw, score_big, sc_font_p, start_size=44, min_size=26, max_width=max_card_w, max_lines=1, stroke_width=0, uppercase=False
    )
    draw.text((125, 445), sc_lines[0] if sc_lines else score_big, font=sc_font, fill=(255, 213, 79, 255))

    t_font_p, _ = _resolve_font_for_text(title, bold=True)
    t_font, t_lines = _fit_font_lines(
        draw, title, t_font_p, start_size=48, min_size=24, max_width=max_card_w, max_lines=3, stroke_width=0, uppercase=False
    )
    y_title = 540
    for ln in t_lines:
        bb = draw.textbbox((0, 0), ln, font=t_font)
        draw.text((125, y_title), ln, font=t_font, fill=(255, 255, 255, 255))
        y_title += (bb[3] - bb[1]) + 14

    genre_txt = f"{genres or media_label}"
    g_font_p, _ = _resolve_font_for_text(genre_txt, bold=True)
    g_font, g_lines = _fit_font_lines(
        draw, genre_txt, g_font_p, start_size=34, min_size=22, max_width=max_card_w, max_lines=2, stroke_width=0, uppercase=False
    )
    y_genre = max(660, y_title + 16)
    for ln in g_lines:
        bb = draw.textbbox((0, 0), ln, font=g_font)
        draw.text((125, y_genre), ln, font=g_font, fill=(186, 230, 253, 255))
        y_genre += (bb[3] - bb[1]) + 10
    out_p = os.path.join(out_dir, f"{prefix}_info_{card_idx}.jpg")
    canvas.convert("RGB").save(out_p, "JPEG", quality=90)
    out_paths.append(out_p)
    return out_paths


def generate_multicrop_cards(cover_images, out_dir, prefix="card", media_label="ANIME", target_count=6):
    """Generate 5-6 visually distinct 1080x1920 cover-cropped card frames across poster/banner/characters."""
    if not cover_images or Image is None:
        return []
    os.makedirs(out_dir, exist_ok=True)
    # Deduplicate identical/same-size duplicate URLs (e.g., coverImage.extraLarge vs coverImage.large)
    unique_imgs = []
    seen_dims = set()
    for im in cover_images:
        if im is None:
            continue
        w, h = im.size
        ratio_bucket = round(w / max(1, h), 2)
        if ratio_bucket in seen_dims and len(cover_images) > 1:
            # Keep if significantly different resolution or aspect
            if any(abs(im.size[0] - u.size[0]) < 80 and abs(im.size[1] - u.size[1]) < 80 for u in unique_imgs):
                continue
            # Also skip if it's just a downscaled copy of the exact same portrait poster
            if ratio_bucket < 1.0 and any(round(u.size[0] / max(1, u.size[1]), 2) == ratio_bucket for u in unique_imgs):
                continue
        seen_dims.add(ratio_bucket)
        unique_imgs.append(im)
    if not unique_imgs:
        unique_imgs = [im for im in cover_images if im is not None]

    # (focal_x, focal_y, target_w, target_h, crop_box(x0, y0, x1, y1))
    focal_specs = [
        (0.50, 0.35, 680, 740, (0.00, 0.00, 1.00, 1.00)),
        (0.50, 0.20, 760, 820, (0.12, 0.02, 0.88, 0.62)),
        (0.25, 0.42, 700, 780, (0.00, 0.12, 0.64, 0.82)),
        (0.75, 0.42, 700, 780, (0.36, 0.12, 1.00, 0.82)),
        (0.50, 0.68, 740, 800, (0.10, 0.34, 0.90, 0.98)),
        (0.50, 0.50, 820, 900, (0.16, 0.16, 0.84, 0.84)),
    ]
    W, H = 1080, 1920
    glow_color = (0, 200, 230, 85) if media_label == "DONGHUA" else (230, 30, 65, 85)
    out_paths = []
    count = max(5, int(target_count))
    for idx in range(count):
        src = unique_imgs[idx % len(unique_imgs)]
        fx, fy, tw, th, box = focal_specs[idx % len(focal_specs)]
        sw, sh = src.size
        x0 = int(round(sw * box[0]))
        y0 = int(round(sh * box[1]))
        x1 = max(x0 + 64, int(round(sw * box[2])))
        y1 = max(y0 + 64, int(round(sh * box[3])))
        region = src.crop((x0, y0, min(sw, x1), min(sh, y1)))
        bg = fit_cover_image(src, W, H, focal_x=fx, focal_y=fy).filter(ImageFilter.GaussianBlur(36))
        overlay = Image.new("RGBA", (W, H), (8, 10, 18, 205))
        canvas = Image.alpha_composite(bg.convert("RGBA"), overlay)
        cropped = fit_cover_image(region, tw, th, focal_x=fx, focal_y=fy)
        cx = (W - tw) // 2
        cy = 340 - max(0, (th - 740) // 4)
        shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            [cx - 12, cy + 16, cx + tw + 12, cy + th + 24], radius=22, fill=(0, 0, 0, 185)
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(24))
        canvas = Image.alpha_composite(canvas, shadow)
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle([cx - 8, cy - 8, cx + tw + 8, cy + th + 8], radius=20, fill=glow_color)
        draw.rounded_rectangle([cx - 4, cy - 4, cx + tw + 4, cy + th + 4], radius=18, fill=(255, 255, 255, 65))
        canvas.paste(cropped, (cx, cy))
        out_p = os.path.join(out_dir, f"{prefix}_crop_{idx}.jpg")
        canvas.convert("RGB").save(out_p, "JPEG", quality=90)
        out_paths.append(out_p)
    return out_paths


def build_graphic(cover, title, genres, score, W, H, out_path, media_label="MANGA"):
    bg = fit_cover_image(cover, W, H, focal_x=0.5, focal_y=0.5).filter(ImageFilter.GaussianBlur(28))
    overlay = Image.new("RGBA", (W, H), (10, 12, 20, 195))
    canvas = Image.alpha_composite(bg.convert("RGBA"), overlay)
    draw = ImageDraw.Draw(canvas)

    is_reel = H > 1500
    if not is_reel:
        badge_font = load_font(28, bold=True)
        draw_pill(draw, W, 40, "ORIGINAL MANGA DEALS • AMAZON INDIA", badge_font, (230, 0, 35, 255))

    target_h = 740 if is_reel else 650
    target_w = 620 if is_reel else 520
    cover_resized = fit_cover_image(cover, target_w, target_h, focal_x=0.5, focal_y=0.40)
    cx = (W - target_w) // 2
    cy = 340 if is_reel else 135

    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        [cx - 12, cy + 16, cx + target_w + 12, cy + target_h + 24], radius=20, fill=(0, 0, 0, 175)
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(22))
    canvas = Image.alpha_composite(canvas, shadow)
    draw = ImageDraw.Draw(canvas)

    # Subtle crimson/cyan glow edge around official key visual
    glow_color = (0, 200, 230, 95) if media_label == "DONGHUA" else (230, 30, 65, 95)
    draw.rounded_rectangle([cx - 8, cy - 8, cx + target_w + 8, cy + target_h + 8], radius=18, fill=glow_color)
    draw.rounded_rectangle([cx - 4, cy - 4, cx + target_w + 4, cy + target_h + 4], radius=16, fill=(255, 255, 255, 70))
    canvas.paste(cover_resized, (cx, cy))

    if score:
        score_font = load_font(26, bold=True)
        score_label = f"★ {score}% ANILIST" if is_reel else f"★ {score}% RATED ON ANILIST"
        draw_pill(draw, W, cy + target_h - 24, score_label, score_font, (245, 180, 0, 255), (15, 15, 20, 255), pad_x=24, pad_y=10)

    if not is_reel:
        t_font_p, _ = _resolve_font_for_text(title, bold=True)
        title_font, lines = _fit_font_lines(
            draw, title, t_font_p, start_size=46, min_size=26, max_width=W - 100, max_lines=3, stroke_width=0, uppercase=False
        )
        y_text = cy + target_h + 44
        for line in lines:
            tb = draw.textbbox((0, 0), line, font=title_font)
            draw.text(((W - (tb[2] - tb[0])) // 2, y_text), line, font=title_font, fill=(255, 255, 255, 255))
            y_text += (tb[3] - tb[1]) + 12

        if media_label == "DONGHUA":
            sub_text = f"{genres}  |  Watch Order & Guide" if genres else "Canon Watch Order & Guide"
        else:
            sub_text = f"{genres}  |  Watch Order & Box Sets" if genres else "Canon Watch Order & Box Sets"
        s_font_p, _ = _resolve_font_for_text(sub_text, bold=False)
        sub_font, sub_lines = _fit_font_lines(
            draw, sub_text, s_font_p, start_size=26, min_size=18, max_width=W - 100, max_lines=2, stroke_width=0, uppercase=False
        )
        y_sub = y_text + 8
        for s_ln in sub_lines:
            sb = draw.textbbox((0, 0), s_ln, font=sub_font)
            draw.text(((W - (sb[2] - sb[0])) // 2, y_sub), s_ln, font=sub_font, fill=(200, 210, 225, 255))
            y_sub += (sb[3] - sb[1]) + 6

        brand_font = load_font(28, bold=True)
        brand_text = "WATCH ORDER & MANGA  •  LINK IN BIO"
        bb = draw.textbbox((0, 0), brand_text, font=brand_font)
        draw.text(((W - (bb[2] - bb[0])) // 2, 1160), brand_text, font=brand_font, fill=(0, 229, 255, 255))

    canvas.convert("RGB").save(out_path, "JPEG", quality=90)

def build_reel_slide2(cover, title, short_desc, out_path, media_label="MANGA"):
    """Build clean alternate visual-only key-art frame (no white card, no colliding PIL headers/IG clutter)."""
    W, H = 1080, 1920
    bg = fit_cover_image(cover, W, H, focal_x=0.5, focal_y=0.5).filter(ImageFilter.GaussianBlur(38))
    overlay = Image.new("RGBA", (W, H), (8, 10, 18, 208))
    canvas = Image.alpha_composite(bg.convert("RGBA"), overlay)

    # Dramatic center-cropped close-up of the official AniList key visual framed in y=340..1080
    target_w, target_h = 680, 740
    cropped = fit_cover_image(cover, target_w, target_h, focal_x=0.5, focal_y=0.35)

    cx = (W - target_w) // 2
    cy = 340

    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        [cx - 12, cy + 16, cx + target_w + 12, cy + target_h + 24], radius=22, fill=(0, 0, 0, 185)
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(24))
    canvas = Image.alpha_composite(canvas, shadow)
    draw = ImageDraw.Draw(canvas)

    glow_color = (0, 200, 230, 85) if media_label == "DONGHUA" else (230, 30, 65, 85)
    draw.rounded_rectangle([cx - 8, cy - 8, cx + target_w + 8, cy + target_h + 8], radius=20, fill=glow_color)
    draw.rounded_rectangle([cx - 4, cy - 4, cx + target_w + 4, cy + target_h + 4], radius=18, fill=(255, 255, 255, 65))
    canvas.paste(cropped, (cx, cy))

    canvas.convert("RGB").save(out_path, "JPEG", quality=90)

def synthesize_micro_sfx_wav(out_wav, total_dur, cut_times=None, chime_times=None):
    """Synthesize subtle micro-SFX purely via ffmpeg (0.18s hook sub-bass/whoosh, cut whooshes, turn/cta chimes)."""
    try:
        inputs = ["-f", "lavfi", "-t", f"{total_dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        fc_parts = []
        mix_labels = ["[0:a]"]
        idx = 1

        # 0.18s soft sub-bass + whoosh at t=0.0s hook entry
        inputs.extend(["-f", "lavfi", "-t", "0.18", "-i", "sine=f=68:r=48000"])
        inputs.extend(["-f", "lavfi", "-t", "0.18", "-i", "anoisesrc=c=pink:r=48000:a=0.35"])
        fc_parts.append(
            f"[{idx}:a]aformat=channel_layouts=stereo,afade=t=in:d=0.02,afade=t=out:st=0.05:d=0.13,volume=0.45[sub0];"
            f"[{idx + 1}:a]aformat=channel_layouts=stereo,lowpass=f=900,afade=t=in:d=0.02,afade=t=out:st=0.04:d=0.14,volume=0.28[wh0]"
        )
        mix_labels.extend(["[sub0]", "[wh0]"])
        idx += 2

        for c_idx, ct in enumerate((cut_times or [])[:10]):
            if 0.2 < ct < total_dur - 0.25:
                ms = int(round(ct * 1000))
                inputs.extend(["-f", "lavfi", "-t", "0.16", "-i", "anoisesrc=c=pink:r=48000:a=0.25"])
                fc_parts.append(
                    f"[{idx}:a]aformat=channel_layouts=stereo,bandpass=f=1100:w=800,"
                    f"afade=t=in:d=0.03,afade=t=out:st=0.05:d=0.11,volume=0.22,adelay={ms}|{ms}[cwh{c_idx}]"
                )
                mix_labels.append(f"[cwh{c_idx}]")
                idx += 1

        for m_idx, mt in enumerate((chime_times or [])[:4]):
            if 0.2 < mt < total_dur - 0.2:
                ms = int(round(max(0.0, mt - 0.08) * 1000))
                inputs.extend(["-f", "lavfi", "-t", "0.18", "-i", "sine=f=880:r=48000"])
                fc_parts.append(
                    f"[{idx}:a]aformat=channel_layouts=stereo,afade=t=in:d=0.01,afade=t=out:st=0.03:d=0.15,"
                    f"volume=0.16,adelay={ms}|{ms}[chm{m_idx}]"
                )
                mix_labels.append(f"[chm{m_idx}]")
                idx += 1

        fc_parts.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:normalize=0,volume=0.25[sfx]"
        )
        res = subprocess.run(
            [
                "ffmpeg", "-y", *inputs,
                "-filter_complex", ";".join(fc_parts),
                "-map", "[sfx]", "-t", f"{total_dur:.3f}",
                "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", out_wav,
            ],
            capture_output=True, text=True,
        )
        if res.returncode == 0 and os.path.exists(out_wav):
            return out_wav
    except Exception as err:
        print(f"[MicroSFX] Skipped (fail-open): {err}")
    return None


def _shift_ass_timestamps(ass_path, offset_sec):
    """Shift all ASS Dialogue Start/End timestamps forward by offset_sec."""
    if not offset_sec or float(offset_sec) == 0.0 or not os.path.exists(ass_path):
        return
    offset = float(offset_sec)

    def _parse_ts(ts):
        h, m, s = ts.strip().split(":")
        return int(h) * 3600.0 + int(m) * 60.0 + float(s)

    def _fmt_ts(sec):
        sec = max(0.0, float(sec))
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = sec - h * 3600 - m * 60
        return f"{h}:{m:02d}:{s:05.2f}"

    with open(ass_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    out_lines = []
    for line in lines:
        if line.startswith("Dialogue:"):
            parts = line.split(",", 9)
            if len(parts) >= 10:
                try:
                    parts[1] = _fmt_ts(_parse_ts(parts[1]) + offset)
                    parts[2] = _fmt_ts(_parse_ts(parts[2]) + offset)
                    line = ",".join(parts)
                except ValueError:
                    pass
        out_lines.append(line)
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out_lines) + "\n")


def create_reel_video(
    slide1_path,
    slide2_path,
    mp4_path,
    title="",
    genres="",
    score=None,
    synopsis="",
    media_label="MANGA",
    history=None,
    is_movie=False,
    release_date="",
    is_upcoming=False,
    days_since_release=None,
    extra_slides=None,
    cover_frame_path=None,
    item_id=None,
    source_meta=None,
    require_verified=True,
):
    """Render a 1080x1920 30fps reel with balanced 2.4-3.6s card swaps, KomaVelt branding, Gemini 3.8 voiceover,
    one-word SKILL.md captions, mood-matched Music/, ffmpeg micro-SFX, and -14 LUFS mastering.
    """
    from short_voice_engine import load_user_take, synthesize_short_voiceover

    fps = 30
    fade_dur = 0.25
    has_cover_hold = False
    cover_hold = 0.0
    base_dir = os.path.dirname(os.path.abspath(mp4_path)) or "."
    stem = os.path.splitext(os.path.basename(mp4_path))[0]
    voice_wav = os.path.join(base_dir, f"tmp_{stem}_voice.wav")
    ass_path = os.path.join(base_dir, f"tmp_{stem}_caps.ass")
    sfx_wav = os.path.join(base_dir, f"tmp_{stem}_sfx.wav")
    sb_txt = os.path.join(base_dir, f"tmp_{stem}_sb.txt")
    sh_txt = os.path.join(base_dir, f"tmp_{stem}_sh.txt")
    hb_txt = os.path.join(base_dir, f"tmp_{stem}_hb.txt")
    wm_txt = os.path.join(base_dir, f"tmp_{stem}_wm.txt")

    try:
        user_take = load_user_take(title=title, item_id=item_id)
        recent_scripts = list((history or {}).get("_recent_scripts") or [])
        voice_info = synthesize_short_voiceover(
            title=format_display_title(title or "Top Pick"),
            genres=genres or "",
            score=score,
            synopsis=synopsis or "",
            media_label=media_label,
            out_voice_wav=voice_wav,
            out_ass_path=ass_path,
            is_movie=is_movie,
            release_date=release_date,
            is_upcoming=is_upcoming,
            days_since_release=days_since_release,
            source_meta=source_meta,
            recent_scripts=recent_scripts,
            user_take=user_take,
            require_fact_check=require_verified,
            max_duration_sec=max(18.0, 22.0 - cover_hold),
        )
        if require_verified and not voice_info:
            print(f"[Reel] Skipping '{title}': script/fact-check/voiceover failed or Gemini quota exhausted.")
            return None

        # Keep safe 0.35s trailing pad after last spoken word so final words/captions never clip
        if voice_info and os.path.exists(voice_wav):
            raw_last_word_end = float(voice_info.get("last_word_end") or voice_info["duration_sec"])
            last_word_end = raw_last_word_end + cover_hold
            total_dur = max(12.0, float(voice_info["duration_sec"]) + cover_hold, last_word_end + 0.35)
            if total_dur > 22.0:
                print(f"[Reel] Rejected '{title}': duration {total_dur:.2f}s exceeds 22.0s limit.")
                return None
            if cover_hold > 0 and os.path.exists(ass_path):
                _shift_ass_timestamps(ass_path, cover_hold)
        else:
            last_word_end = None
            total_dur = 12.0

        # Decouple visual card pacing: evenly distribute (total_dur - cover_hold) across <=3.0s cards without back-to-back repeats
        raw_schedule = compute_balanced_card_schedule(max(2.4, total_dur - cover_hold), target_card_sec=2.5, min_cards=5)
        card_schedule = [(round(t0 + cover_hold, 3), d) for t0, d in raw_schedule]
        cut_times = [round(t0, 3) for t0, _ in card_schedule[1:]]

        turn_t = round(cover_hold + (total_dur - cover_hold) * 0.50, 2)
        cta_t = round(max(turn_t + 2.0, cover_hold + (total_dur - cover_hold) * 0.80), 2)
        chime_times = [turn_t, cta_t]
        has_sfx = synthesize_micro_sfx_wav(sfx_wav, total_dur, cut_times=cut_times, chime_times=chime_times) is not None

        slide_dur = round(total_dur + fade_dur, 2)
        slide_frames = max(60, int(round(slide_dur * fps)))

        all_slides = [slide1_path, slide2_path]
        if extra_slides:
            for sp in extra_slides:
                if sp and os.path.exists(sp) and sp not in all_slides:
                    all_slides.append(sp)

        bgm = pick_bgm(genres=genres, history=history)
        logo_path = _resolve_brand_asset("logo_mark.png") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "logo_mark.png")
        has_logo = bool(logo_path and os.path.exists(logo_path))

        inputs = []
        for sp in all_slides:
            inputs.extend(["-loop", "1", "-t", f"{slide_dur}", "-i", sp])
        next_in = len(all_slides)
        cover_in = None
        if has_cover_hold:
            inputs.extend(["-loop", "1", "-t", f"{cover_hold + 0.10:.2f}", "-i", cover_frame_path])
            cover_in = next_in
            next_in += 1
        logo_in = None
        if has_logo:
            inputs.extend(["-loop", "1", "-t", f"{total_dur}", "-i", logo_path])
            logo_in = next_in
            next_in += 1

        # Continuous 30fps Ken Burns on all slides (aspect-safe cover-crop) + balanced card swaps + brightness punch
        v_parts = []
        for s_idx in range(len(all_slides)):
            if s_idx == 0:
                zp = (
                    f"zoompan=z='max(1.04,1.18-0.14*on/{slide_frames})':d={slide_frames}:"
                    f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps={fps}"
                )
            elif s_idx % 2 == 0:
                zp = (
                    f"zoompan=z='min(zoom+0.0008,1.12)':d={slide_frames}:"
                    f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps={fps}"
                )
            else:
                zp = (
                    f"zoompan=z='if(lte(zoom,1.0),1.10,max(1.0,zoom-0.0007))':d={slide_frames}:"
                    f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps={fps}"
                )
            v_parts.append(
                f"[{s_idx}:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,{zp},setsar=1[v{s_idx}]"
            )

        cur_stream = "[v0]"
        if len(all_slides) > 1:
            slide_windows = {}
            for slot_idx, (slot_t0, slot_dur) in enumerate(card_schedule[1:], start=1):
                s_idx = slot_idx % len(all_slides)
                if s_idx == 0:
                    continue
                slot_t1 = round(min(total_dur, slot_t0 + slot_dur), 3)
                slide_windows.setdefault(s_idx, []).append(f"between(t,{slot_t0:.3f},{slot_t1:.3f})")
            for s_idx, exprs in slide_windows.items():
                out_lbl = f"[vm{s_idx}]"
                enable_expr = "+".join(exprs)
                v_parts.append(
                    f"{cur_stream}[v{s_idx}]overlay=0:0:enable='{enable_expr}'{out_lbl}"
                )
                cur_stream = out_lbl

        v_parts.append(
            f"{cur_stream}eq=brightness=0.08:contrast=1.06:enable='between(t,{cover_hold:.2f},{cover_hold + 0.16:.2f})+between(t,{turn_t:.2f},{turn_t + 0.16:.2f})'[vbase]"
        )
        v_chain = ";".join(v_parts)

        if logo_in is not None:
            logo_enable = f":enable='gte(t,{cover_hold:.2f})'" if cover_hold > 0 else ""
            v_chain += (
                f";[{logo_in}:v]scale=80:-1,format=rgba,colorchannelmixer=aa=0.75[klogo];"
                f"[vbase][klogo]overlay=W-w-44:56{logo_enable}:shortest=1[vbrand]"
            )
            cur_v = "[vbrand]"
        else:
            cur_v = "[vbase]"

        # Render 0-2.8s hook_banner at y=150 (below top-right K logo), then switch cleanly to series_header + series_badge pill
        script_meta = (voice_info or {}).get("script") or {}
        series_badge = str(script_meta.get("series_badge") or "").strip()
        series_header = format_display_title(str(script_meta.get("series_header") or title or "").strip())
        hook_banner = str(script_meta.get("hook_banner") or "").strip()
        bold_font = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        reg_font = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        font_opt = f"fontfile='{bold_font}':" if os.path.exists(bold_font) else ""
        reg_font_opt = f"fontfile='{reg_font}':" if os.path.exists(reg_font) else font_opt

        v_filters = []
        if hook_banner:
            hb_lines = textwrap.wrap(hook_banner.replace("\n", " ").replace("\r", " ").strip(), width=24)[:2]
            hb_font_size = 38 if sum(len(x) for x in hb_lines) <= 30 else 32
            for li, hb_ln in enumerate(hb_lines):
                hb_ln_path = os.path.join(base_dir, f"tmp_{stem}_hb_{li}.txt")
                with open(hb_ln_path, "w", encoding="utf-8") as f:
                    f.write(hb_ln.strip())
                esc_hb = hb_ln_path.replace("\\", "/").replace(":", "\\:")
                v_filters.append(
                    f"drawtext={font_opt}textfile='{esc_hb}':expansion=none:"
                    f"fontsize={hb_font_size}:fontcolor=0xFFD54F:borderw=6:bordercolor=0x000000:"
                    "box=1:boxcolor=0x000000@0.62:boxborderw=10:"
                    f"x=(w-text_w)/2:y={150 + li * (hb_font_size + 14)}:enable='between(t,{cover_hold:.2f},{cover_hold + 2.8:.2f})'"
                )
        if series_badge:
            with open(sb_txt, "w", encoding="utf-8") as f:
                f.write(series_badge.replace("\n", " ").replace("\r", " ").strip())
            esc_sb = sb_txt.replace("\\", "/").replace(":", "\\:")
            v_filters.append(
                f"drawtext={font_opt}textfile='{esc_sb}':expansion=none:"
                "fontsize=24:fontcolor=0xFFFFFF:borderw=3:bordercolor=0x000000:"
                "box=1:boxcolor=0x00E5FF@0.30:boxborderw=10:"
                f"x=(w-text_w)/2:y=145:enable='gte(t,{cover_hold + 2.8:.2f})'"
            )
        if series_header:
            sh_clean = series_header.replace("\n", " ").replace("\r", " ").strip()
            sh_lines = textwrap.wrap(sh_clean, width=32)[:2] if len(sh_clean) > 32 else [sh_clean]
            max_sh_len = max((len(x) for x in sh_lines), default=0)
            sh_font_size = 32 if max_sh_len <= 28 else (26 if max_sh_len <= 38 else 22)
            sh_enable = f"gte(t,{cover_hold + 2.8:.2f})" if hook_banner else f"gte(t,{cover_hold:.2f})"
            for li, sh_ln in enumerate(sh_lines):
                sh_ln_path = sh_txt if li == 0 else os.path.join(base_dir, f"tmp_{stem}_sh_{li}.txt")
                with open(sh_ln_path, "w", encoding="utf-8") as f:
                    f.write(sh_ln.strip())
                esc_sh = sh_ln_path.replace("\\", "/").replace(":", "\\:")
                v_filters.append(
                    f"drawtext={font_opt}textfile='{esc_sh}':expansion=none:"
                    f"fontsize={sh_font_size}:fontcolor=0xFFFFFF:borderw=5:bordercolor=0x000000:"
                    f"x=(w-text_w)/2:y={200 + li * (sh_font_size + 8)}:enable='{sh_enable}'"
                )
        end_screen_cta = str(script_meta.get("end_screen_cta") or "").replace("\n", " ").replace("\r", " ").strip()
        if end_screen_cta and total_dur > 2.2:
            es_lines = textwrap.wrap(end_screen_cta[:52], width=24)[:2]
            t_cta0 = max(0.0, float(total_dur) - 2.0)
            es_y0 = 1525 if len(es_lines) > 1 else 1545
            for li, es_ln in enumerate(es_lines):
                es_txt = os.path.join(base_dir, f"tmp_{stem}_endcta_{li}.txt")
                with open(es_txt, "w", encoding="utf-8") as f:
                    f.write(es_ln.strip())
                esc_es = es_txt.replace("\\", "/").replace(":", "\\:")
                v_filters.append(
                    f"drawtext={font_opt}textfile='{esc_es}':expansion=none:"
                    "fontsize=44:fontcolor=0xFFFFFF:borderw=5:bordercolor=0x000000:"
                    "box=1:boxcolor=0x10131F@0.88:boxborderw=14:"
                    f"x=(w-text_w)/2:y={es_y0 + li * 62}:enable='gte(t,{t_cta0:.2f})'"
                )
        if total_dur > 0.5:
            v_filters.append("drawbox=x=0:y=h-12:w=iw:h=5:color=0xFFFFFF@0.16:t=fill")
            v_filters.append(
                f"drawbox=x=0:y=h-12:w='iw*min(1,t/{total_dur:.3f})':h=5:color=0x00E5FF@0.75:t=fill"
            )

        # Music-only fallback card: crisp high-contrast #F8FAFC text on dark #10131F card below y=1360 (never over header)
        if not voice_info and synopsis:
            fb_lines = textwrap.wrap(_fit_complete_sentences(synopsis, max_chars=125), width=36)[:4]
            fb_enable = f":enable='gte(t,{cover_hold:.2f})'" if cover_hold > 0 else ""
            v_filters.append(
                f"drawbox=x=90:y=1400:w=900:h=240:color=0x10131F@0.92:t=fill{fb_enable}"
            )
            v_filters.append(
                f"drawbox=x=90:y=1400:w=900:h=240:color=0x00C8E6@0.65:t=3{fb_enable}"
            )
            for li, fb_ln in enumerate(fb_lines):
                fb_card_txt = os.path.join(base_dir, f"tmp_{stem}_fbcard_{li}.txt")
                with open(fb_card_txt, "w", encoding="utf-8") as f:
                    f.write(fb_ln.strip())
                esc_fb = fb_card_txt.replace("\\", "/").replace(":", "\\:")
                v_filters.append(
                    f"drawtext={reg_font_opt}textfile='{esc_fb}':expansion=none:"
                    "fontsize=30:fontcolor=0xF8FAFC:"
                    f"x=(w-text_w)/2:y={1435 + li * 42}{fb_enable}"
                )

        # Smooth drifting @KomaVeltMangaHub plain text watermark (alpha=0.23, x 16%-66%, y 27%-48%)
        with open(wm_txt, "w", encoding="utf-8") as f:
            f.write("@KomaVeltMangaHub")
        esc_wm = wm_txt.replace("\\", "/").replace(":", "\\:")
        wm_enable = f":enable='gte(t,{cover_hold:.2f})'" if cover_hold > 0 else ""
        v_filters.append(
            f"drawtext={font_opt}textfile='{esc_wm}':expansion=none:"
            "fontsize=26:fontcolor=0xFFFFFF@0.23:borderw=1:bordercolor=0x000000@0.28:"
            "x='0.16*w+0.50*(w-text_w)*(0.5+0.5*sin(t*0.47))':"
            f"y='0.27*h+0.21*h*(0.5+0.5*cos(t*0.37))'{wm_enable}"
        )

        if v_filters:
            v_chain += f";{cur_v}{','.join(v_filters)}"
        else:
            v_chain += f";{cur_v}null"

        if voice_info and os.path.exists(ass_path):
            esc_ass = ass_path.replace("\\", "/").replace(":", "\\:")
            v_chain += f",ass='{esc_ass}'"
        if cover_in is not None:
            v_chain += (
                f"[vmain];[{cover_in}:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                f"crop=1080:1920,setsar=1[cov0];"
                f"[vmain][cov0]overlay=0:0:enable='lt(t,{cover_hold:.2f})':eof_action=pass,format=yuv420p[v]"
            )
        else:
            v_chain += ",format=yuv420p[v]"

        delay_ms = int(round(cover_hold * 1000))
        v_delay_filter = f"adelay={delay_ms}|{delay_ms}," if delay_ms > 0 else ""
        fade_out_st = max(0.5, round(total_dur - 0.8, 2))
        dip_expr = (
            f",volume=enable='between(t,{max(0.0, turn_t - 0.15):.2f},{min(total_dur, turn_t + 1.5):.2f})':volume=0.63"
            f",volume=enable='between(t,{max(0.0, cta_t - 0.15):.2f},{total_dur:.2f})':volume=0.63"
        )
        if voice_info and os.path.exists(voice_wav) and bgm:
            start_sec = random.randint(5, 18)
            v_in = next_in
            b_in = next_in + 1
            inputs.extend(["-i", voice_wav, "-stream_loop", "-1", "-i", bgm])
            next_in += 2
            if has_sfx:
                s_in = next_in
                inputs.extend(["-i", sfx_wav])
                a_chain = (
                    f"[{v_in}:a]{v_delay_filter}loudnorm=I=-14:TP=-1.5:LRA=3,apad=pad_dur=0.35,atrim=duration={total_dur},aformat=channel_layouts=stereo[vnorm];"
                    f"[{b_in}:a]atrim=start={start_sec}:duration={total_dur},asetpts=PTS-STARTPTS,"
                    f"afade=t=in:st=0:d=0.3,afade=t=out:st={fade_out_st}:d=0.8{dip_expr},"
                    f"loudnorm=I=-30:TP=-3:LRA=5,aformat=channel_layouts=stereo[bgmnorm];"
                    f"[{s_in}:a]aformat=channel_layouts=stereo,volume=0.13[sfxnorm];"
                    f"[vnorm][bgmnorm][sfxnorm]amix=inputs=3:duration=first:normalize=0,"
                    f"loudnorm=I=-14:TP=-1.0:LRA=3[a]"
                )
            else:
                a_chain = (
                    f"[{v_in}:a]{v_delay_filter}loudnorm=I=-14:TP=-1.5:LRA=3,apad=pad_dur=0.35,atrim=duration={total_dur},aformat=channel_layouts=stereo[vnorm];"
                    f"[{b_in}:a]atrim=start={start_sec}:duration={total_dur},asetpts=PTS-STARTPTS,"
                    f"afade=t=in:st=0:d=0.3,afade=t=out:st={fade_out_st}:d=0.8{dip_expr},"
                    f"loudnorm=I=-30:TP=-3:LRA=5,aformat=channel_layouts=stereo[bgmnorm];"
                    f"[vnorm][bgmnorm]amix=inputs=2:duration=first:normalize=0,"
                    f"loudnorm=I=-14:TP=-1.0:LRA=3[a]"
                )
        elif voice_info and os.path.exists(voice_wav):
            v_in = next_in
            inputs.extend(["-i", voice_wav])
            next_in += 1
            if has_sfx:
                s_in = next_in
                inputs.extend(["-i", sfx_wav])
                a_chain = (
                    f"[{v_in}:a]{v_delay_filter}loudnorm=I=-14:TP=-1.0:LRA=3,apad=pad_dur=0.35,atrim=duration={total_dur},aformat=channel_layouts=stereo[vnorm];"
                    f"[{s_in}:a]aformat=channel_layouts=stereo,volume=0.13[sfxnorm];"
                    f"[vnorm][sfxnorm]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.0:LRA=3[a]"
                )
            else:
                a_chain = (
                    f"[{v_in}:a]{v_delay_filter}loudnorm=I=-14:TP=-1.0:LRA=3,apad=pad_dur=0.35,atrim=duration={total_dur},"
                    f"aformat=channel_layouts=stereo[a]"
                )
        elif bgm:
            start_sec = random.randint(5, 18)
            b_in = next_in
            inputs.extend(["-stream_loop", "-1", "-i", bgm])
            a_chain = (
                f"[{b_in}:a]atrim=start={start_sec}:duration={total_dur},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.4,afade=t=out:st={fade_out_st}:d=0.8,"
                f"loudnorm=I=-14:TP=-1.0:LRA=3,aformat=channel_layouts=stereo[a]"
            )
        else:
            n_in = next_in
            inputs.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
            a_chain = f"[{n_in}:a]atrim=duration={total_dur},asetpts=PTS-STARTPTS[a]"

        cmd = [
            "ffmpeg", "-y",
            *inputs,
            "-filter_complex", f"{v_chain};{a_chain}",
            "-map", "[v]", "-map", "[a]",
            "-t", f"{total_dur}",
            "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p", "-r", str(fps),
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            mp4_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(res.stderr[-500:])

        from quality_gate import QualityGateError, run_quality_gate

        clean_script_text = " ".join(
            str(b.get("display_text") or "").strip()
            for b in ((voice_info or {}).get("script") or {}).get("beats", [])
            if b.get("display_text")
        ).strip()
        qg_cards = [*all_slides, cover_frame_path] if has_cover_hold else all_slides
        qg_ok, qg_violations = run_quality_gate(
            mp4_path,
            ass_path=ass_path if (voice_info and os.path.exists(ass_path)) else None,
            card_paths=qg_cards,
            clean_script_text=clean_script_text or None,
            last_word_end=last_word_end,
            final_duration=total_dur,
            expected_card_ratio=9.0 / 16.0,
        )
        if not qg_ok:
            if os.path.exists(mp4_path):
                os.remove(mp4_path)
            raise QualityGateError("; ".join(qg_violations))
        return {
            "mp4_path": mp4_path,
            "duration_sec": total_dur,
            "script": (voice_info or {}).get("script") or {},
            "fact_check": (voice_info or {}).get("fact_check") or {},
        }
    finally:
        fb_card_txt = os.path.join(base_dir, f"tmp_{stem}_fbcard.txt")
        for tmp_p in (voice_wav, ass_path, sfx_wav, sb_txt, sh_txt, hb_txt, wm_txt, fb_card_txt):
            if os.path.exists(tmp_p):
                os.remove(tmp_p)

def _infer_telegram_category(title="", link="", category=None):
    if category in ("jp_anime", "cn_donghua"):
        return category
    if category == "donghua" or "(donghua)" in (title or "").lower() or "donghua-manhua" in (link or "").lower():
        return "cn_donghua"
    return "jp_anime"


def _get_telegram_day_records(history, date_ist):
    hist = history if isinstance(history, dict) else {}
    raw_tp = hist.get(TELEGRAM_HISTORY_KEY)
    if isinstance(raw_tp, dict):
        raw_list = raw_tp.get(date_ist) or []
    elif isinstance(raw_tp, list):
        raw_list = [r for r in raw_tp if isinstance(r, dict) and r.get("date_ist") == date_ist]
    else:
        raw_list = []
    records = [r for r in raw_list if isinstance(r, dict)]
    seen_donghua_ids = {
        r.get("anilist_id") or r.get("id")
        for r in records
        if r.get("category") == "cn_donghua" and (r.get("anilist_id") or r.get("id")) is not None
    }

    # Backward-compat: count any donghua already marked telegram=True on date_ist before telegram_posts existed.
    for map_key in ("_donghua_posts", SHORTS_HISTORY_KEY):
        raw_day = (hist.get(map_key) or {}).get(date_ist)
        entries = [raw_day] if isinstance(raw_day, dict) else (raw_day if isinstance(raw_day, list) else [])
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("telegram"):
                continue
            if map_key == SHORTS_HISTORY_KEY and entry.get("category") != "cn_donghua":
                continue
            eid = entry.get("anilist_id") or entry.get("id")
            if eid is not None and eid in seen_donghua_ids:
                continue
            if eid is not None:
                seen_donghua_ids.add(eid)
            records.append({
                "date_ist": date_ist,
                "anilist_id": eid,
                "id": eid,
                "category": "cn_donghua",
                "title": entry.get("title") or "",
                "message_id": entry.get("telegram_message_id"),
            })
    return records


def can_post_to_telegram(history, category="jp_anime", date_ist=None, item_id=None, title=None):
    """Strict IST daily cap check so manual reruns never spam @KomaVeltDeals."""
    date_ist = date_ist or get_ist_now().strftime("%Y-%m-%d")
    cat = _infer_telegram_category(title=title, category=category)
    records = _get_telegram_day_records(history, date_ist)

    if len(records) >= TELEGRAM_TOTAL_DAILY_CAP:
        return False

    if item_id is not None and any(
        (r.get("anilist_id") == item_id or r.get("id") == item_id) and r.get("category") == cat
        for r in records
    ):
        return False

    if title:
        norm_title = sanitize_text(title).lower()
        if any(sanitize_text(r.get("title") or "").lower() == norm_title and r.get("category") == cat for r in records):
            return False

    return True


def record_telegram_post(history, category="jp_anime", date_ist=None, item_id=None, title="", message_id=None):
    """Record a successful Telegram broadcast in posted_history.json under telegram_posts[date_ist]."""
    if not isinstance(history, dict):
        return
    date_ist = date_ist or get_ist_now().strftime("%Y-%m-%d")
    cat = _infer_telegram_category(title=title, category=category)
    tg_map = history.setdefault(TELEGRAM_HISTORY_KEY, {})
    if isinstance(tg_map, list):
        migrated: dict[str, list] = {}
        for r in tg_map:
            if isinstance(r, dict) and r.get("date_ist"):
                migrated.setdefault(str(r["date_ist"]), []).append(r)
        tg_map = migrated
        history[TELEGRAM_HISTORY_KEY] = tg_map
    elif not isinstance(tg_map, dict):
        tg_map = {}
        history[TELEGRAM_HISTORY_KEY] = tg_map
    day_list = tg_map.setdefault(date_ist, [])
    if not isinstance(day_list, list):
        day_list = []
        tg_map[date_ist] = day_list

    clean_title = sanitize_text(title)
    if item_id is not None and any(
        isinstance(r, dict) and (r.get("anilist_id") == item_id or r.get("id") == item_id) and r.get("category") == cat
        for r in day_list
    ):
        return
    if clean_title and any(
        isinstance(r, dict) and sanitize_text(r.get("title") or "").lower() == clean_title.lower() and r.get("category") == cat
        for r in day_list
    ):
        return

    day_list.append({
        "date_ist": date_ist,
        "anilist_id": item_id,
        "category": cat,
        "message_id": message_id,
        "title": clean_title,
        "sent_at_ist": get_ist_now().isoformat(),
    })
    save_history(history)


def _extract_telegram_message_id(stdout_text):
    try:
        body = (stdout_text or "").rsplit("\nHTTP:", 1)[0].strip()
        data = json.loads(body)
        if isinstance(data, dict) and isinstance(data.get("result"), dict):
            return data["result"].get("message_id")
    except Exception:
        pass
    return None


def post_to_telegram(photo_path, title, genres, short_desc, link, category=None, history=None, item_id=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not os.path.exists(photo_path):
        print(f"[Telegram] Skipped ({title}): missing TELEGRAM_BOT_TOKEN or photo.")
        return False

    hist = load_history() if history is None else history
    today_ist = get_ist_now().strftime("%Y-%m-%d")
    cat = _infer_telegram_category(title=title, link=link, category=category)
    if not can_post_to_telegram(hist, category=cat, date_ist=today_ist, item_id=item_id, title=title):
        records = _get_telegram_day_records(hist, today_ist)
        cat_count = sum(1 for r in records if r.get("category") == cat)
        print(
            f"[Telegram] IST daily cap reached ({cat} {cat_count}/{TELEGRAM_DAILY_CAP.get(cat, 1)}, "
            f"total {len(records)}/{TELEGRAM_TOTAL_DAILY_CAP} on {today_ist}) — skipping '{title}'."
        )
        return False

    caption = (
        f"🔥 Looking for your next manga obsession? Start with {title}!\n"
        f"🎭 {genres}\n\n"
        f"{sanitize_text(short_desc)}\n\n"
        f"🛒 Original Manga Deals (Amazon India) & Exact Watch Order:\n"
        f"👇🔗 {link}\n\n"
        f"🐉 5,000+ Donghua & Manhua Hub:\n"
        f"👇🔗 {SITE_URL}donghua-manhua.html?utm_source=telegram&utm_medium=channel\n\n"
        f"📸 Instagram ({INSTAGRAM_HANDLE}): {INSTAGRAM_URL}\n"
        f"💬 Have you read {title} yet? Drop your rating below & join {TELEGRAM_CHAT_ID}!"
    )
    try:
        res = subprocess.run(
            [
                "curl", "-sS", "-w", "\nHTTP:%{http_code}", "-X", "POST",
                f"https://api.telegram.org/bot{token}/sendPhoto",
                "--form-string", f"chat_id={TELEGRAM_CHAT_ID}",
                "-F", f"photo=@{photo_path}",
                "--form-string", f"caption={caption[:1020]}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        print(f"[Telegram] Post ({title}) [code={res.returncode}]: {res.stdout.strip()} {res.stderr.strip()}")
        ok = res.returncode == 0 and "HTTP:200" in res.stdout
        if ok:
            msg_id = _extract_telegram_message_id(res.stdout)
            record_telegram_post(
                hist,
                category=cat,
                date_ist=today_ist,
                item_id=item_id,
                title=title,
                message_id=msg_id,
            )
        return ok
    except Exception as err:
        print(f"[Telegram] Post failed ({title}): {err}")
        return False

def fetch_page(page, per_page, sort_by):
    payload = json.dumps({
        "query": QUERY,
        "variables": {"page": page, "perPage": per_page, "sort": [sort_by]},
    }).encode("utf-8")
    req = urllib.request.Request(
        ANILIST_API,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "KomaVelt-RSS-Bot/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["data"]["Page"]["media"]

def fetch_manga(history, lock=None):
    """Fetch 3 manga never posted before, searching further AniList pages and falling back to oldest-posted."""
    if lock is None and history:
        lock = build_blocked_lock(history)
    day_of_year = datetime.now(timezone.utc).timetuple().tm_yday
    seen = set()
    combined = []
    fallback_seen = set()
    fallback_posted = []

    sources = [
        ("POPULARITY_DESC", (day_of_year % 40) + 1),
        ("TRENDING_DESC", (day_of_year % 20) + 1),
        ("SCORE_DESC", (day_of_year % 30) + 1),
    ]

    for sort_by, start_page in sources:
        pages_to_scan = list(range(start_page, start_page + 15)) + list(range(1, start_page))
        for page_num in pages_to_scan:
            if len(combined) >= 3:
                break
            try:
                items = fetch_page(page_num, 20, sort_by)
            except Exception as e:
                print(f"AniList fetch warning ({sort_by} p{page_num}): {e}")
                continue
            if not items:
                if page_num >= start_page:
                    break
                continue
            random.shuffle(items)
            for item in items:
                mid = item["id"]
                allowed, block_reason = check_media_allowed(item)
                if not allowed:
                    print(f"[RSS] Skipping '{(item.get('title') or {}).get('english') or (item.get('title') or {}).get('romaji')}' (id={mid}): {block_reason}")
                    continue
                if mid not in seen and not is_recently_posted(mid, history, media=item, lock=lock):
                    seen.add(mid)
                    combined.append(item)
                    if len(combined) >= 3:
                        break
                elif mid not in seen and mid not in fallback_seen:
                    fallback_seen.add(mid)
                    fallback_posted.append(item)

    if len(combined) < 3 and fallback_posted:
        fallback_posted.sort(
            key=lambda it: get_last_posted_date(it.get("id"), history, media=it, lock=lock) or "0000-00-00"
        )
        for item in fallback_posted:
            if len(combined) >= 3:
                break
            if item["id"] not in seen:
                seen.add(item["id"])
                combined.append(item)
    return combined

def build_rss(items, history):
    os.makedirs(PINS_DIR, exist_ok=True)
    os.makedirs(REELS_DIR, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_ist = get_ist_now().strftime("%Y-%m-%d")
    lock = build_blocked_lock(history)
    xml_items = []

    for idx, m in enumerate(items, start=1):
        title = sanitize_text(pick_english_friendly_title(m, fallback="Top Manga"))
        raw_img = m["coverImage"].get("extraLarge") or m["coverImage"].get("large") or ""
        genres = sanitize_text(", ".join((m.get("genres") or [])[:3]))
        score = m.get("averageScore")

        short_desc = clean_hook_sentence(m.get("description") or "", max_chars=155)

        pin_filename = f"pin_{idx}.jpg"
        pin_path = os.path.join(PINS_DIR, pin_filename)

        img_url = raw_img
        video_url = ""
        try:
            req = urllib.request.Request(raw_img, headers={"User-Agent": "KomaVelt-RSS-Bot/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                cover = Image.open(io.BytesIO(resp.read())).convert("RGB")
            build_graphic(cover, title, genres, score, 1000, 1250, pin_path)
            img_url = f"{RAW_BASE}{PINS_DIR}/{pin_filename}?v={date_tag}"
        except Exception as e:
            print(f"Media generation fallback for {title}: {e}")

        pin_title = f"{title} Original Manga & Watch Guide | KomaVelt India"
        pin_title = pin_title.replace("<", "").replace(">", "")
        if len(pin_title) > 100:
            pin_title = pin_title[:97].rstrip() + "..."

        header = (
            f"🔥 Don't sleep on {title} ({genres}) — save this for your next read!\n\n"
            f"💬 Comment MANGA or LINK and I'll DM you the full watch order & Amazon India box set deals 👇\n"
            f"(On YouTube/Pinterest? Check the Link in Bio!)\n\n"
            f"📸 IG: {INSTAGRAM_HANDLE} | 📢 Telegram: {TELEGRAM_CHAT_ID}\n"
            f"📚 KomaVelt Hub: {SITE_URL}\n"
        )
        footer = "\n\n#MangaIndia #OriginalManga #MangaDeals #AnimeWatchOrder #KomaVelt #Shorts"
        explore_prefix = f"Why read {title}: "

        max_len = 780
        remaining = max_len - len(header) - len(explore_prefix) - len(footer)
        if remaining > 10:
            trimmed_desc = (short_desc[: remaining - 3].rstrip() + "...") if len(short_desc) > remaining else short_desc
            middle = explore_prefix + trimmed_desc
        else:
            middle = f"Explore {title} ({genres})"

        pin_desc = (header + middle + footer).replace("<", "").replace(">", "")
        if len(pin_desc) > max_len:
            pin_desc = pin_desc[: max_len - 3].rstrip() + "..."

        link = f"{SITE_URL}?manga={m['id']}&utm_source=social&utm_medium=auto"
        tg_link = f"{SITE_URL}?manga={m['id']}&utm_source=telegram&utm_medium=channel"
        guid = f"komavelt-{m['id']}-{date_tag}"

        if is_recently_posted(m["id"], history, media=m, lock=lock):
            print(f"[Telegram] Skipping '{title}' (id={m['id']}): blocked by 30-day lock.")
        elif not can_post_to_telegram(history, category="jp_anime", date_ist=today_ist, item_id=m["id"], title=title):
            print(f"[Telegram] Skipping '{title}' (id={m['id']}): IST daily jp_anime cap reached or already sent today.")
        else:
            try:
                post_to_telegram(
                    pin_path,
                    title,
                    genres,
                    short_desc,
                    tg_link,
                    category="jp_anime",
                    history=history,
                    item_id=m["id"],
                )
            except Exception as err:
                print(f"[Telegram] Manga post error ({title}): {err}")
        history[str(m["id"])] = today_iso

        media_tag = (
            f'<media:content url="{escape(video_url)}" medium="video" type="video/mp4" />'
            if video_url
            else f'<media:content url="{escape(img_url)}" medium="image" />'
        )

        xml_items.append(f"""    <item>
      <title>{escape(pin_title)}</title>
      <link>{escape(link)}</link>
      <guid isPermaLink="false">{escape(guid)}</guid>
      <pubDate>{now}</pubDate>
      <description>{escape(pin_desc)}</description>
      <enclosure url="{escape(img_url)}" type="image/jpeg" />
      {media_tag}
    </item>""")

    rss = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
  <channel>
    <title>KomaVelt — Original Manga Deals &amp; Anime Guides</title>
    <link>{SITE_URL}</link>
    <description>Daily popular &amp; trending Japanese manga, box set deals in India, and anime watch orders from KomaVelt.</description>
    <lastBuildDate>{now}</lastBuildDate>
{chr(10).join(xml_items)}
  </channel>
</rss>
"""
    with open("rss.xml", "w", encoding="utf-8") as f:
        f.write(rss)
    save_history(history)
    print(f"Generated rss.xml, {len(items)} pins, and {len(items)} 2-slide reels.")


def get_file_lastmod(filepath):
    """Return YYYY-MM-DD from file mtime if modified locally, else latest git commit date."""
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain", "--", filepath],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if not st.stdout.strip():
            res = subprocess.run(
                ["git", "log", "-1", "--format=%cs", "--", filepath],
                capture_output=True,
                text=True,
                timeout=5,
            )
            date_str = res.stdout.strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
                return date_str
    except Exception:
        pass
    try:
        ts = os.path.getmtime(filepath)
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def generate_sitemap(output_path="sitemap.xml"):
    """Build sitemap.xml covering home, Donghua hub, all watch-orders/, and public guide pages."""
    base = SITE_URL.rstrip("/")
    urls = []

    if os.path.exists("index.html"):
        urls.append((f"{base}/", get_file_lastmod("index.html"), "daily", "1.0"))
    if os.path.exists("donghua-manhua.html"):
        urls.append((f"{base}/donghua-manhua.html", get_file_lastmod("donghua-manhua.html"), "daily", "0.9"))

    for path in sorted(glob.glob("watch-orders/*.html")):
        rel = path.replace(os.sep, "/")
        urls.append((f"{base}/{rel}", get_file_lastmod(path), "weekly", "0.85"))

    for path in sorted(glob.glob("ads/*.html")):
        if os.path.basename(path) == "index.html":
            continue
        rel = path.replace(os.sep, "/")
        urls.append((f"{base}/{rel}", get_file_lastmod(path), "weekly", "0.75"))

    entries = []
    for loc, lastmod, freq, prio in urls:
        entries.append(
            f"  <url>\n"
            f"    <loc>{escape(loc)}</loc>\n"
            f"    <lastmod>{escape(lastmod)}</lastmod>\n"
            f"    <changefreq>{freq}</changefreq>\n"
            f"    <priority>{prio}</priority>\n"
            f"  </url>"
        )

    xml_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</urlset>\n"
    )
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(xml_doc)
    print(f"Generated {output_path} with {len(urls)} URLs.")


JP_ANIME_QUERY = """
query ($page: Int, $perPage: Int, $sort: [MediaSort]) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { hasNextPage }
    media(type: ANIME, countryOfOrigin: "JP", sort: $sort, isAdult: false) {
      id
      idMal
      isAdult
      format
      status
      episodes
      seasonYear
      startDate { year month day }
      countryOfOrigin
      title { english romaji }
      synonyms
      description(asHtml: false)
      coverImage { extraLarge large }
      bannerImage
      studios(isMain: true) { nodes { name } }
      characters(perPage: 6, sort: ROLE) { nodes { name { full } image { large } } }
      genres
      tags { name isMediaSpoiler }
      averageScore
    }
  }
}
"""

JP_MOVIE_QUERY = """
query ($page: Int, $perPage: Int, $country: CountryCode, $gt: FuzzyDateInt, $lt: FuzzyDateInt) {
  Page(page: $page, perPage: $perPage) {
    media(type: ANIME, format: MOVIE, countryOfOrigin: $country, startDate_greater: $gt, startDate_lesser: $lt, sort: [TRENDING_DESC, POPULARITY_DESC], isAdult: false) {
      id
      idMal
      isAdult
      format
      status
      episodes
      seasonYear
      popularity
      startDate { year month day }
      countryOfOrigin
      title { english romaji }
      synonyms
      description(asHtml: false)
      coverImage { extraLarge large }
      bannerImage
      studios(isMain: true) { nodes { name } }
      characters(perPage: 6, sort: ROLE) { nodes { name { full } image { large } } }
      genres
      tags { name isMediaSpoiler }
      averageScore
    }
  }
}
"""


def _movie_window_bounds(now_ist=None):
    """Return (startDate_greater, startDate_lesser) FuzzyDateInt bounds.

    Weekdays use a tight [today-10d, today+21d] window so 4-month-old films are never
    misclassified as new theatrical releases; Sundays allow [today-14d, today+30d].
    """
    now_dt = now_ist or get_ist_now()
    today = now_dt.date()
    is_sunday = now_dt.weekday() == 6
    back_days = 14 if is_sunday else 10
    ahead_days = 30 if is_sunday else 21
    start_dt = today - timedelta(days=back_days)
    end_dt = today + timedelta(days=ahead_days)
    return (
        start_dt.year * 10000 + start_dt.month * 100 + start_dt.day,
        end_dt.year * 10000 + end_dt.month * 100 + end_dt.day,
    )


def compute_days_since_release(media, now_ist=None):
    """Compute (today_ist - release_date).days for a movie, or None if unavailable."""
    m_obj = media or {}
    status = str(m_obj.get("status") or "").upper().strip()
    sd = m_obj.get("startDate") or {}
    y, m, d = sd.get("year"), sd.get("month"), sd.get("day")
    today = (now_ist or get_ist_now()).date()
    try:
        if y and m and d:
            rel_dt = datetime(int(y), int(m), int(d)).date()
            return (today - rel_dt).days
        if y and m:
            rel_dt = datetime(int(y), int(m), 1).date()
            return (today - rel_dt).days
        if y:
            if int(y) > today.year:
                return -365
            if int(y) < today.year:
                return 365
    except Exception:
        pass
    if status == "NOT_YET_RELEASED":
        return -1
    return None


_MINOR_TITLE_WORDS = {
    "a", "an", "and", "as", "at", "but", "by", "for", "if", "in",
    "nor", "of", "on", "or", "so", "the", "to", "up", "yet",
}


def format_display_title(title):
    """Apply clean Title Case to lowercase titles (e.g. 'Window between us' -> 'Window Between Us')."""
    raw = re.sub(r"\s+", " ", (title or "")).strip()
    if not raw:
        return ""
    words = raw.split(" ")
    out = []
    for idx, w in enumerate(words):
        if any(c.isupper() for c in w):
            out.append(w)
            continue
        low = w.lower()
        if idx == 0 or idx == len(words) - 1 or low not in _MINOR_TITLE_WORDS:
            out.append(w[:1].upper() + w[1:])
        else:
            out.append(low)
    return " ".join(out)


def pick_english_friendly_title(media, fallback="Unknown"):
    """Prefer AniList title.english, else clean ASCII English synonym, else romaji, with Title Case."""
    t = (media or {}).get("title") or {}
    eng = (t.get("english") or "").strip()
    if eng:
        return format_display_title(eng)
    for syn in (media or {}).get("synonyms") or []:
        s = re.sub(r"\s+", " ", str(syn or "")).strip()
        if len(s) >= 4 and all(ord(c) < 128 for c in s) and re.search(r"[A-Za-z]", s):
            return format_display_title(s)
    romaji = (t.get("romaji") or "").strip()
    return format_display_title(romaji or fallback)


def compute_balanced_card_schedule(final_duration, target_card_sec=3.0, min_cards=5):
    """Decouple visual card pacing from caption/beat drift (2.4s-3.6s per card across final_duration)."""
    total = max(2.4, float(final_duration))
    card_count = max(min_cards, int(round(total / target_card_sec)))
    if total < min_cards * 2.4:
        card_count = max(1, int(total // 2.4))
    seg = total / card_count
    schedule = []
    for idx in range(card_count):
        t0 = round(idx * seg, 3)
        t1 = round(total, 3) if idx == card_count - 1 else round((idx + 1) * seg, 3)
        schedule.append((t0, max(0.4, round(t1 - t0, 3))))
    return schedule


def is_upcoming_movie(media):
    """Return True if AniList movie has NOT_YET_RELEASED status or a future release date/year."""
    m_obj = media or {}
    if str(m_obj.get("status") or "").upper().strip() == "NOT_YET_RELEASED":
        return True
    sd = m_obj.get("startDate") or {}
    y, m, d = sd.get("year"), sd.get("month"), sd.get("day")
    today = get_ist_now().date()
    try:
        if y and int(y) > today.year:
            return True
        if y and m and d:
            return datetime(int(y), int(m), int(d)).date() > today
        if y and m:
            return int(y) == today.year and int(m) > today.month
    except Exception:
        pass
    return False


def format_movie_release_date(media):
    """Format AniList startDate/status into accurate release strings (e.g. '2027 Release', 'Releasing Dec 25')."""
    m_obj = media or {}
    status = str(m_obj.get("status") or "").upper().strip()
    sd = m_obj.get("startDate") or {}
    y, m, d = sd.get("year"), sd.get("month"), sd.get("day")
    today = get_ist_now().date()
    try:
        if y and m and d:
            dt = datetime(int(y), int(m), int(d)).date()
            if status == "NOT_YET_RELEASED" or dt > today:
                if int(y) > today.year:
                    return f"Releasing {dt.strftime('%b %d, %Y')}"
                return f"Releasing {dt.strftime('%b %d')}"
            return f"Released {dt.strftime('%b %d, %Y')}"
        if y and m:
            dt = datetime(int(y), int(m), 1).date()
            if status == "NOT_YET_RELEASED" or int(y) > today.year or (int(y) == today.year and int(m) > today.month):
                return f"Releasing {dt.strftime('%B %Y')}"
            return dt.strftime("%B %Y")
        if y:
            return f"{int(y)} Release"
        if status == "NOT_YET_RELEASED":
            return "Upcoming Release"
        return "Out This Month"
    except Exception:
        return "Upcoming Release" if status == "NOT_YET_RELEASED" else "Out This Month"


def fetch_new_releasing_movies(
    country_code,
    blocked_ids=None,
    blocked_titles=None,
    now_ist=None,
    min_popularity=None,
):
    """Fetch newly releasing JP/CN anime movies in [today-14d, today+30d] from AniList.

    Respects Retry-After / X-RateLimit-Reset on 429 and filters out 30-day locked IDs/titles.
    """
    now_dt = now_ist or get_ist_now()
    is_sunday = now_dt.weekday() == 6
    if min_popularity is None:
        if country_code == "CN":
            min_pop = 300 if is_sunday else 1500
        else:
            min_pop = 1000 if is_sunday else 8000
    else:
        min_pop = min_popularity

    start_gt, start_lt = _movie_window_bounds(now_dt)
    payload = json.dumps({
        "query": JP_MOVIE_QUERY,
        "variables": {
            "page": 1,
            "perPage": 15,
            "country": country_code,
            "gt": start_gt,
            "lt": start_lt,
        },
    }).encode("utf-8")

    raw_media = []
    for _attempt in range(2):
        req = urllib.request.Request(
            ANILIST_API,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "KomaVelt-RSS-Bot/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_media = (json.loads(resp.read().decode("utf-8")).get("data") or {}).get("Page", {}).get("media") or []
            break
        except urllib.error.HTTPError as err:
            if err.code == 429:
                retry_after = err.headers.get("Retry-After") or err.headers.get("X-RateLimit-Reset")
                wait_s = 3.0
                if retry_after:
                    try:
                        val = float(retry_after)
                        wait_s = max(1.0, min(val - time.time(), 15.0)) if val > 1_000_000_000 else max(1.0, min(val, 15.0))
                    except ValueError:
                        pass
                print(f"[AniList:Movie] 429 rate-limit -> sleeping {wait_s:.1f}s")
                time.sleep(wait_s)
                continue
            print(f"[AniList:Movie] HTTP warning ({country_code}): {err}")
            break
        except Exception as err:
            print(f"[AniList:Movie] Fetch warning ({country_code}): {err}")
            break

    b_ids = set(blocked_ids or set())
    b_norms = {normalize_title(t) for t in (blocked_titles or []) if normalize_title(t)}
    results = []
    for item in raw_media:
        if item.get("countryOfOrigin") != country_code or item.get("format") != "MOVIE":
            continue
        mid = item.get("id")
        if mid in b_ids:
            continue
        allowed, block_reason = check_media_allowed(item)
        if not allowed:
            print(f"[AniList:Movie] Skipping id={mid}: {block_reason}")
            continue
        if int(item.get("popularity") or 0) < min_pop:
            continue
        raw_desc = sanitize_text(item.get("description") or "")
        import hook_master
        if not raw_desc or hook_master.is_synopsis_too_thin(raw_desc):
            print(f"[AniList:Movie] Skipping id={mid}: synopsis too thin")
            continue
        cand_norms = set(extract_canonical_titles(item))
        if b_norms and (cand_norms & b_norms):
            continue
        days_since = compute_days_since_release(item, now_ist=now_dt)
        if days_since is not None and days_since > 45:
            continue
        results.append(item)
    return results


def fetch_jp_anime_for_shorts(history, count=2, exclude_ids=None, lock=None):
    if count <= 0:
        return []
    if lock is None:
        lock = build_blocked_lock(history)
    exclude_ids = set(exclude_ids or set())
    now_ist = get_ist_now()
    day_of_year = now_ist.timetuple().tm_yday
    sources = [
        ("TRENDING_DESC", (day_of_year % 15) + 1),
        ("POPULARITY_DESC", (day_of_year % 25) + 1),
        ("SCORE_DESC", (day_of_year % 20) + 1),
    ]
    chosen = []
    seen = set(exclude_ids)

    # Priority Takeover + Sunday Movie Special: up to 1 newly releasing JP movie in [today-14d, today+30d]
    new_movies = fetch_new_releasing_movies(
        "JP",
        blocked_ids=seen | (lock.get("ids") or set()),
        blocked_titles=lock.get("raw_titles") or [],
        now_ist=now_ist,
    )
    for item in new_movies:
        mid = item.get("id")
        if mid and mid not in seen and not is_recently_posted(mid, history, media=item, lock=lock):
            seen.add(mid)
            chosen.append(item)
            rel_str = format_movie_release_date(item)
            mode_tag = "Sunday Movie Special" if now_ist.weekday() == 6 else "Breakout New Movie Takeover"
            print(f"[JP-Shorts] {mode_tag}: {(item.get('title') or {}).get('english') or (item.get('title') or {}).get('romaji')} ({rel_str}, id={mid})")
            break

    candidate_pool = []
    thin_fallback = []
    fallback_seen = set(seen)
    fallback_posted = []
    target_pool_size = max(count * 4, 8)
    import hook_master

    def _scan_jp_page(sort_by, page_num):
        payload = json.dumps({
            "query": JP_ANIME_QUERY,
            "variables": {"page": page_num, "perPage": 20, "sort": [sort_by]},
        }).encode("utf-8")
        req = urllib.request.Request(
            ANILIST_API,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "KomaVelt-RSS-Bot/1.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            page_data = (json.loads(resp.read().decode("utf-8")).get("data") or {}).get("Page") or {}
        return page_data.get("media") or [], (page_data.get("pageInfo") or {}).get("hasNextPage")

    def _process_jp_items(items):
        random.shuffle(items)
        for item in items:
            if item.get("countryOfOrigin") != "JP":
                continue
            mid = item.get("id")
            allowed, block_reason = check_media_allowed(item)
            if not allowed:
                print(f"[JP-Shorts] Skipping '{(item.get('title') or {}).get('english') or (item.get('title') or {}).get('romaji')}' (id={mid}): {block_reason}")
                continue
            if not mid or mid in seen:
                continue
            raw_desc = sanitize_text(item.get("description") or "")
            is_thin = hook_master.is_synopsis_too_thin(raw_desc)
            if not is_recently_posted(mid, history, media=item, lock=lock):
                seen.add(mid)
                if is_thin:
                    t_dbg = (item.get("title") or {}).get("english") or (item.get("title") or {}).get("romaji") or mid
                    print(f"[JP-Shorts] Skipping '{t_dbg}' (id={mid}): synopsis too thin")
                    thin_fallback.append(item)
                    continue
                candidate_pool.append(item)
                if len(candidate_pool) >= target_pool_size:
                    break
            elif not is_thin and mid not in fallback_seen:
                fallback_seen.add(mid)
                fallback_posted.append(item)

    for sort_by, start_page in sources:
        for offset in range(15):
            if len(candidate_pool) >= target_pool_size:
                break
            try:
                items, has_next = _scan_jp_page(sort_by, start_page + offset)
            except Exception as err:
                print(f"[JP-Shorts] AniList fetch warning ({sort_by}): {err}")
                continue
            if not items:
                break
            _process_jp_items(items)
            if has_next is False:
                break
        if len(candidate_pool) >= target_pool_size:
            break

    if not candidate_pool:
        for sort_by, start_page in sources:
            for page_num in range(1, start_page):
                if len(candidate_pool) >= target_pool_size:
                    break
                try:
                    items, _ = _scan_jp_page(sort_by, page_num)
                except Exception as err:
                    print(f"[JP-Shorts] AniList fetch warning ({sort_by} p{page_num}): {err}")
                    continue
                if not items:
                    break
                _process_jp_items(items)
            if len(candidate_pool) >= target_pool_size:
                break

    if not candidate_pool and thin_fallback:
        candidate_pool = thin_fallback[:target_pool_size]
    elif not candidate_pool and fallback_posted:
        fallback_posted.sort(
            key=lambda it: get_last_posted_date(it.get("id"), history, media=it, lock=lock) or "0000-00-00"
        )
        for it in fallback_posted[:target_pool_size]:
            it["_repost_fallback"] = True
        candidate_pool = fallback_posted[:target_pool_size]

    try:
        from short_voice_engine import select_series_with_gemini
        blocked_titles = list(lock.get("raw_titles") or [])
        while len(chosen) < count and candidate_pool:
            picked = select_series_with_gemini(
                candidate_pool,
                category="jp_anime",
                blocked_titles=blocked_titles,
                today_ist=now_ist.strftime("%Y-%m-%d"),
            )
            if picked and picked in candidate_pool:
                chosen.append(picked)
                candidate_pool.remove(picked)
                t_obj = picked.get("title") or {}
                blocked_titles.append(str(t_obj.get("english") or t_obj.get("romaji") or ""))
            else:
                break
    except Exception as err:
        print(f"[JP-Shorts] Gemini title pick skipped: {err}")

    for item in candidate_pool:
        if len(chosen) >= count:
            break
        chosen.append(item)
    return chosen


def prepare_daily_jp_anime_shorts(history):
    """Ensure strictly up to 1 JP anime Short (countryOfOrigin == JP) is queued per IST day."""
    now_ist = get_ist_now()
    today_ist = now_ist.strftime("%Y-%m-%d")
    date_tag = now_ist.strftime("%Y%m%d")

    shorts_map = history.setdefault(SHORTS_HISTORY_KEY, {})
    if not isinstance(shorts_map, dict):
        shorts_map = {}
        history[SHORTS_HISTORY_KEY] = shorts_map
    today_list = shorts_map.setdefault(today_ist, [])
    if not isinstance(today_list, list):
        today_list = []
        shorts_map[today_ist] = today_list

    lock = build_blocked_lock(history)
    blocked_jp_ids = set()
    pruned_today_list = []
    pruned_any = False
    for e in today_list:
        if isinstance(e, dict) and e.get("category") == "jp_anime" and is_queued_entry_blocked(e, history, today_ist, lock=lock):
            if e.get("id"):
                blocked_jp_ids.add(e.get("id"))
            print(f"[JP-Shorts] Pruning blocked-duplicate queued entry '{e.get('title')}' (id={e.get('id')}) from {today_ist} IST slot.")
            pruned_any = True
            continue
        pruned_today_list.append(e)
    if pruned_any:
        today_list[:] = pruned_today_list
        save_history(history)

    existing_jp = [
        e for e in today_list
        if isinstance(e, dict) and e.get("category") == "jp_anime"
    ]
    quota = SHORTS_DAILY_QUOTA["jp_anime"]
    remaining = max(0, quota - len(existing_jp))
    if remaining == 0:
        print(f"[JP-Shorts] {today_ist} IST quota already met ({len(existing_jp)}/{quota}). Skipping extra JP Shorts.")
        return existing_jp

    os.makedirs(REELS_DIR, exist_ok=True)
    exclude_ids = {e.get("id") for e in existing_jp if e.get("id")} | blocked_jp_ids
    items = fetch_jp_anime_for_shorts(history, count=remaining, exclude_ids=exclude_ids, lock=lock)
    if not items:
        print(f"[JP-Shorts] No fresh JP anime found for {today_ist} IST.")
        return existing_jp

    keep_paths = {os.path.abspath(e.get("reel_file", "")) for e in existing_jp if e.get("reel_file")}
    keep_covers = {os.path.abspath(e.get("cover_file", "")) for e in existing_jp if e.get("cover_file")}
    for m in items:
        if m.get("countryOfOrigin") != "JP":
            continue
        title = sanitize_text(pick_english_friendly_title(m, fallback="Top Anime"))
        genres = sanitize_text(", ".join((m.get("genres") or ["Action", "Adventure"])[:3]))
        unreleased = is_unreleased_media(m)
        score = None if unreleased else (m.get("averageScore") or 80)
        short_desc = clean_hook_sentence(m.get("description") or "", max_chars=155)
        cov_obj = m.get("coverImage") or {}
        candidate_urls = [u.strip() for u in (cov_obj.get("extraLarge"), cov_obj.get("large"), m.get("bannerImage")) if u and str(u).strip()]
        if not candidate_urls:
            continue

        reel_filename = f"jp_anime_{m['id']}_{date_tag}.mp4"
        reel_path = f"{REELS_DIR}/{reel_filename}"
        cover_filename = f"jp_anime_{m['id']}_{date_tag}_cover.jpg"
        cover_path = f"{REELS_DIR}/{cover_filename}"
        tmp_s1 = os.path.join(REELS_DIR, f"tmp_jp_{m['id']}_1.jpg")
        tmp_s2 = os.path.join(REELS_DIR, f"tmp_jp_{m['id']}_2.jpg")
        extra_crop_paths = []
        reel_ok = os.path.exists(reel_path) and os.path.getsize(reel_path) > 0
        cover_ok = os.path.exists(cover_path) and os.path.getsize(cover_path) > 0
        if not reel_ok or not cover_ok:
            try:
                pool_imgs = []
                for curl in candidate_urls:
                    try:
                        req = urllib.request.Request(curl, headers={"User-Agent": "KomaVelt-RSS-Bot/1.0"})
                        with urllib.request.urlopen(req, timeout=20) as resp:
                            pool_imgs.append(Image.open(io.BytesIO(resp.read())).convert("RGB"))
                    except Exception:
                        pass
                if not pool_imgs:
                    raise RuntimeError("No official artwork candidates could be downloaded")
                cover = select_best_cover_image(pool_imgs, prefer_portrait=True) or pool_imgs[0]
                is_mv = m.get("format") == "MOVIE"
                series_lbl = derive_noir_hype_series_label(
                    category="jp_anime",
                    fmt=m.get("format") or "TV",
                    status=m.get("status") or "",
                    season_year=m.get("seasonYear") or (m.get("startDate") or {}).get("year"),
                    title=title,
                    episodes=m.get("episodes"),
                )
                fact_badge = sanitize_fact_badge(
                    release_date=format_movie_release_date(m) if is_mv else "",
                    episodes=None if unreleased else m.get("episodes"),
                    score=score,
                    is_unreleased=unreleased,
                )
                _, cover_ok, _ = build_noir_hype_with_fallback(
                    cover,
                    cover_path,
                    hook_text="Is this worth watching?",
                    title=title,
                    series_label=series_lbl,
                    fact_badge=fact_badge,
                    anilist_id=m.get("id"),
                    expected_anilist_id=m.get("id"),
                )
                if not reel_ok:
                    build_graphic(cover, title, genres, score, 1080, 1920, tmp_s1, media_label="ANIME")
                    extra_visuals = fetch_official_media_visuals(m, pool_imgs=pool_imgs, max_extra=4)
                    info_cards = build_reel_info_cards(
                        cover,
                        title,
                        genres,
                        score,
                        short_desc,
                        REELS_DIR,
                        prefix=f"tmp_jp_{m['id']}",
                        media_label="ANIME",
                        media_obj=m,
                        extra_visuals=extra_visuals,
                    )
                    tmp_s2 = info_cards[0] if info_cards else tmp_s1
                    extra_crop_paths = info_cards[1:] if len(info_cards) > 1 else []
                    reel_res = create_reel_video(
                        tmp_s1,
                        tmp_s2,
                        reel_path,
                        title=title,
                        genres=genres,
                        score=score,
                        synopsis=short_desc,
                        media_label="ANIME",
                        history=history,
                        is_movie=(m.get("format") == "MOVIE"),
                        release_date=format_movie_release_date(m) if (m.get("format") == "MOVIE") else "",
                        is_upcoming=is_upcoming_movie(m) if (m.get("format") == "MOVIE") else False,
                        days_since_release=compute_days_since_release(m) if (m.get("format") == "MOVIE") else None,
                        extra_slides=extra_crop_paths,
                        cover_frame_path=cover_path if cover_ok else None,
                        item_id=m["id"],
                        source_meta=m,
                        require_verified=True,
                    )
                    if not reel_res or not os.path.exists(reel_path):
                        print(f"[JP-Shorts] Skipping '{title}': reel generation/fact-check failed.")
                        continue
                    from social_publisher import verify_reel_visuals
                    vqa_ok = verify_reel_visuals(reel_path, title=title)
                    if not vqa_ok:
                        print(f"[JP-Shorts] Vision QA failed for '{title}'; retrying once...")
                        vqa_ok = verify_reel_visuals(reel_path, title=title)
                    if not vqa_ok:
                        print(f"[JP-Shorts] Vision QA failed/unchecked after retry for '{title}'; skipping video.")
                        if os.path.exists(reel_path):
                            os.remove(reel_path)
                        continue
                    reel_ok = True
                    script_meta = (reel_res or {}).get("script") or {}
                    fc_meta = (reel_res or {}).get("fact_check") or {}
                    beat0_txt = str(((script_meta.get("beats") or [{}])[0] or {}).get("display_text") or "").strip()
                    is_backup_hook = (
                        str(script_meta.get("hook_pattern") or "").strip().lower() == "safe_fallback"
                        or beat0_txt.lower() == "should this be on your watchlist?"
                    )
                    hook_line = (
                        "WORTH WATCHING?"
                        if is_backup_hook
                        else str(script_meta.get("thumbnail_hook") or beat0_txt or "WORTH WATCHING?").strip()
                    )
                    if hook_line:
                        _, cover_ok, _ = build_noir_hype_with_fallback(
                            cover,
                            cover_path,
                            hook_text=hook_line,
                            title=title,
                            series_label=series_lbl,
                            fact_badge=fact_badge,
                            anilist_id=m.get("id"),
                            expected_anilist_id=m.get("id"),
                        )
                        if cover_ok:
                            from quality_gate import validate_cover_image
                            cov_v = validate_cover_image(
                                cover_path,
                                cover_meta={"has_frame": False, "hook_text": hook_line, "series_label": series_lbl},
                            )
                            if cov_v:
                                print(f"[JP-Shorts] Cover quality check warning for '{title}': {'; '.join(cov_v)}")
                                cover_ok = False
            except Exception as err:
                print(f"[JP-Shorts] Reel generation error for {title}: {err}")
                script_meta, fc_meta = {}, {}
            finally:
                for tmp_f in [tmp_s1, tmp_s2, *extra_crop_paths]:
                    if os.path.exists(tmp_f):
                        os.remove(tmp_f)
        else:
            script_meta, fc_meta = {}, {}

        if not reel_ok:
            continue
        keep_paths.add(os.path.abspath(reel_path))
        if cover_ok:
            keep_covers.add(os.path.abspath(cover_path))
        history[str(m["id"])] = today_ist
        is_movie = m.get("format") == "MOVIE"
        default_tags = "#anime #AnimeMovie #manga #komavelt #shorts" if is_movie else "#anime #manga #komavelt #shorts"
        if script_meta.get("beats"):
            rec_scripts = history.setdefault("_recent_scripts", [])
            rec_scripts.append(f"{title}: " + " ".join(str(b.get("display_text") or "") for b in script_meta["beats"])[:220])
            history["_recent_scripts"] = rec_scripts[-30:]
        today_list.append({
            "id": m["id"],
            "anilist_id": m["id"],
            "format": m.get("format") or "TV",
            "canonical_titles": extract_canonical_titles(m, extra=title),
            "date": today_ist,
            "date_ist": today_ist,
            "category": "jp_anime",
            "countryOfOrigin": "JP",
            "title": title,
            **({"repost_fallback": True} if m.get("_repost_fallback") else {}),
            "youtube_title": script_meta.get("youtube_title") or "",
            "youtube_description": script_meta.get("youtube_description") or "",
            "verdict": script_meta.get("verdict") or "",
            "where_to_start": script_meta.get("where_to_start") or "",
            "hook_pattern": script_meta.get("hook_pattern") or "",
            "hook_master_category": script_meta.get("hook_master_category") or "",
            "script_beats": script_meta.get("beats") or [],
            "fact_check": fc_meta,
            "vision_qa": {"pass": True},
            "genres": genres,
            "score": score,
            "synopsis": short_desc,
            "amazon_url": "https://www.amazon.in/s?k=manga+box+set&tag=aniguide-21",
            "watch_url": f"{SITE_URL}?anime={m['id']}&utm_source=social&utm_medium=daily_jp_anime",
            "hashtags": script_meta.get("hashtags") or default_tags,
            "reel_file": reel_path,
            "reel_url": f"{RAW_BASE}{REELS_DIR}/{reel_filename}",
            "cover_file": cover_path if cover_ok else "",
            "cover_url": f"{RAW_BASE}{REELS_DIR}/{cover_filename}" if cover_ok else "",
            "telegram": False,
            "instagram": False,
            "instagram_id": "",
            "youtube": False,
            "youtube_id": "",
        })

    for old_path in glob.glob(os.path.join(REELS_DIR, "jp_anime_*.mp4")):
        if os.path.abspath(old_path) not in keep_paths:
            try:
                os.remove(old_path)
            except OSError:
                pass
    for old_cov in glob.glob(os.path.join(REELS_DIR, "jp_anime_*_cover.jpg")):
        if os.path.abspath(old_cov) not in keep_covers:
            try:
                os.remove(old_cov)
            except OSError:
                pass

    save_history(history)
    active_jp = [
        e for e in today_list
        if isinstance(e, dict) and e.get("category") == "jp_anime" and not e.get("blocked_duplicate")
    ]
    print(f"[JP-Shorts] {today_ist} IST ready: {len(active_jp)}/{quota} JP anime Short(s).")
    return active_jp


if __name__ == "__main__":
    import sys

    if "--publish-social" in sys.argv:
        from social_publisher import publish_daily_donghua
        publish_daily_donghua()
    else:
        history = load_history()
        manga_list = fetch_manga(history)
        build_rss(manga_list, history)
        generate_sitemap()

        # Prepare strictly 1 JP anime Short (countryOfOrigin == JP) per IST day
        prepare_daily_jp_anime_shorts(history)

        # Auto-rotate daily Donghua campaigns, generate strictly 1 CN Donghua Short & post to Telegram
        from dynamic_donghua import update_daily_donghua
        update_daily_donghua(post_to_telegram)

        from short_voice_engine import log_quota_summary
        log_quota_summary()
