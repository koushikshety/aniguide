from datetime import datetime, timezone
import glob
import html
import io
import json
import os
import re
import urllib.request

try:
    from PIL import Image
except ImportError:
    Image = None

from generate_rss import (
    RAW_BASE,
    REELS_DIR,
    build_graphic,
    build_reel_slide2,
    clean_hook_sentence,
    create_reel_video,
    load_history,
    sanitize_text,
    save_history,
)

ANILIST_API = "https://graphql.anilist.co"
SITE_URL = "https://aniguide.aniguide-hub.workers.dev/"
WATCH_URL = f"{SITE_URL}donghua-manhua.html"
AMAZON_AFFILIATE_URL = "https://www.amazon.in/s?k=manga+box+set&tag=aniguide-21"
DONGHUA_HASHTAGS = "#donghua #manhua #anime #komavelt #shorts"
DONGHUA_HISTORY_KEY = "_donghua_posts"

DONGHUA_QUERY = """
query ($page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    media(type: ANIME, countryOfOrigin: "CN", sort: POPULARITY_DESC, isAdult: false) {
      id
      title { english romaji }
      genres
      averageScore
      description(asHtml: false)
      coverImage { extraLarge large }
    }
  }
}
"""


def _cover_url(item):
    cov = item.get("coverImage") or {}
    return cov.get("extraLarge") or cov.get("large") or ""


def _select_daily_donghua(items, donghua_history, today_iso):
    """Pick today's featured Donghua item deterministically, keeping same item on re-runs."""
    existing = donghua_history.get(today_iso)
    if isinstance(existing, dict) and existing.get("id"):
        for m in items:
            if m.get("id") == existing["id"]:
                return m

    recent_ids = {
        v.get("id") for v in donghua_history.values()
        if isinstance(v, dict) and v.get("id")
    }
    with_cover = [m for m in items if _cover_url(m)] or items
    fresh = [m for m in with_cover if m.get("id") not in recent_ids]
    pool = fresh or with_cover
    return max(pool, key=lambda x: x.get("averageScore") or 0)


def _cleanup_old_donghua_reels(keep_path):
    """Remove previous days' generated Donghua MP4s so GitHub Pages stays clean and uncached."""
    for old_path in glob.glob(os.path.join(REELS_DIR, "donghua_*.mp4")):
        if os.path.abspath(old_path) != os.path.abspath(keep_path):
            try:
                os.remove(old_path)
            except OSError as err:
                print(f"[Donghua] Failed removing old reel {old_path}: {err}")


