import html
import glob
import io
import json
import os
import random
import re
import subprocess
import textwrap
import urllib.request
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
SHORTS_HISTORY_KEY = "_shorts_posts"
SHORTS_DAILY_QUOTA = {"jp_anime": 2, "cn_donghua": 1}

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError:  # Allows generate_sitemap() to run without Pillow
    Image = ImageDraw = ImageFilter = ImageFont = None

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
        elif k == "_recent_bgm" and isinstance(v, list):
            pruned[k] = [str(x) for x in v[-3:] if isinstance(x, str)]
        elif isinstance(v, str) and v >= cutoff:
            pruned[k] = v
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(pruned, f, indent=2, ensure_ascii=False)


def get_ist_now():
    return datetime.now(IST)


def count_daily_shorts_by_category(history, date_ist):
    counts = {"jp_anime": 0, "cn_donghua": 0}
    seen_keys = set()
    shorts_map = history.get(SHORTS_HISTORY_KEY) or {}
    entries = shorts_map.get(date_ist) or []
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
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
        if isinstance(entry, dict):
            key = ("cn_donghua", entry.get("id"))
            if key not in seen_keys:
                seen_keys.add(key)
                counts["cn_donghua"] += 1
    return counts

def is_recently_posted(manga_id, history):
    last_date_str = history.get(str(manga_id))
    if not isinstance(last_date_str, str):
        return False
    try:
        last_date = datetime.strptime(last_date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - last_date).days < NO_REPEAT_DAYS
    except Exception:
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
    g = (genres or "").lower()
    if any(k in g for k in ("dark", "thriller", "horror", "mystery", "psychological", "seinen")):
        return "dark"
    if any(k in g for k in ("slice of life", "romance", "comedy", "drama", "music")):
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

