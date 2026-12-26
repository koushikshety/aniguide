from datetime import datetime, timezone
from zoneinfo import ZoneInfo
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
    IST,
    RAW_BASE,
    REELS_DIR,
    SHORTS_DAILY_QUOTA,
    SHORTS_HISTORY_KEY,
    build_blocked_lock,
    build_fullbleed_cover,
    build_graphic,
    build_reel_slide2,
    can_post_to_telegram,
    clean_hook_sentence,
    compute_days_since_release,
    create_reel_video,
    extract_canonical_titles,
    fetch_new_releasing_movies,
    format_movie_release_date,
    generate_multicrop_cards,
    is_queued_entry_blocked,
    is_recently_posted,
    is_upcoming_movie,
    load_history,
    pick_english_friendly_title,
    record_telegram_post,
    sanitize_text,
    save_history,
    select_best_cover_image,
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
      format
      status
      popularity
      startDate { year month day }
      countryOfOrigin
      title { english romaji }
      synonyms
      genres
      averageScore
      description(asHtml: false)
      coverImage { extraLarge large }
      bannerImage
    }
  }
}
"""


def _cover_url(item):
    cov = item.get("coverImage") or {}
    return cov.get("extraLarge") or cov.get("large") or ""


def _cleanup_old_donghua_reels(keep_paths, keep_cover_paths=None):
    """Remove previous days' generated Donghua MP4s and covers while keeping all of today's files."""
    keep_abs = {os.path.abspath(p) for p in keep_paths if p}
    keep_cov_abs = {os.path.abspath(p) for p in (keep_cover_paths or []) if p}
    for old_path in glob.glob(os.path.join(REELS_DIR, "donghua_*.mp4")):
        if os.path.abspath(old_path) not in keep_abs:
            try:
                os.remove(old_path)
            except OSError as err:
                print(f"[Donghua] Failed removing old reel {old_path}: {err}")
    for old_cov in glob.glob(os.path.join(REELS_DIR, "donghua_*_cover.jpg")):
        if os.path.abspath(old_cov) not in keep_cov_abs:
            try:
                os.remove(old_cov)
            except OSError as err:
                print(f"[Donghua] Failed removing old cover {old_cov}: {err}")


def _generate_donghua_reel(item, reel_path, history=None, cover_path=None):
    """Build the 1080x1920 30fps MP4 reel and full-bleed cover for a daily Donghua item."""
    reel_exists = os.path.exists(reel_path) and os.path.getsize(reel_path) > 0
    cover_exists = bool(cover_path and os.path.exists(cover_path) and os.path.getsize(cover_path) > 0)
    if reel_exists and (not cover_path or cover_exists):
        print(f"[Donghua] Reusing existing reel: {reel_path}")
        return True

    cov_obj = item.get("coverImage") or {}
    candidate_urls = [
        u.strip()
        for u in (cov_obj.get("extraLarge"), cov_obj.get("large"), item.get("bannerImage"))
        if u and str(u).strip()
    ]
    if not candidate_urls:
        print("[Donghua] No cover image available for reel generation.")
        return False

    os.makedirs(REELS_DIR, exist_ok=True)
    title = sanitize_text(pick_english_friendly_title(item, fallback="Top Donghua"))
    genres = sanitize_text(", ".join((item.get("genres") or ["Action", "Fantasy"])[:3]))
    score = item.get("averageScore") or 80
    short_desc = clean_hook_sentence(item.get("description") or "", max_chars=155)

    tmp_s1 = os.path.join(REELS_DIR, f"tmp_donghua_{item['id']}_1.jpg")
    tmp_s2 = os.path.join(REELS_DIR, f"tmp_donghua_{item['id']}_2.jpg")
    extra_crop_paths = []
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
            print(f"[Donghua] Failed downloading official artwork for {title}.")
            return False

        cover = select_best_cover_image(pool_imgs, prefer_portrait=True) or pool_imgs[0]
        if cover_path and not cover_exists:
            build_fullbleed_cover(cover, cover_path)
            cover_exists = os.path.exists(cover_path) and os.path.getsize(cover_path) > 0

        if reel_exists:
            print(f"[Donghua] Reusing existing reel (generated missing cover): {reel_path}")
            return True

        build_graphic(cover, title, genres, score, 1080, 1920, tmp_s1, media_label="DONGHUA")
        build_reel_slide2(cover, title, short_desc, tmp_s2, media_label="DONGHUA")
        extra_crop_paths = generate_multicrop_cards(
            pool_imgs,
            REELS_DIR,
            prefix=f"tmp_donghua_{item['id']}",
            media_label="DONGHUA",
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
            media_label="DONGHUA",
            history=history,
            is_movie=(item.get("format") == "MOVIE"),
            release_date=format_movie_release_date(item) if (item.get("format") == "MOVIE") else "",
            is_upcoming=is_upcoming_movie(item) if (item.get("format") == "MOVIE") else False,
            days_since_release=compute_days_since_release(item) if (item.get("format") == "MOVIE") else None,
            extra_slides=extra_crop_paths,
            cover_frame_path=cover_path if cover_exists else None,
        )
        print(f"[Donghua] Generated reel: {reel_path}")
        return True
    except Exception as err:
        print(f"[Donghua] Reel generation error for {title}: {err}")
        return False
    finally:
        for tmp_f in [tmp_s1, tmp_s2, *extra_crop_paths]:
            if os.path.exists(tmp_f):
                os.remove(tmp_f)


def update_daily_donghua(post_to_telegram_fn=None):
    now_ist = datetime.now(IST)
    day_num = now_ist.timetuple().tm_yday
    today_iso = now_ist.strftime("%Y-%m-%d")
    date_tag = now_ist.strftime("%Y%m%d")

    history = load_history()
    donghua_history = history.setdefault(DONGHUA_HISTORY_KEY, {})
    if not isinstance(donghua_history, dict):
        donghua_history = {}
        history[DONGHUA_HISTORY_KEY] = donghua_history

    shorts_map = history.setdefault(SHORTS_HISTORY_KEY, {})
    if not isinstance(shorts_map, dict):
        shorts_map = {}
        history[SHORTS_HISTORY_KEY] = shorts_map
    today_shorts = shorts_map.setdefault(today_iso, [])
    if not isinstance(today_shorts, list):
        today_shorts = []
        shorts_map[today_iso] = today_shorts

    existing_raw = donghua_history.get(today_iso)
    if isinstance(existing_raw, list):
        existing_list = existing_raw
    elif isinstance(existing_raw, dict):
        existing_list = [existing_raw]
    else:
        existing_list = []

    lock = build_blocked_lock(history)
    blocked_cn_ids = set()
    pruned_today_shorts = []
    pruned_cn = False
    for e in today_shorts:
        if isinstance(e, dict) and e.get("category") == "cn_donghua" and is_queued_entry_blocked(e, history, today_iso, lock=lock):
            if e.get("id"):
                blocked_cn_ids.add(e.get("id"))
            print(f"[Donghua] Pruning blocked-duplicate queued entry '{e.get('title')}' (id={e.get('id')}) from {today_iso} IST slot.")
            pruned_cn = True
            continue
        pruned_today_shorts.append(e)
    if pruned_cn:
        today_shorts[:] = pruned_today_shorts

    active_existing_list = []
    for e in existing_list:
        if isinstance(e, dict) and is_queued_entry_blocked(e, history, today_iso, lock=lock):
            if e.get("id"):
                blocked_cn_ids.add(e.get("id"))
            pruned_cn = True
            continue
        if isinstance(e, dict):
            active_existing_list.append(e)
    if pruned_cn:
        donghua_history[today_iso] = active_existing_list
        save_history(history)

    cn_quota = SHORTS_DAILY_QUOTA.get("cn_donghua", 1)
    existing_cn_shorts = [
        e for e in today_shorts
        if isinstance(e, dict) and e.get("category") == "cn_donghua"
    ]
    if len(existing_cn_shorts) >= cn_quota or len(active_existing_list) >= cn_quota:
        print(f"[Donghua] {today_iso} IST CN quota already met ({max(len(existing_cn_shorts), len(active_existing_list))}/{cn_quota}). Skipping extra CN Short.")
        return active_existing_list[:cn_quota]

    start_page = ((day_num * 2) % 25) + 1  # Rotates through top 50+ famous Donghua daily
    items = []
    seen_cn = {
        e.get("id") for e in (today_shorts + active_existing_list)
        if isinstance(e, dict) and e.get("id")
    } | blocked_cn_ids

    # Priority Takeover + Sunday Movie Special: newly releasing CN movie in [today-14d, today+30d]
    new_cn_movies = fetch_new_releasing_movies(
        "CN",
        blocked_ids=seen_cn | (lock.get("ids") or set()),
        blocked_titles=lock.get("raw_titles") or [],
        now_ist=now_ist,
    )
    for m in new_cn_movies:
        mid = m.get("id")
        if mid and mid not in seen_cn and not is_recently_posted(mid, history, media=m, lock=lock):
            seen_cn.add(mid)
            items.append(m)
            rel_str = format_movie_release_date(m)
            mode_tag = "Sunday Movie Special" if now_ist.weekday() == 6 else "Breakout New Movie Takeover"
            print(f"[Donghua] {mode_tag}: {(m.get('title') or {}).get('english') or (m.get('title') or {}).get('romaji')} ({rel_str}, id={mid})")
            break

    for offset in range(10):
        if len(items) >= cn_quota:
            break
        page = start_page + offset
        payload = json.dumps({"query": DONGHUA_QUERY, "variables": {"page": page, "perPage": 10}}).encode("utf-8")
        req = urllib.request.Request(
            ANILIST_API,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "KomaVeltBot/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_items = json.loads(resp.read().decode("utf-8"))["data"]["Page"]["media"]
        except Exception as e:
            print(f"Dynamic Donghua fetch error (page {page}):", e)
            continue
        for m in raw_items:
            if m.get("countryOfOrigin") != "CN":
                continue
            mid = m.get("id")
            if mid and mid not in seen_cn and not is_recently_posted(mid, history, media=m, lock=lock):
                seen_cn.add(mid)
                items.append(m)
                if len(items) >= cn_quota:
                    break
    if not items:
        print("Dynamic Donghua fetch returned 0 fresh CN items outside 30-day lock.")
        return []

    # Load existing campaigns.json and keep static non-dynamic entries
    camp_path = "ads/campaigns.json"
    campaigns = []
    if os.path.exists(camp_path):
        with open(camp_path, "r", encoding="utf-8") as f:
            campaigns = [c for c in json.load(f) if not c.get("dynamicDaily")]

    existing_by_id = {e.get("id"): e for e in existing_list if isinstance(e, dict) and e.get("id")}

    today_entries = []
    keep_reel_paths = set()
    keep_cover_paths = set()

    for m in items:
        title = sanitize_text(pick_english_friendly_title(m, fallback="Top Donghua"))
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

        prev = existing_by_id.get(m.get("id"), {})
        reel_filename = f"donghua_{m['id']}_{date_tag}.mp4"
        reel_path = f"{REELS_DIR}/{reel_filename}"
        cover_filename = f"donghua_{m['id']}_{date_tag}_cover.jpg"
        cover_path = f"{REELS_DIR}/{cover_filename}"
        reel_ok = _generate_donghua_reel(m, reel_path, history=history, cover_path=cover_path)
        cover_ok = reel_ok and os.path.exists(cover_path) and os.path.getsize(cover_path) > 0
        if reel_ok:
            keep_reel_paths.add(reel_path)
        if cover_ok:
            keep_cover_paths.add(cover_path)

        tg_done = bool(prev.get("telegram"))
        if post_to_telegram_fn:
            if tg_done:
                print(f"[Telegram] Donghua '{title}' already posted for {today_iso}, skipping duplicate.")
            elif is_recently_posted(m.get("id"), history, media=m, lock=lock):
                print(f"[Telegram] Skipping '{title}' (id={m.get('id')}): blocked by 30-day lock.")
            elif not can_post_to_telegram(
                history,
                category="cn_donghua",
                date_ist=today_iso,
                item_id=m.get("id"),
                title=f"{title} (Donghua)",
            ):
                print(f"[Telegram] IST daily cap reached for cn_donghua on {today_iso}; skipping '{title}'.")
            else:
                img_url = _cover_url(m)
                if img_url:
                    tmp_img = f"/tmp/donghua_{m['id']}.jpg"
                    try:
                        req_img = urllib.request.Request(img_url, headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(req_img, timeout=20) as r, open(tmp_img, "wb") as out_f:
                            out_f.write(r.read())
                        tg_link = f"{WATCH_URL}?utm_source=telegram&utm_medium=channel"
                        if post_to_telegram_fn(tmp_img, f"{title} (Donghua)", genres, short_desc, tg_link):
                            tg_done = True
                            record_telegram_post(
                                history,
                                category="cn_donghua",
                                date_ist=today_iso,
                                item_id=m.get("id"),
                                title=f"{title} (Donghua)",
                            )
                    except Exception as e:
                        print(f"Donghua TG post error ({title}):", e)
                    finally:
                        if os.path.exists(tmp_img):
                            os.remove(tmp_img)

        is_movie = m.get("format") == "MOVIE"
        today_entries.append({
            "id": m["id"],
            "anilist_id": m["id"],
            "format": m.get("format") or "ONA",
            "canonical_titles": extract_canonical_titles(m, extra=title),
            "date": today_iso,
            "date_ist": today_iso,
            "category": "cn_donghua",
            "countryOfOrigin": "CN",
            "title": title,
            "genres": genres,
            "score": score,
            "synopsis": short_desc,
            "amazon_url": AMAZON_AFFILIATE_URL,
            "watch_url": WATCH_URL,
            "hashtags": "#donghua #DonghuaMovie #manhua #anime #komavelt #shorts" if is_movie else DONGHUA_HASHTAGS,
            "reel_file": reel_path if reel_ok else "",
            "reel_url": f"{RAW_BASE}{REELS_DIR}/{reel_filename}" if reel_ok else "",
            "cover_file": cover_path if cover_ok else "",
            "cover_url": f"{RAW_BASE}{REELS_DIR}/{cover_filename}" if cover_ok else "",
            "telegram": tg_done,
            "instagram": bool(prev.get("instagram")),
            "instagram_id": prev.get("instagram_id", ""),
            "youtube": bool(prev.get("youtube")),
            "youtube_id": prev.get("youtube_id", ""),
        })

    _cleanup_old_donghua_reels(keep_reel_paths, keep_cover_paths=keep_cover_paths)

    if today_entries:
        donghua_history[today_iso] = today_entries
        existing_short_ids = {
            (e.get("category"), e.get("id"))
            for e in today_shorts if isinstance(e, dict)
        }
        for entry in today_entries:
            if ("cn_donghua", entry.get("id")) not in existing_short_ids:
                today_shorts.append(entry)
            history[str(entry["id"])] = today_iso
        save_history(history)

    with open(camp_path, "w", encoding="utf-8") as f:
        json.dump(campaigns, f, indent=2, ensure_ascii=False)
    print(f"Updated {camp_path} with {len(items)} dynamic Donghua and {len(keep_reel_paths)} reel(s) for day {day_num}")
    return today_entries