def _generate_donghua_reel(item, reel_path):
    """Build the 2-slide 1080x1920 MP4 reel for today's featured Donghua item."""
    if os.path.exists(reel_path) and os.path.getsize(reel_path) > 0:
        print(f"[Donghua] Reusing existing reel: {reel_path}")
        return True

    img_url = _cover_url(item)
    if not img_url:
        print("[Donghua] No cover image available for reel generation.")
        return False

    os.makedirs(REELS_DIR, exist_ok=True)
    title = sanitize_text((item.get("title") or {}).get("english") or (item.get("title") or {}).get("romaji") or "Top Donghua")
    genres = sanitize_text(", ".join((item.get("genres") or ["Action", "Fantasy"])[:3]))
    score = item.get("averageScore") or 80
    short_desc = clean_hook_sentence(item.get("description") or "", max_chars=155)

    tmp_s1 = os.path.join(REELS_DIR, f"tmp_donghua_{item['id']}_1.jpg")
    tmp_s2 = os.path.join(REELS_DIR, f"tmp_donghua_{item['id']}_2.jpg")
    try:
        req = urllib.request.Request(img_url, headers={"User-Agent": "KomaVelt-RSS-Bot/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            cover = Image.open(io.BytesIO(resp.read())).convert("RGB")
        build_graphic(cover, title, genres, score, 1080, 1920, tmp_s1, media_label="DONGHUA")
        build_reel_slide2(cover, title, short_desc, tmp_s2, media_label="DONGHUA")
        create_reel_video(tmp_s1, tmp_s2, reel_path)
        _cleanup_old_donghua_reels(reel_path)
        print(f"[Donghua] Generated reel: {reel_path}")
        return True
    except Exception as err:
        print(f"[Donghua] Reel generation error for {title}: {err}")
        return False
    finally:
        for tmp_f in (tmp_s1, tmp_s2):
            if os.path.exists(tmp_f):
                os.remove(tmp_f)


def update_daily_donghua(post_to_telegram_fn=None):
    now_utc = datetime.now(timezone.utc)
    day_num = now_utc.timetuple().tm_yday
    today_iso = now_utc.strftime("%Y-%m-%d")
    date_tag = now_utc.strftime("%Y%m%d")

    page = ((day_num * 2) % 25) + 1  # Rotates through top 50+ famous Donghua daily
    payload = json.dumps({"query": DONGHUA_QUERY, "variables": {"page": page, "perPage": 2}}).encode("utf-8")
    req = urllib.request.Request(
        ANILIST_API,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "KomaVeltBot/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            items = json.loads(resp.read().decode("utf-8"))["data"]["Page"]["media"]
    except Exception as e:
        print("Dynamic Donghua fetch error:", e)
        return None

    if not items:
        print("Dynamic Donghua fetch returned 0 items.")
        return None

    # Load existing campaigns.json and keep static non-dynamic entries
    camp_path = "ads/campaigns.json"
    campaigns = []
    if os.path.exists(camp_path):
        with open(camp_path, "r", encoding="utf-8") as f:
            campaigns = [c for c in json.load(f) if not c.get("dynamicDaily")]

    history = load_history()
    donghua_history = history.setdefault(DONGHUA_HISTORY_KEY, {})
    if not isinstance(donghua_history, dict):
        donghua_history = {}
        history[DONGHUA_HISTORY_KEY] = donghua_history

    existing_entry = donghua_history.get(today_iso) if isinstance(donghua_history.get(today_iso), dict) else {}
    tg_already_posted = bool(existing_entry.get("telegram"))

    featured = _select_daily_donghua(items, donghua_history, today_iso)
    featured_meta = None
    tg_posted_any = False

    for m in items:
        title = sanitize_text(m["title"].get("english") or m["title"].get("romaji") or "Top Donghua")
        genres = sanitize_text(", ".join((m.get("genres") or ["Action", "Fantasy"])[:3]))
        score = m.get("averageScore") or 80
        raw_desc = re.sub(r"<[^>]+>", "", m.get("description") or "")
        clean_desc = html.unescape(raw_desc).strip()
        short_desc = clean_hook_sentence(clean_desc, max_chars=155)
        target = f"{WATCH_URL}?utm_source=social&utm_medium=daily_donghua"

        campaigns.insert(0, {
            "dynamicDaily": True,
            "title": f"{title} ({score}% Rated) — Today's Donghua Pick",
            "channel": "Reels / YouTube Shorts / Telegram",
            "keyword": "DONGHUA",
            "hookHeadline": f"Stop sleeping on {title} 🔥 ({genres})",
            "hookBody": f"{short_desc}\n\nComment DONGHUA for the watch guide & Follow for more! 🔔",
            "dmReply": f"Watch & explore {title} + 5,000+ Donghua here 👉 {target}\n\nJoin @KomaVeltDeals on Telegram for daily drops!",
            "pinterestTitle": f"{title} — Must-Watch Chinese Anime (Donghua) Guide",
            "pinterestDesc": f"{short_desc} Follow KomaVelt for daily anime, donghua & manga deals!",
            "amazonUrl": AMAZON_AFFILIATE_URL,
            "targetUrl": target,
        })

        if m.get("id") == featured.get("id"):
            reel_filename = f"donghua_{m['id']}_{date_tag}.mp4"
            reel_path = f"{REELS_DIR}/{reel_filename}"
            reel_ok = _generate_donghua_reel(m, reel_path)
            featured_meta = {
                "id": m["id"],
                "date": today_iso,
                "title": title,
                "genres": genres,
                "score": score,
                "synopsis": short_desc,
                "amazon_url": AMAZON_AFFILIATE_URL,
                "watch_url": WATCH_URL,
                "hashtags": DONGHUA_HASHTAGS,
                "reel_file": reel_path if reel_ok else "",
                "reel_url": f"{RAW_BASE}{REELS_DIR}/{reel_filename}" if reel_ok else "",
                "telegram": tg_already_posted,
                "instagram": bool(existing_entry.get("instagram")),
                "instagram_id": existing_entry.get("instagram_id", ""),
                "youtube": bool(existing_entry.get("youtube")),
                "youtube_id": existing_entry.get("youtube_id", ""),
            }

        # Post today's dynamic Donghua to Telegram if not already posted today
        if post_to_telegram_fn and not tg_already_posted:
            img_url = _cover_url(m)
            if img_url:
                tmp_img = f"/tmp/donghua_{m['id']}.jpg"
                try:
                    req_img = urllib.request.Request(img_url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req_img, timeout=20) as r, open(tmp_img, "wb") as out_f:
                        out_f.write(r.read())
                    tg_link = f"{WATCH_URL}?utm_source=telegram&utm_medium=channel"
                    if post_to_telegram_fn(tmp_img, f"{title} (Donghua)", genres, short_desc, tg_link):
                        tg_posted_any = True
                except Exception as e:
                    print("Donghua TG post error:", e)
                finally:
                    if os.path.exists(tmp_img):
                        os.remove(tmp_img)

    if tg_already_posted:
        print(f"[Telegram] Donghua already posted for {today_iso}, skipping duplicate.")
    elif featured_meta and tg_posted_any:
        featured_meta["telegram"] = True

    if featured_meta:
        donghua_history[today_iso] = featured_meta
        save_history(history)

    with open(camp_path, "w", encoding="utf-8") as f:
        json.dump(campaigns, f, indent=2, ensure_ascii=False)
    print(f"Updated {camp_path} with {len(items)} dynamic Donghua for day {day_num}")
    return featured_meta