def build_graphic(cover, title, genres, score, W, H, out_path, media_label="MANGA"):
    bg = cover.resize((W, H), Image.Resampling.LANCZOS).filter(ImageFilter.GaussianBlur(28))
    overlay = Image.new("RGBA", (W, H), (10, 12, 20, 195))
    canvas = Image.alpha_composite(bg.convert("RGBA"), overlay)
    draw = ImageDraw.Draw(canvas)

    is_reel = H > 1500
    badge_font = load_font(32 if is_reel else 28, bold=True)
    badge_text = pick_hook_badge(genres, score, media_label=media_label) if is_reel else "ORIGINAL MANGA DEALS • AMAZON INDIA"
    draw_pill(draw, W, 110 if is_reel else 40, badge_text, badge_font, (230, 0, 35, 255))

    target_h = 740 if is_reel else 650
    ratio = target_h / cover.height
    target_w = min(int(cover.width * ratio), 580 if is_reel else 520)
    cover_resized = cover.resize((target_w, target_h), Image.Resampling.LANCZOS)
    cx = (W - target_w) // 2
    cy = 215 if is_reel else 135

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
        score_font = load_font(28 if is_reel else 26, bold=True)
        draw_pill(draw, W, cy + target_h - 26, f"★ {score}% RATED ON ANILIST", score_font, (245, 180, 0, 255), (15, 15, 20, 255), pad_x=24, pad_y=10)

    title_font = load_font(50 if is_reel else 46, bold=True)
    wrapped = textwrap.wrap(title, width=24)
    lines = wrapped[:2]
    if len(wrapped) > 2:
        lines[1] = lines[1][:21].rstrip() + "..."
    y_text = (cy + target_h + 44) if is_reel else (cy + target_h + 52)
    for line in lines:
        tb = draw.textbbox((0, 0), line, font=title_font)
        draw.text(((W - (tb[2] - tb[0])) // 2, y_text), line, font=title_font, fill=(255, 255, 255, 255))
        y_text += 60 if is_reel else 56

    sub_font = load_font(28 if is_reel else 26, bold=False)
    if media_label == "DONGHUA":
        sub_text = f"{genres}  |  Watch Order & Guide" if genres else "Canon Watch Order & Guide"
    else:
        sub_text = f"{genres}  |  Watch Order & Box Sets" if genres else "Canon Watch Order & Box Sets"
    sb = draw.textbbox((0, 0), sub_text, font=sub_font)
    draw.text(((W - (sb[2] - sb[0])) // 2, y_text + 12), sub_text, font=sub_font, fill=(200, 210, 225, 255))

    brand_font = load_font(32 if is_reel else 28, bold=True)
    brand_text = "SAVE THIS  •  LINK IN BIO" if is_reel else "WATCH ORDER & MANGA  •  LINK IN BIO"
    if is_reel:
        # Placed below the y=62-66% caption safe zone (y~1190-1320 stays clear)
        draw_pill(draw, W, 1540, brand_text, brand_font, (0, 180, 216, 255), (10, 12, 20, 255), pad_x=34, pad_y=16)
    else:
        bb = draw.textbbox((0, 0), brand_text, font=brand_font)
        draw.text(((W - (bb[2] - bb[0])) // 2, 1160), brand_text, font=brand_font, fill=(0, 229, 255, 255))

    canvas.convert("RGB").save(out_path, "JPEG", quality=90)

def build_reel_slide2(cover, title, short_desc, out_path, media_label="MANGA"):
    W, H = 1080, 1920
    bg = cover.resize((W, H), Image.Resampling.LANCZOS).filter(ImageFilter.GaussianBlur(38))
    overlay = Image.new("RGBA", (W, H), (8, 10, 18, 220))
    canvas = Image.alpha_composite(bg.convert("RGBA"), overlay)
    draw = ImageDraw.Draw(canvas)

    draw_pill(draw, W, 140, "WHY FANS LOVE THIS", load_font(34, bold=True), (0, 200, 230, 255), (10, 12, 20, 255))

    # Card positioned above the y=62-66% caption safe zone (y=1190..1320 stays clear)
    card_x1, card_y1, card_x2, card_y2 = 90, 265, W - 90, 960
    draw.rounded_rectangle([card_x1, card_y1, card_x2, card_y2], radius=32, fill=(255, 255, 255, 22), outline=(0, 200, 230, 95), width=3)

    hook_font = load_font(40, bold=False)
    fallback_hook = (
        f"Start {title} the right way — full watch guide, episode order, and 5,000+ donghua."
        if media_label == "DONGHUA"
        else f"Start {title} the right way — original volumes, India box set deals, and the full canon watch order."
    )
    hook_text = short_desc if short_desc else fallback_hook
    lines = textwrap.wrap(hook_text, width=28)[:7]
    y_text = card_y1 + 75
    for line in lines:
        tb = draw.textbbox((0, 0), line, font=hook_font)
        draw.text(((W - (tb[2] - tb[0])) // 2, y_text), line, font=hook_font, fill=(240, 244, 250, 255))
        y_text += 64

    cta_pill_text = "COMMENT 'DONGHUA' FOR LINK IN DM" if media_label == "DONGHUA" else "COMMENT 'MANGA' FOR LINK IN DM"
    draw_pill(draw, W, 1470, cta_pill_text, load_font(32, bold=True), (230, 0, 35, 255), pad_x=34, pad_y=20)

    cta_font = load_font(30, bold=True)
    cta_text = f"KOMAVELT  •  IG: {INSTAGRAM_HANDLE}"
    cb = draw.textbbox((0, 0), cta_text, font=cta_font)
    draw.text(((W - (cb[2] - cb[0])) // 2, 1595), cta_text, font=cta_font, fill=(0, 229, 255, 255))

    eng_font = load_font(28, bold=True)
    eng_text = "SAVE FOR LATER  •  FOLLOW FOR DAILY PICKS"
    eb = draw.textbbox((0, 0), eng_text, font=eng_font)
    draw.text(((W - (eb[2] - eb[0])) // 2, 1660), eng_text, font=eng_font, fill=(255, 215, 0, 255))

    canvas.convert("RGB").save(out_path, "JPEG", quality=90)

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
):
    """Render a 1080x1920 30fps reel with continuous Ken Burns motion, Gemini 3.8 voiceover,
    one-word SKILL.md captions, mood-matched Music/, and -14 LUFS audio mastering.
    """
    from short_voice_engine import synthesize_short_voiceover

    fps = 30
    fade_dur = 0.5
    base_dir = os.path.dirname(os.path.abspath(mp4_path)) or "."
    stem = os.path.splitext(os.path.basename(mp4_path))[0]
    voice_wav = os.path.join(base_dir, f"tmp_{stem}_voice.wav")
    ass_path = os.path.join(base_dir, f"tmp_{stem}_caps.ass")

    try:
        voice_info = synthesize_short_voiceover(
            title=title or "Top Pick",
            genres=genres or "",
            score=score,
            synopsis=synopsis or "",
            media_label=media_label,
            out_voice_wav=voice_wav,
            out_ass_path=ass_path,
        )

        if voice_info and os.path.exists(voice_wav):
            total_dur = max(12.0, float(voice_info["duration_sec"]) + 0.6)
        else:
            total_dur = 12.0

        s1_dur = round(total_dur * 0.55 + fade_dur / 2.0, 2)
        s2_dur = round(total_dur - s1_dur + fade_dur, 2)
        s1_frames = max(60, int(round(s1_dur * fps)))
        s2_frames = max(60, int(round(s2_dur * fps)))
        xfade_offset = round(s1_dur - fade_dur, 2)

        bgm = pick_bgm(genres=genres, history=history)
        inputs = [
            "-loop", "1", "-t", f"{s1_dur}", "-i", slide1_path,
            "-loop", "1", "-t", f"{s2_dur}", "-i", slide2_path,
        ]

        # Continuous 30fps Ken Burns push-in (scene 1) + gentle zoom-out/drift (scene 2) + smooth xfade
        v_chain = (
            f"[0:v]scale=1080:1920,zoompan=z='min(zoom+0.0008,1.10)':d={s1_frames}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps={fps},setsar=1[v0];"
            f"[1:v]scale=1080:1920,zoompan=z='if(lte(zoom,1.0),1.08,max(1.0,zoom-0.0006))':d={s2_frames}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps={fps},setsar=1[v1];"
            f"[v0][v1]xfade=transition=fade:duration={fade_dur}:offset={xfade_offset}"
        )
        if voice_info and os.path.exists(ass_path):
            esc_ass = ass_path.replace("\\", "/").replace(":", "\\:")
            v_chain += f",ass='{esc_ass}'"
        v_chain += ",format=yuv420p[v]"

        fade_out_st = max(0.5, round(total_dur - 1.2, 2))
        if voice_info and os.path.exists(voice_wav) and bgm:
            start_sec = random.randint(5, 18)
            inputs.extend(["-i", voice_wav, "-stream_loop", "-1", "-i", bgm])
            # Voice at -14 LUFS, BGM ducked 16 LU underneath (-30 LUFS), final master -14 LUFS / <-1.0 dBTP
            a_chain = (
                f"[2:a]loudnorm=I=-14:TP=-1.5:LRA=3,apad=pad_dur=0.6,atrim=duration={total_dur}[vnorm];"
                f"[3:a]atrim=start={start_sec}:duration={total_dur},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.3,afade=t=out:st={fade_out_st}:d=1.2,"
                f"loudnorm=I=-30:TP=-3:LRA=5,aformat=channel_layouts=stereo[bgmnorm];"
                f"[vnorm]aformat=channel_layouts=stereo[vst];"
                f"[vst][bgmnorm]amix=inputs=2:duration=first:normalize=0,"
                f"loudnorm=I=-14:TP=-1.0:LRA=3[a]"
            )
        elif voice_info and os.path.exists(voice_wav):
            inputs.extend(["-i", voice_wav])
            a_chain = (
                f"[2:a]loudnorm=I=-14:TP=-1.0:LRA=3,apad=pad_dur=0.6,atrim=duration={total_dur},"
                f"aformat=channel_layouts=stereo[a]"
            )
        elif bgm:
            start_sec = random.randint(5, 18)
            inputs.extend(["-stream_loop", "-1", "-i", bgm])
            a_chain = (
                f"[2:a]atrim=start={start_sec}:duration={total_dur},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d=0.4,afade=t=out:st={fade_out_st}:d=1.2,"
                f"loudnorm=I=-14:TP=-1.0:LRA=3,aformat=channel_layouts=stereo[a]"
            )
        else:
            inputs.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
            a_chain = f"[2:a]atrim=duration={total_dur},asetpts=PTS-STARTPTS[a]"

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
    finally:
        for tmp_p in (voice_wav, ass_path):
            if os.path.exists(tmp_p):
                os.remove(tmp_p)

def post_to_telegram(photo_path, title, genres, short_desc, link):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not os.path.exists(photo_path):
        print(f"[Telegram] Skipped ({title}): missing TELEGRAM_BOT_TOKEN or photo.")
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
        return res.returncode == 0 and "HTTP:200" in res.stdout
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

def fetch_manga(history):
    """Fetch 3 manga (mix of classic/popular and new/trending) not posted in the last 30 days."""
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
                if mid not in seen and not is_recently_posted(mid, history):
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
    xml_items = []

    for idx, m in enumerate(items, start=1):
        title = sanitize_text(m["title"].get("english") or m["title"].get("romaji") or "Top Manga")
        raw_img = m["coverImage"].get("extraLarge") or m["coverImage"].get("large") or ""
        genres = sanitize_text(", ".join((m.get("genres") or [])[:3]))
        score = m.get("averageScore")

        short_desc = clean_hook_sentence(m.get("description") or "", max_chars=155)

        pin_filename = f"pin_{idx}.jpg"
        pin_path = os.path.join(PINS_DIR, pin_filename)
        reel_filename = f"reel_{idx}.mp4"
        reel_path = os.path.join(REELS_DIR, reel_filename)
        tmp_s1 = os.path.join(REELS_DIR, f"tmp_{idx}_1.jpg")
        tmp_s2 = os.path.join(REELS_DIR, f"tmp_{idx}_2.jpg")

        img_url = raw_img
        video_url = ""
        try:
            req = urllib.request.Request(raw_img, headers={"User-Agent": "KomaVelt-RSS-Bot/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                cover = Image.open(io.BytesIO(resp.read())).convert("RGB")
            build_graphic(cover, title, genres, score, 1000, 1250, pin_path)
            img_url = f"{RAW_BASE}{PINS_DIR}/{pin_filename}?v={date_tag}"

            try:
                build_graphic(cover, title, genres, score, 1080, 1920, tmp_s1)
                build_reel_slide2(cover, title, short_desc, tmp_s2)
                create_reel_video(
                    tmp_s1,
                    tmp_s2,
                    reel_path,
                    title=title,
                    genres=genres,
                    score=score,
                    synopsis=short_desc,
                    media_label="MANGA",
                    history=history,
                )
                video_url = f"{RAW_BASE}{REELS_DIR}/{reel_filename}?v={date_tag}"
            finally:
                for tmp_f in (tmp_s1, tmp_s2):
                    if os.path.exists(tmp_f):
                        os.remove(tmp_f)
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

        try:
            post_to_telegram(pin_path, title, genres, short_desc, tg_link)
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
      countryOfOrigin
      title { english romaji }
      description(asHtml: false)
      coverImage { extraLarge large }
      genres
      averageScore
    }
  }
}
"""


def fetch_jp_anime_for_shorts(history, count=2, exclude_ids=None):
    if count <= 0:
        return []
    exclude_ids = set(exclude_ids or set())
    day_of_year = get_ist_now().timetuple().tm_yday
    sources = [
        ("TRENDING_DESC", (day_of_year % 15) + 1),
        ("POPULARITY_DESC", (day_of_year % 25) + 1),
        ("SCORE_DESC", (day_of_year % 20) + 1),
    ]
    chosen = []
    seen = set(exclude_ids)
    for sort_by, start_page in sources:
        for offset in range(4):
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
                if mid and mid not in seen and not is_recently_posted(mid, history):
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

    existing_jp = [e for e in today_list if isinstance(e, dict) and e.get("category") == "jp_anime"]
    quota = SHORTS_DAILY_QUOTA["jp_anime"]
    remaining = max(0, quota - len(existing_jp))
    if remaining == 0:
        print(f"[JP-Shorts] {today_ist} IST quota already met ({len(existing_jp)}/{quota}). Skipping extra JP Shorts.")
        return existing_jp

    os.makedirs(REELS_DIR, exist_ok=True)
    exclude_ids = {e.get("id") for e in existing_jp if e.get("id")}
    items = fetch_jp_anime_for_shorts(history, count=remaining, exclude_ids=exclude_ids)
    if not items:
        print(f"[JP-Shorts] No fresh JP anime found for {today_ist} IST.")
        return existing_jp

    keep_paths = {os.path.abspath(e.get("reel_file", "")) for e in existing_jp if e.get("reel_file")}
    for m in items:
        if m.get("countryOfOrigin") != "JP":
            continue
        title = sanitize_text((m.get("title") or {}).get("english") or (m.get("title") or {}).get("romaji") or "Top Anime")
        genres = sanitize_text(", ".join((m.get("genres") or ["Action", "Adventure"])[:3]))
        score = m.get("averageScore") or 80
        short_desc = clean_hook_sentence(m.get("description") or "", max_chars=155)
        raw_img = (m.get("coverImage") or {}).get("extraLarge") or (m.get("coverImage") or {}).get("large") or ""
        if not raw_img:
            continue

        reel_filename = f"jp_anime_{m['id']}_{date_tag}.mp4"
        reel_path = f"{REELS_DIR}/{reel_filename}"
        tmp_s1 = os.path.join(REELS_DIR, f"tmp_jp_{m['id']}_1.jpg")
        tmp_s2 = os.path.join(REELS_DIR, f"tmp_jp_{m['id']}_2.jpg")
        reel_ok = os.path.exists(reel_path) and os.path.getsize(reel_path) > 0
        if not reel_ok:
            try:
                req = urllib.request.Request(raw_img, headers={"User-Agent": "KomaVelt-RSS-Bot/1.0"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    cover = Image.open(io.BytesIO(resp.read())).convert("RGB")
                build_graphic(cover, title, genres, score, 1080, 1920, tmp_s1, media_label="ANIME")
                build_reel_slide2(cover, title, short_desc, tmp_s2, media_label="ANIME")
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
                )
                reel_ok = True
            except Exception as err:
                print(f"[JP-Shorts] Reel generation error for {title}: {err}")
            finally:
                for tmp_f in (tmp_s1, tmp_s2):
                    if os.path.exists(tmp_f):
                        os.remove(tmp_f)

        if not reel_ok:
            continue
        keep_paths.add(os.path.abspath(reel_path))
        history[str(m["id"])] = today_ist
        today_list.append({
            "id": m["id"],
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
            "hashtags": "#anime #manga #komavelt #shorts",
            "reel_file": reel_path,
            "reel_url": f"{RAW_BASE}{REELS_DIR}/{reel_filename}",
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

    save_history(history)
    jp_total = len([e for e in today_list if isinstance(e, dict) and e.get("category") == "jp_anime"])
    print(f"[JP-Shorts] {today_ist} IST ready: {jp_total}/{quota} JP anime Short(s).")
    return [e for e in today_list if isinstance(e, dict) and e.get("category") == "jp_anime"]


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
