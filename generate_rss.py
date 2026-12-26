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

IST = ZoneInfo("Asia/Kolkata")
SHORTS_HISTORY_KEY = "_shorts_posts"
SHORTS_DAILY_QUOTA = {"jp_anime": 2, "cn_donghua": 1}
TELEGRAM_HISTORY_KEY = "telegram_posts"
TELEGRAM_DAILY_CAP = {"jp_anime": 2, "cn_donghua": 1}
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
    media(type: MANGA, countryOfOrigin: "JP", sort: $sort, isAdult: false) {
      id
      title { english romaji }
      synonyms
      description(asHtml: false)
      coverImage { extraLarge large }
      genres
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

def clean_hook_sentence(text, max_chars=155):
    """Trim to a natural, complete sentence or clean phrase (no awkward mid-word cuts)."""
    text = sanitize_text(text)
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
    cutoff = (datetime.now(timezone.utc) - timedelta(days=NO_REPEAT_DAYS)).strftime("%Y-%m-%d")
    pruned = {}
    for k, v in history.items():
        if k == "_donghua_posts" and isinstance(v, dict):
            pruned[k] = {
                dk: dv for dk, dv in v.items()
                if isinstance(dk, str) and dk >= cutoff and isinstance(dv, (dict, list))
            }
        elif k == SHORTS_HISTORY_KEY and isinstance(v, dict):
            pruned[k] = {
                dk: dv for dk, dv in v.items()
                if isinstance(dk, str) and dk >= cutoff and isinstance(dv, list)
            }
        elif k == TELEGRAM_HISTORY_KEY:
            if isinstance(v, dict):
                pruned[k] = {
                    dk: dv for dk, dv in v.items()
                    if isinstance(dk, str) and dk >= cutoff and isinstance(dv, list)
                }
            elif isinstance(v, list):
                pruned[k] = [
                    r for r in v
                    if isinstance(r, dict) and str(r.get("date_ist") or "") >= cutoff
                ]
        elif k == "_recent_bgm" and isinstance(v, list):
            pruned[k] = [str(x) for x in v[-3:] if isinstance(x, str)]
        elif isinstance(v, str) and v >= cutoff:
            pruned[k] = v
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(pruned, f, indent=2, ensure_ascii=False)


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
    """True when an unpublished queued Short is blocked by flag or active 30-day AniList/YouTube lock."""
    if not isinstance(entry, dict):
        return True
    if entry.get("blocked_duplicate"):
        return True
    if _entry_is_published(entry):
        return False

    # Check YouTube 30-day upload titles
    yt_titles = (lock or {}).get("yt_titles") or set()
    aliases = []
    norm_t = normalize_title(entry.get("title"))
    if norm_t:
        aliases.append(norm_t)
    for ct in entry.get("canonical_titles") or []:
        norm_ct = normalize_title(ct)
        if norm_ct and norm_ct not in aliases:
            aliases.append(norm_ct)

    for alias in aliases:
        if alias in yt_titles:
            return True
        if len(alias) >= 5:
            pat = re.compile(rf"\b{re.escape(alias)}\b")
            if any(pat.search(yt_t) for yt_t in yt_titles):
                return True

    # Check prior-day (< date_ist) 30-day AniList IDs and titles in posted_history.json
    try:
        ref_day = datetime.strptime(date_ist, "%Y-%m-%d").date()
    except Exception:
        ref_day = get_ist_now().date()
    cutoff_date = (ref_day - timedelta(days=NO_REPEAT_DAYS)).strftime("%Y-%m-%d")

    eid = entry.get("anilist_id") or entry.get("id")
    if eid is not None:
        prev_date = (history or {}).get(str(eid))
        if isinstance(prev_date, str) and cutoff_date <= prev_date < date_ist:
            return True

    for map_key in (SHORTS_HISTORY_KEY, "_donghua_posts"):
        pmap = (history or {}).get(map_key) or {}
        if not isinstance(pmap, dict):
            continue
        for d_str, items in pmap.items():
            if not isinstance(d_str, str) or d_str >= date_ist or d_str < cutoff_date:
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

_SEASON_SUFFIX_RE = re.compile(
    r"\b(?:season\s*\d+|part\s*\d+|cour\s*\d+|s\d+|\d+(?:st|nd|rd|th)\s*(?:season|cour|part)|"
    r"final\s*season|the\s*movie|ova|ona)\b|\(\d{4}\)",
    re.IGNORECASE,
)


def normalize_title(title):
    s = (title or "").lower().strip()
    if not s:
        return ""
    s = _SEASON_SUFFIX_RE.sub(" ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def extract_canonical_titles(media, extra=""):
    if not media and not extra:
        return []
    t = (media or {}).get("title") or {}
    raw_list = []
    for candidate in (t.get("english"), t.get("romaji"), extra):
        if isinstance(candidate, str) and candidate.strip():
            raw_list.append(candidate.strip())
    for syn in (media or {}).get("synonyms") or []:
        if isinstance(syn, str) and syn.strip():
            raw_list.append(syn.strip())
    out = []
    seen = set()
    for r in raw_list:
        norm = normalize_title(r)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def fetch_youtube_recent_uploads(days=NO_REPEAT_DAYS, max_items=150):
    """Read last N days of uploaded titles from connected YouTube channel (fail-open if unavailable)."""
    cid = os.getenv("YT_CLIENT_ID", "").strip()
    csec = os.getenv("YT_CLIENT_SECRET", "").strip()
    rtok = os.getenv("YT_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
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
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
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
                if pub_str:
                    try:
                        pub_dt = datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
                        if pub_dt < cutoff_dt:
                            return titles
                    except Exception:
                        pass
                raw_t = str(snip.get("title") or "").strip()
                raw_t = re.sub(r"\s*[—–-]\s*(?:Anime|Donghua)\s+Watch\s+Guide.*$", "", raw_t, flags=re.IGNORECASE)
                raw_t = re.sub(r"#Shorts\b", "", raw_t, flags=re.IGNORECASE).strip()
                if raw_t:
                    titles.append(raw_t)
            page_token = pl_resp.get("nextPageToken")
            if not page_token:
                break
        return titles
    except Exception as err:
        print(f"[DupLock] YouTube recent uploads check skipped (fail-open): {str(err)[:160]}")
        return []


def build_blocked_lock(history):
    """Combine local posted_history.json (30-day + permanent IDs) and YouTube 30-day uploads."""
    cutoff_date = (get_ist_now().date() - timedelta(days=NO_REPEAT_DAYS)).strftime("%Y-%m-%d")
    blocked_ids = set()
    blocked_titles = set()
    yt_titles = set()

    for k, v in (history or {}).items():
        if str(k).isdigit() and isinstance(v, str):
            try:
                last_date = datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - last_date).days < NO_REPEAT_DAYS:
                    blocked_ids.add(int(k))
            except Exception:
                blocked_ids.add(int(k))

    for map_key in (SHORTS_HISTORY_KEY, "_donghua_posts"):
        pmap = (history or {}).get(map_key) or {}
        if not isinstance(pmap, dict):
            continue
        for d_str, entries in pmap.items():
            if not isinstance(d_str, str) or d_str < cutoff_date:
                continue
            elist = [entries] if isinstance(entries, dict) else (entries if isinstance(entries, list) else [])
            for e in elist:
                if not isinstance(e, dict):
                    continue
                for id_key in ("anilist_id", "id"):
                    if e.get(id_key) is not None:
                        try:
                            blocked_ids.add(int(e[id_key]))
                        except Exception:
                            pass
                norm_t = normalize_title(e.get("title"))
                if norm_t:
                    blocked_titles.add(norm_t)
                for ct in e.get("canonical_titles") or []:
                    norm_ct = normalize_title(ct)
                    if norm_ct:
                        blocked_titles.add(norm_ct)

    for yt_raw in fetch_youtube_recent_uploads(days=NO_REPEAT_DAYS, max_items=150):
        norm_yt = normalize_title(yt_raw)
        if norm_yt:
            yt_titles.add(norm_yt)
            blocked_titles.add(norm_yt)

    print(
        f"[DupLock] Active 30d lock: {len(blocked_ids)} AniList IDs, "
        f"{len(blocked_titles)} normalized titles ({len(yt_titles)} from YouTube)."
    )
    return {"ids": blocked_ids, "titles": blocked_titles, "yt_titles": yt_titles}


def is_recently_posted(manga_id, history, media=None, lock=None):
    if manga_id is not None:
        try:
            mid = int(manga_id)
            if lock and mid in lock["ids"]:
                return True
        except Exception:
            pass
    last_date_str = (history or {}).get(str(manga_id))
    if isinstance(last_date_str, str):
        try:
            last_date = datetime.strptime(last_date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - last_date).days < NO_REPEAT_DAYS:
                return True
        except Exception:
            pass
    if lock and media is not None:
        for alias in extract_canonical_titles(media):
            if alias in lock["titles"] or alias in lock["yt_titles"]:
                return True
            if len(alias) >= 5:
                pat = re.compile(rf"\b{re.escape(alias)}\b")
                for yt_t in lock["yt_titles"]:
                    if pat.search(yt_t):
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


def build_fullbleed_cover(cover_img, out_path):
    """Render a clean, full-bleed 1080x1920 official poster cover with upper-third focal framing."""
    if cover_img is None or Image is None:
        raise ValueError("cover_img and Pillow are required for build_fullbleed_cover")
    out_dir = os.path.dirname(os.path.abspath(out_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    fitted = fit_cover_image(cover_img.convert("RGB"), 1080, 1920, focal_x=0.5, focal_y=0.30)
    fitted.save(out_path, "JPEG", quality=92)
    return out_path


def generate_multicrop_cards(cover_images, out_dir, prefix="card", media_label="ANIME", target_count=6):
    """Generate 5-6 visually distinct 1080x1920 cover-cropped card frames across poster/banner/characters."""
    if not cover_images or Image is None:
        return []
    os.makedirs(out_dir, exist_ok=True)
    focal_specs = [
        (0.50, 0.35, 680, 740),
        (0.50, 0.18, 760, 820),
        (0.25, 0.42, 700, 780),
        (0.75, 0.42, 700, 780),
        (0.50, 0.65, 740, 800),
        (0.50, 0.50, 820, 900),
    ]
    W, H = 1080, 1920
    glow_color = (0, 200, 230, 85) if media_label == "DONGHUA" else (230, 30, 65, 85)
    out_paths = []
    count = max(5, int(target_count))
    for idx in range(count):
        src = cover_images[idx % len(cover_images)]
        fx, fy, tw, th = focal_specs[idx % len(focal_specs)]
        bg = fit_cover_image(src, W, H, focal_x=fx, focal_y=fy).filter(ImageFilter.GaussianBlur(36))
        overlay = Image.new("RGBA", (W, H), (8, 10, 18, 205))
        canvas = Image.alpha_composite(bg.convert("RGBA"), overlay)
        cropped = fit_cover_image(src, tw, th, focal_x=fx, focal_y=fy)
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
        title_font = load_font(46, bold=True)
        wrapped = textwrap.wrap(title, width=24)
        lines = wrapped[:2]
        if len(wrapped) > 2:
            lines[1] = lines[1][:21].rstrip() + "..."
        y_text = cy + target_h + 52
        for line in lines:
            tb = draw.textbbox((0, 0), line, font=title_font)
            draw.text(((W - (tb[2] - tb[0])) // 2, y_text), line, font=title_font, fill=(255, 255, 255, 255))
            y_text += 56

        sub_font = load_font(26, bold=False)
        if media_label == "DONGHUA":
            sub_text = f"{genres}  |  Watch Order & Guide" if genres else "Canon Watch Order & Guide"
        else:
            sub_text = f"{genres}  |  Watch Order & Box Sets" if genres else "Canon Watch Order & Box Sets"
        sb = draw.textbbox((0, 0), sub_text, font=sub_font)
        draw.text(((W - (sb[2] - sb[0])) // 2, y_text + 12), sub_text, font=sub_font, fill=(200, 210, 225, 255))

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
):
    """Render a 1080x1920 30fps reel with balanced 2.4-3.6s card swaps, KomaVelt branding, Gemini 3.8 voiceover,
    one-word SKILL.md captions, mood-matched Music/, ffmpeg micro-SFX, and -14 LUFS mastering.
    """
    from short_voice_engine import synthesize_short_voiceover

    fps = 30
    fade_dur = 0.25
    has_cover_hold = bool(cover_frame_path and os.path.exists(cover_frame_path))
    cover_hold = 0.15 if has_cover_hold else 0.0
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
        )

        # Keep safe 0.35s trailing pad after last spoken word so final words/captions never clip
        if voice_info and os.path.exists(voice_wav):
            raw_last_word_end = float(voice_info.get("last_word_end") or voice_info["duration_sec"])
            last_word_end = raw_last_word_end + cover_hold
            total_dur = max(12.0, float(voice_info["duration_sec"]) + cover_hold, last_word_end + 0.35)
            if cover_hold > 0 and os.path.exists(ass_path):
                _shift_ass_timestamps(ass_path, cover_hold)
        else:
            last_word_end = None
            total_dur = 12.0

        # Decouple visual card pacing: evenly distribute (total_dur - cover_hold) across balanced 2.4s-3.6s cards
        raw_schedule = compute_balanced_card_schedule(max(2.4, total_dur - cover_hold), target_card_sec=3.0, min_cards=5)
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
        logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "Komavelt.png")
        has_logo = os.path.exists(logo_path)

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
            if s_idx % 2 == 0:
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
            for slot_idx, (slot_t0, slot_dur) in enumerate(card_schedule[1:], start=1):
                s_idx = slot_idx % len(all_slides)
                if s_idx == 0:
                    continue
                slot_t1 = round(min(total_dur, slot_t0 + slot_dur), 3)
                out_lbl = f"[vm{slot_idx}]"
                v_parts.append(
                    f"{cur_stream}[v{s_idx}]overlay=0:0:enable='between(t,{slot_t0:.3f},{slot_t1:.3f})'{out_lbl}"
                )
                cur_stream = out_lbl

        v_parts.append(
            f"{cur_stream}eq=brightness=0.08:enable='between(t,{cover_hold:.2f},{cover_hold + 0.15:.2f})+between(t,{turn_t:.2f},{turn_t + 0.15:.2f})'[vbase]"
        )
        v_chain = ";".join(v_parts)

        if logo_in is not None:
            logo_enable = f":enable='gte(t,{cover_hold:.2f})'" if cover_hold > 0 else ""
            v_chain += (
                f";[{logo_in}:v]scale=96:-1,format=rgba,colorchannelmixer=aa=0.75[klogo];"
                f"[vbase][klogo]overlay=W-w-44:145{logo_enable}:shortest=1[vbrand]"
            )
            cur_v = "[vbrand]"
        else:
            cur_v = "[vbase]"

        # Render 0-4.5s hook_banner at y=170 (after cover_hold), then switch cleanly to series_header + series_badge pill
        # Top zone y=130..310 is reserved exclusively for this unified ffmpeg header + top-right K logo.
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
            with open(hb_txt, "w", encoding="utf-8") as f:
                f.write(hook_banner)
            esc_hb = hb_txt.replace("\\", "/").replace(":", "\\:")
            v_filters.append(
                f"drawtext={font_opt}textfile='{esc_hb}':expansion=none:"
                "fontsize=44:fontcolor=0xFFD54F:borderw=6:bordercolor=0x000000:"
                f"x=(w-text_w)/2:y=180:enable='between(t,{cover_hold:.2f},{cover_hold + 4.5:.2f})'"
            )
        if series_badge:
            with open(sb_txt, "w", encoding="utf-8") as f:
                f.write(series_badge)
            esc_sb = sb_txt.replace("\\", "/").replace(":", "\\:")
            v_filters.append(
                f"drawtext={font_opt}textfile='{esc_sb}':expansion=none:"
                "fontsize=24:fontcolor=0xFFFFFF:borderw=3:bordercolor=0x000000:"
                "box=1:boxcolor=0x00E5FF@0.30:boxborderw=10:"
                f"x=(w-text_w)/2:y=135:enable='gte(t,{cover_hold + 4.5:.2f})'"
            )
        if series_header:
            sh_clean = series_header if len(series_header) <= 34 else series_header[:31].rstrip() + "..."
            with open(sh_txt, "w", encoding="utf-8") as f:
                f.write(sh_clean)
            esc_sh = sh_txt.replace("\\", "/").replace(":", "\\:")
            sh_enable = f"gte(t,{cover_hold + 4.5:.2f})" if hook_banner else f"gte(t,{cover_hold:.2f})"
            v_filters.append(
                f"drawtext={font_opt}textfile='{esc_sh}':expansion=none:"
                "fontsize=32:fontcolor=0xFFFFFF:borderw=5:bordercolor=0x000000:"
                f"x=(w-text_w)/2:y=190:enable='{sh_enable}'"
            )

        # Music-only fallback card: crisp high-contrast #F8FAFC text on dark #10131F card below y=1360 (never over header)
        if not voice_info and synopsis:
            fb_card_txt = os.path.join(base_dir, f"tmp_{stem}_fbcard.txt")
            wrapped_syn = "\n".join(textwrap.wrap(sanitize_text(synopsis), width=36)[:4])
            with open(fb_card_txt, "w", encoding="utf-8") as f:
                f.write(wrapped_syn)
            esc_fb = fb_card_txt.replace("\\", "/").replace(":", "\\:")
            fb_enable = f":enable='gte(t,{cover_hold:.2f})'" if cover_hold > 0 else ""
            v_filters.append(
                f"drawbox=x=90:y=1400:w=900:h=240:color=0x10131F@0.92:t=fill{fb_enable}"
            )
            v_filters.append(
                f"drawbox=x=90:y=1400:w=900:h=240:color=0x00C8E6@0.65:t=3{fb_enable}"
            )
            v_filters.append(
                f"drawtext={reg_font_opt}textfile='{esc_fb}':expansion=none:"
                "fontsize=30:fontcolor=0xF8FAFC:line_spacing=12:"
                f"x=(w-text_w)/2:y=1435{fb_enable}"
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
        fade_out_st = max(0.5, round(total_dur - 1.2, 2))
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
                    f"afade=t=in:st=0:d=0.3,afade=t=out:st={fade_out_st}:d=1.2{dip_expr},"
                    f"loudnorm=I=-30:TP=-3:LRA=5,aformat=channel_layouts=stereo[bgmnorm];"
                    f"[{s_in}:a]aformat=channel_layouts=stereo,volume=0.13[sfxnorm];"
                    f"[vnorm][bgmnorm][sfxnorm]amix=inputs=3:duration=first:normalize=0,"
                    f"loudnorm=I=-14:TP=-1.0:LRA=3[a]"
                )
            else:
                a_chain = (
                    f"[{v_in}:a]{v_delay_filter}loudnorm=I=-14:TP=-1.5:LRA=3,apad=pad_dur=0.35,atrim=duration={total_dur},aformat=channel_layouts=stereo[vnorm];"
                    f"[{b_in}:a]atrim=start={start_sec}:duration={total_dur},asetpts=PTS-STARTPTS,"
                    f"afade=t=in:st=0:d=0.3,afade=t=out:st={fade_out_st}:d=1.2{dip_expr},"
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
                f"afade=t=in:st=0:d=0.4,afade=t=out:st={fade_out_st}:d=1.2,"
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

    cat_cap = TELEGRAM_DAILY_CAP.get(cat, 1)
    cat_count = sum(1 for r in records if r.get("category") == cat)
    if cat_count >= cat_cap:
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
    """Fetch 3 manga (mix of classic/popular and new/trending) not posted in the last 30 days."""
    if lock is None and history:
        lock = build_blocked_lock(history)
    day_of_year = datetime.now(timezone.utc).timetuple().tm_yday
    seen = set()
    combined = []

    sources = [
        ("POPULARITY_DESC", (day_of_year % 40) + 1),
        ("TRENDING_DESC", (day_of_year % 20) + 1),
        ("SCORE_DESC", (day_of_year % 30) + 1),
    ]

    for sort_by, start_page in sources:
        for offset in range(5):
            if len(combined) >= 3:
                break
            try:
                items = fetch_page(start_page + offset, 6, sort_by)
            except Exception as e:
                print(f"AniList fetch warning ({sort_by} p{start_page + offset}): {e}")
                continue
            random.shuffle(items)
            for item in items:
                mid = item["id"]
                if mid not in seen and not is_recently_posted(mid, history, media=item, lock=lock):
                    seen.add(mid)
                    combined.append(item)
                    if len(combined) >= 3:
                        break
        if len(combined) >= 3:
            break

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
    media(type: ANIME, countryOfOrigin: "JP", sort: $sort, isAdult: false) {
      id
      format
      status
      startDate { year month day }
      countryOfOrigin
      title { english romaji }
      synonyms
      description(asHtml: false)
      coverImage { extraLarge large }
      bannerImage
      genres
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
      format
      status
      popularity
      startDate { year month day }
      countryOfOrigin
      title { english romaji }
      synonyms
      description(asHtml: false)
      coverImage { extraLarge large }
      bannerImage
      genres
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
        if int(item.get("popularity") or 0) < min_pop:
            continue
        if not item.get("description"):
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

    for sort_by, start_page in sources:
        for offset in range(6):
            if len(chosen) >= count:
                break
            payload = json.dumps({
                "query": JP_ANIME_QUERY,
                "variables": {"page": start_page + offset, "perPage": 12, "sort": [sort_by]},
            }).encode("utf-8")
            req = urllib.request.Request(
                ANILIST_API,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "KomaVelt-RSS-Bot/1.0"},
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    items = json.loads(resp.read().decode("utf-8"))["data"]["Page"]["media"]
            except Exception as err:
                print(f"[JP-Shorts] AniList fetch warning ({sort_by}): {err}")
                continue
            random.shuffle(items)
            for item in items:
                if item.get("countryOfOrigin") != "JP":
                    continue
                mid = item.get("id")
                if mid and mid not in seen and not is_recently_posted(mid, history, media=item, lock=lock):
                    seen.add(mid)
                    chosen.append(item)
                    if len(chosen) >= count:
                        break
        if len(chosen) >= count:
            break
    return chosen


def prepare_daily_jp_anime_shorts(history):
    """Ensure strictly up to 2 JP anime Shorts (countryOfOrigin == JP) are queued per IST day."""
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
        score = m.get("averageScore") or 80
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
                build_fullbleed_cover(cover, cover_path)
                cover_ok = os.path.exists(cover_path) and os.path.getsize(cover_path) > 0
                if not reel_ok:
                    build_graphic(cover, title, genres, score, 1080, 1920, tmp_s1, media_label="ANIME")
                    build_reel_slide2(cover, title, short_desc, tmp_s2, media_label="ANIME")
                    extra_crop_paths = generate_multicrop_cards(
                        pool_imgs,
                        REELS_DIR,
                        prefix=f"tmp_jp_{m['id']}",
                        media_label="ANIME",
                        target_count=5,
                    )
                    create_reel_video(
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
                    )
                    reel_ok = True
            except Exception as err:
                print(f"[JP-Shorts] Reel generation error for {title}: {err}")
            finally:
                for tmp_f in [tmp_s1, tmp_s2, *extra_crop_paths]:
                    if os.path.exists(tmp_f):
                        os.remove(tmp_f)

        if not reel_ok:
            continue
        keep_paths.add(os.path.abspath(reel_path))
        if cover_ok:
            keep_covers.add(os.path.abspath(cover_path))
        history[str(m["id"])] = today_ist
        is_movie = m.get("format") == "MOVIE"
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
            "genres": genres,
            "score": score,
            "synopsis": short_desc,
            "amazon_url": "https://www.amazon.in/s?k=manga+box+set&tag=aniguide-21",
            "watch_url": f"{SITE_URL}?anime={m['id']}&utm_source=social&utm_medium=daily_jp_anime",
            "hashtags": "#anime #AnimeMovie #manga #komavelt #shorts" if is_movie else "#anime #manga #komavelt #shorts",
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
        if not manga_list:
            manga_list = fetch_manga({})
        build_rss(manga_list, history)
        generate_sitemap()

        # Prepare strictly 2 JP anime Shorts (countryOfOrigin == JP) per IST day
        prepare_daily_jp_anime_shorts(history)

        # Auto-rotate daily Donghua campaigns, generate strictly 1 CN Donghua Short & post to Telegram
        from dynamic_donghua import update_daily_donghua
        update_daily_donghua(post_to_telegram)

        from short_voice_engine import log_quota_summary
        log_quota_summary()
