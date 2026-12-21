#!/usr/bin/env python3
"""Social publishing module for KomaVelt daily Donghua reels (YouTube Shorts & Instagram Reels)."""
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")
SHORTS_HISTORY_KEY = "_shorts_posts"
SHORTS_DAILY_QUOTA = {"jp_anime": 2, "cn_donghua": 1}

SITE_URL = "https://aniguide.aniguide-hub.workers.dev/"
DONGHUA_HUB_URL = f"{SITE_URL}donghua-manhua.html"
RAW_BASE = "https://koushikshety.github.io/aniguide/"
TELEGRAM_CHAT_ID = "@KomaVeltDeals"
TELEGRAM_URL = "https://t.me/KomaVeltDeals"
INSTAGRAM_HANDLE = "@komavelt_manga_hub"
INSTAGRAM_URL = "https://www.instagram.com/komavelt_manga_hub/"
YOUTUBE_HANDLE = "@KomaVeltMangaHub"
DEFAULT_HASHTAGS = "#donghua #manhua #anime #komavelt #shorts"
GRAPH_API_VERSION = "v21.0"
HISTORY_FILE = "posted_history.json"
DONGHUA_HISTORY_KEY = "_donghua_posts"


def load_posted_history(history_file=HISTORY_FILE):
    """Load posted_history.json safely as a dictionary."""
    if not os.path.exists(history_file):
        return {}
    try:
        with open(history_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as err:
        print(f"[History] Failed to read {history_file}: {err}")
        return {}


def save_posted_history(history, history_file=HISTORY_FILE):
    """Persist posted_history.json without disturbing existing manga entries."""
    with open(history_file, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)


def build_youtube_title(title, category="cn_donghua"):
    """Build a front-loaded SEO YouTube Shorts title <= 60 chars that always includes #Shorts."""
    clean = re.sub(r"\s+", " ", (title or ("Top Anime" if category == "jp_anime" else "Top Donghua"))).strip()
    suffix = " — Anime Watch Guide #Shorts" if category == "jp_anime" else " — Donghua Watch Guide #Shorts"
    if len(clean) + len(suffix) <= 60:
        return clean + suffix
    short_suffix = " #Shorts"
    max_len = 60 - len(short_suffix)
    if len(clean) > max_len:
        clean = clean[: max_len - 3].rstrip() + "..."
    return clean + short_suffix


def build_youtube_description(item):
    """Build YouTube Shorts description reusing exact metadata, links, and hashtags."""
    category = item.get("category") or "cn_donghua"
    is_jp = category == "jp_anime"
    title = (item.get("title") or ("Top Anime" if is_jp else "Top Donghua")).strip()
    genres = (item.get("genres") or "").strip()
    synopsis = (item.get("synopsis") or "").strip()
    watch_url = (item.get("watch_url") or (SITE_URL if is_jp else DONGHUA_HUB_URL)).strip()
    amazon_url = (item.get("amazon_url") or "https://www.amazon.in/s?k=manga+box+set&tag=aniguide-21").strip()
    default_tags = "#anime #manga #komavelt #shorts" if is_jp else DEFAULT_HASHTAGS
    hashtags = (item.get("hashtags") or default_tags).strip()

    label = "Must-Watch Anime!" if is_jp else "Must-Watch Donghua!"
    header = f"{title} ({genres}) — {label}" if genres else f"{title} — {label}"
    lines = [header]
    if synopsis:
        lines.extend(["", synopsis])
    lines.extend([
        "",
        f"{'Anime & Manga Hub' if is_jp else 'Donghua & Manhua Watch Hub'}: {watch_url}",
        f"Manga & Box Set Deals (Amazon India): {amazon_url}",
        f"Telegram Deals ({TELEGRAM_CHAT_ID}): {TELEGRAM_URL}",
        f"Instagram ({INSTAGRAM_HANDLE}): {INSTAGRAM_URL}",
        "",
        "As an Amazon Associate I earn from qualifying purchases.",
        "",
        f"#Shorts {hashtags}",
    ])
    return "\n".join(lines)[:4900]


def build_youtube_tags(item):
    """Build up to 8 clean YouTube tags from genres and core keywords."""
    is_jp = (item.get("category") or "cn_donghua") == "jp_anime"
    base = ["anime", "manga", "komavelt", "shorts"] if is_jp else ["donghua", "manhua", "anime", "komavelt", "shorts"]
    raw_genres = [g.strip().lower() for g in str(item.get("genres") or "").split(",") if g.strip()]
    seen, tags = set(), []
    for tag in base + raw_genres:
        clean = re.sub(r"[^a-zA-Z0-9 ]", "", tag).strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            tags.append(clean[:30])
    return tags[:8]


def build_instagram_caption(item):
    """Build Instagram Reels caption reusing exact metadata, links, and hashtags."""
    is_jp = (item.get("category") or "cn_donghua") == "jp_anime"
    title = (item.get("title") or ("Top Anime" if is_jp else "Top Donghua")).strip()
    genres = (item.get("genres") or "").strip()
    synopsis = (item.get("synopsis") or "").strip()
    watch_url = (item.get("watch_url") or (SITE_URL if is_jp else DONGHUA_HUB_URL)).strip()
    default_tags = "#anime #manga #komavelt #shorts" if is_jp else DEFAULT_HASHTAGS
    hashtags = (item.get("hashtags") or default_tags).strip()

    header = f"🔥 Stop sleeping on {title} ({genres})!" if genres else f"🔥 Stop sleeping on {title}!"
    parts = [header]
    if synopsis:
        parts.extend(["", synopsis])
    if is_jp:
        parts.extend([
            "",
            "💬 Comment ANIME for the watch guide & check the link in bio!",
            f"🎌 Anime & Manga Watch Hub: {watch_url}",
            f"📢 Telegram ({TELEGRAM_CHAT_ID}): {TELEGRAM_URL}",
            f"📸 Follow {INSTAGRAM_HANDLE} for daily anime, donghua & manga picks!",
            "",
            hashtags,
        ])
    else:
        parts.extend([
            "",
            "💬 Comment DONGHUA for the watch guide & check the link in bio!",
            f"🐉 5,000+ Donghua & Manhua Hub: {watch_url}",
            f"📢 Telegram ({TELEGRAM_CHAT_ID}): {TELEGRAM_URL}",
            f"📸 Follow {INSTAGRAM_HANDLE} for daily anime, donghua & manga picks!",
            "",
            hashtags,
        ])
    return "\n".join(parts)[:2100]


def upload_to_youtube(video_path, item):
    """Upload the daily Donghua reel to YouTube Shorts as public."""
    client_id = os.getenv("YT_CLIENT_ID", "").strip()
    client_secret = os.getenv("YT_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("YT_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        print("[YouTube] Skipped (missing YT_CLIENT_ID / YT_CLIENT_SECRET / YT_REFRESH_TOKEN).")
        return None
    if not video_path or not os.path.exists(video_path):
        raise FileNotFoundError(f"Video file not found for YouTube upload: {video_path}")

    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials(
        None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    yt = build("youtube", "v3", credentials=creds)

    yt_title = build_youtube_title(item.get("title"), category=item.get("category") or "cn_donghua")
    body = {
        "snippet": {
            "title": yt_title,
            "description": build_youtube_description(item),
            "tags": build_youtube_tags(item),
            "categoryId": "24",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }
    req = yt.videos().insert(
        part="snippet,status",
        body=body,
        media_body=MediaFileUpload(video_path, mimetype="video/mp4", resumable=True),
    )
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    vid = resp["id"]
    print(f"[YouTube] Uploaded public Short ({YOUTUBE_HANDLE}): https://youtu.be/{vid} | Title: {yt_title}")
    return vid


def wait_for_public_video(video_url, max_attempts=30, interval_sec=10):
    """Poll the GitHub Pages .mp4 URL until it returns HTTP 200 so Meta never throws a 400 URL-fetch error."""
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.head(video_url, allow_redirects=True, timeout=15)
            if resp.status_code == 405:
                resp = requests.get(
                    video_url,
                    headers={"Range": "bytes=0-1023"},
                    allow_redirects=True,
                    stream=True,
                    timeout=20,
                )
            ctype = (resp.headers.get("Content-Type") or "").lower()
            clen = int(resp.headers.get("Content-Length") or 0)
            if resp.status_code == 200 and "text/html" not in ctype and (clen > 0 or resp.request.method == "GET"):
                print(f"[Instagram] GitHub Pages URL ready (HTTP 200) on attempt {attempt}/{max_attempts}: {video_url}")
                time.sleep(5)  # Brief CDN edge propagation buffer before Meta fetches the URL
                return True
            print(
                f"[Instagram] Waiting for GitHub Pages URL (attempt {attempt}/{max_attempts}): "
                f"HTTP {resp.status_code} (type={ctype or 'unknown'})"
            )
        except requests.RequestException as err:
            print(f"[Instagram] URL poll error (attempt {attempt}/{max_attempts}): {err}")
        if attempt < max_attempts:
            time.sleep(interval_sec)
    raise RuntimeError(f"GitHub Pages video URL did not return HTTP 200 after {max_attempts} attempts: {video_url}")


def upload_to_instagram(video_url, item):
    """Create, poll, and publish an Instagram Reel via Meta Graph API using the public GitHub Pages URL."""
    token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    uid = os.getenv("IG_USER_ID", "").strip()
    if not (token and uid):
        print("[Instagram] Skipped (missing IG_ACCESS_TOKEN / IG_USER_ID).")
        return None
    if not video_url:
        raise ValueError("Missing public video_url for Instagram Reel upload.")

    wait_for_public_video(video_url)

    caption = build_instagram_caption(item)
    container_resp = None
    for attempt in range(1, 4):
        r = requests.post(
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/{uid}/media",
            timeout=60,
            data={
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "share_to_feed": "true",
                "access_token": token,
            },
        )
        if r.ok:
            container_resp = r.json()
            break
        print(f"[Instagram] Container creation attempt {attempt}/3 failed: HTTP {r.status_code} {r.text[:300]}")
        if attempt < 3:
            time.sleep(10)
    else:
        r.raise_for_status()

    cid = container_resp["id"]
    print(f"[Instagram] Container created ({cid}), polling processing status...")
    time.sleep(5)

    last_status = {}
    for attempt in range(1, 37):
        st_resp = requests.get(
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/{cid}",
            timeout=30,
            params={"fields": "status_code,status", "access_token": token},
        )
        st_resp.raise_for_status()
        last_status = st_resp.json()
        code = last_status.get("status_code")
        if code == "FINISHED":
            print(f"[Instagram] Container {cid} finished processing on poll {attempt}/36.")
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram processing error: {last_status}")
        time.sleep(10)
    else:
        raise RuntimeError(f"Instagram processing timed out: {last_status}")

    pub_resp = None
    for attempt in range(1, 4):
        pub = requests.post(
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/{uid}/media_publish",
            timeout=60,
            data={"creation_id": cid, "access_token": token},
        )
        if pub.ok:
            pub_resp = pub.json()
            break
        print(f"[Instagram] Publish attempt {attempt}/3 failed: HTTP {pub.status_code} {pub.text[:300]}")
        if attempt < 3:
            time.sleep(5)
    else:
        pub.raise_for_status()

    media_id = pub_resp.get("id")
    print(f"[Instagram] Published Reel ({INSTAGRAM_HANDLE}): {pub_resp}")
    return media_id


def verify_reel_visuals(video_path, title=""):
    """Sample 2 frames from the rendered reel and verify via gemini-3.5-flash-lite Vision.

    Checks for: (1) corrupted/blank frames, (2) goofy/off-topic 3D cartoon stock characters,
    and (3) overlapping unreadable text. Gracefully returns True if no GEMINI_API_KEY is set.
    """
    keys = [
        os.getenv("GEMINI_API_KEY", "").strip(),
        os.getenv("GEMINI_API_KEY_2", "").strip(),
    ]
    keys = [k for k in keys if k]
    if not keys:
        print(f"[VisualQA] Skipped for '{title}' (no GEMINI_API_KEY set).")
        return True
    if not video_path or not os.path.exists(video_path):
        print(f"[VisualQA] Missing local video '{video_path}' for '{title}'; skipping local QA.")
        return True

    dur = 12.0
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", video_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            dur = max(4.0, float(probe.stdout.strip()))
    except Exception:
        pass

    timestamps = [0.2, round(dur * 0.5, 2), max(0.3, round(dur - 0.4, 2))]
    with tempfile.TemporaryDirectory(prefix="aniguide_qa_") as tmpdir:
        frame_bytes = []
        for idx, ts in enumerate(timestamps, start=1):
            out_jpg = os.path.join(tmpdir, f"frame_{idx}.jpg")
            res = subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", str(ts), "-i", video_path,
                    "-vframes", "1", "-q:v", "3", out_jpg,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if res.returncode == 0 and os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0:
                with open(out_jpg, "rb") as f:
                    frame_bytes.append(f.read())

        if not frame_bytes:
            print(f"[VisualQA] Could not extract frames from '{video_path}'; allowing publish.")
            return True

        try:
            from google import genai
            from google.genai import types
        except ImportError:
            print("[VisualQA] google-genai not installed; skipping Vision QA.")
            return True

        prompt = (
            f"Inspect Frame 1, mid frame, and end frame from an anime/donghua vertical Short for '{title}'. "
            "REJECT (return pass=false) if ANY of the following appear:\n"
            "1. Overlapping or colliding header text (e.g. two titles or pills stacked/merged together).\n"
            "2. Low-contrast white-on-white or unreadable text boxes.\n"
            "3. Baked-in rival platform handles or icons (e.g. 'IG:', Instagram camera icon, TikTok icon).\n"
            "4. Goofy/cartoon/dancing stock art instead of official anime/donghua artwork.\n"
            "5. Solid black, corrupted, or blank frames, or overlap between 1-word captions, top header/series badge, top-right K logo, and drifting @KomaVeltMangaHub watermark.\n"
            'Return ONLY valid JSON: {"pass": true/false, "reason": "short summary"}'
        )
        contents = [prompt] + [
            types.Part.from_bytes(data=fb, mime_type="image/jpeg") for fb in frame_bytes
        ]

        for key in keys:
            try:
                client = genai.Client(
                    api_key=key,
                    http_options=types.HttpOptions(timeout=45000),
                )
                resp = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                verdict = json.loads(resp.text or "{}")
                passed = bool(verdict.get("pass", True))
                reason = verdict.get("reason", "")
                print(f"[VisualQA] '{title}' -> pass={passed} ({reason})")
                return passed
            except Exception as err:
                print(f"[VisualQA] Vision check warning for '{title}': {err}")
                continue
    return True


def publish_daily_donghua(history_file=HISTORY_FILE, date_iso=None):
    """Publish today's IST Shorts strictly enforcing 2 jp_anime + 1 cn_donghua quota."""
    today_ist = date_iso or datetime.now(IST).strftime("%Y-%m-%d")
    history = load_posted_history(history_file)

    shorts_map = history.setdefault(SHORTS_HISTORY_KEY, {})
    if not isinstance(shorts_map, dict):
        shorts_map = {}
        history[SHORTS_HISTORY_KEY] = shorts_map
    entries = shorts_map.get(today_ist)
    if not isinstance(entries, list):
        entries = []
        shorts_map[today_ist] = entries

    # Backwards-compatibility: merge any CN entries from _donghua_posts[today_ist]
    donghua_posts = history.get(DONGHUA_HISTORY_KEY) or {}
    raw_cn = donghua_posts.get(today_ist) if isinstance(donghua_posts, dict) else None
    cn_fallback = [raw_cn] if isinstance(raw_cn, dict) else (raw_cn if isinstance(raw_cn, list) else [])
    seen_keys = {(e.get("category") or "cn_donghua", e.get("id")) for e in entries if isinstance(e, dict)}
    for cn_item in cn_fallback:
        if isinstance(cn_item, dict):
            cn_item.setdefault("category", "cn_donghua")
            cn_item.setdefault("date_ist", today_ist)
            if ("cn_donghua", cn_item.get("id")) not in seen_keys:
                entries.append(cn_item)
                seen_keys.add(("cn_donghua", cn_item.get("id")))

    if not entries:
        print(f"[Social] No Shorts queued for {today_ist} IST in posted_history.json. Nothing to publish.")
        return

    published_counts = {"jp_anime": 0, "cn_donghua": 0}
    for e in entries:
        if isinstance(e, dict) and (e.get("youtube") or e.get("instagram")):
            cat = e.get("category") or "cn_donghua"
            if cat in published_counts:
                published_counts[cat] += 1

    total = len(entries)
    print(f"[Social] {today_ist} IST: {total} queued Short(s). Already published: {published_counts}")

    # Shared 30-day YouTube upload check (catches Autovideo uploads without cross-repo PAT)
    yt_lock_titles = []
    try:
        from generate_rss import fetch_youtube_recent_uploads, normalize_title
        yt_lock_titles = [normalize_title(t) for t in fetch_youtube_recent_uploads(days=30, max_items=150)]
        yt_lock_titles = [t for t in yt_lock_titles if t]
    except Exception as err:
        print(f"[DupLock] social_publisher YouTube lock skipped (fail-open): {err}")

    def _matches_yt_lock(entry_obj):
        if not yt_lock_titles:
            return False
        try:
            from generate_rss import normalize_title
        except Exception:
            return False
        aliases = [normalize_title(entry_obj.get("title"))]
        for ct in entry_obj.get("canonical_titles") or []:
            aliases.append(normalize_title(ct))
        for alias in [a for a in aliases if a]:
            if alias in yt_lock_titles:
                return True
            if len(alias) >= 5:
                pat = re.compile(rf"\b{re.escape(alias)}\b")
                if any(pat.search(yt_t) for yt_t in yt_lock_titles):
                    return True
        return False

    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            continue
        cat = entry.get("category") or "cn_donghua"
        if cat not in SHORTS_DAILY_QUOTA:
            continue
        entry.setdefault("category", cat)
        entry.setdefault("date_ist", today_ist)
        title = entry.get("title", "Unknown")
        reel_file = entry.get("reel_file", "")
        reel_url = entry.get("reel_url", "")
        already_started = bool(entry.get("youtube") or entry.get("instagram"))
        if not already_started and published_counts[cat] >= SHORTS_DAILY_QUOTA[cat]:
            print(f"[Social] ({idx}/{total}) Skipping '{title}' [{cat}]: {today_ist} IST quota ({SHORTS_DAILY_QUOTA[cat]}) reached.")
            continue
        if not already_started and _matches_yt_lock(entry):
            print(f"[Social] ({idx}/{total}) Skipping '{title}' [{cat}]: matched 30-day YouTube upload lock.")
            continue

        print(f"[Social] ({idx}/{total}) Processing [{cat}] '{title}' (id={entry.get('id')}, reel={reel_file})")

        if not (entry.get("youtube") and entry.get("instagram")):
            if not verify_reel_visuals(reel_file, title=title):
                print(f"[Social] ({idx}/{total}) VisualQA rejected '{title}'; skipping YouTube/Instagram upload.")
                continue

        if entry.get("youtube"):
            print(f"[YouTube] ({idx}/{total}) Already posted '{title}' for {entry.get('date_ist', today_ist)} (id={entry.get('youtube_id')}), skipping.")
        else:
            try:
                yt_id = upload_to_youtube(reel_file, entry)
                if yt_id:
                    entry["youtube"] = True
                    entry["youtube_id"] = yt_id
                    if not already_started:
                        published_counts[cat] += 1
                        already_started = True
                    save_posted_history(history, history_file)
            except Exception as err:
                print(f"[YouTube] ({idx}/{total}) Upload failed for '{title}' (continuing): {err}")

        if entry.get("instagram"):
            print(f"[Instagram] ({idx}/{total}) Already posted '{title}' for {entry.get('date_ist', today_ist)} (id={entry.get('instagram_id')}), skipping.")
        else:
            try:
                ig_id = upload_to_instagram(reel_url, entry)
                if ig_id:
                    entry["instagram"] = True
                    entry["instagram_id"] = ig_id
                    if not already_started:
                        published_counts[cat] += 1
                        already_started = True
                    save_posted_history(history, history_file)
            except Exception as err:
                print(f"[Instagram] ({idx}/{total}) Upload failed for '{title}' (continuing): {err}")


if __name__ == "__main__":
    publish_daily_donghua()
