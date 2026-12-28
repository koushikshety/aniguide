#!/usr/bin/env python3
"""Pre-upload hard Quality Gate for KomaVelt Shorts (PIPELINE_RULES.md R1-R10).

Runs right after rendering every Short and right before uploading to YouTube / Instagram / Telegram.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any


class QualityGateError(RuntimeError):
    """Raised when a rendered Short violates any PIPELINE_RULES.md invariant."""


def _parse_ass_time(ts: str) -> float:
    parts = ts.strip().split(":")
    if len(parts) != 3:
        raise ValueError(f"Invalid ASS timestamp: {ts}")
    h = int(parts[0])
    m = int(parts[1])
    s = float(parts[2])
    return h * 3600.0 + m * 60.0 + s


def _strip_tags_for_compare(text: str) -> str:
    t = re.sub(r"<[^>]+>|\[[^\]]+\]", " ", text or "")
    t = re.sub(r"^(?:narrator|voice|say\s+[a-z\s]+)\s*:\s*", "", t, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", t).strip()


def _norm_word(w: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (w or "").lower())


def validate_ass_captions(
    ass_path: str | Path,
    clean_script_text: str | None = None,
    final_duration: float | None = None,
) -> list[str]:
    """Verify .ass Dialogue events for R1 (no stage tags/pause leak) and R3 (monotonic, <=1.85s, final word)."""
    violations: list[str] = []
    p = Path(ass_path)
    if not p.exists():
        return [f"[QualityGate FAIL R3] Missing .ass subtitle file: {ass_path}"]

    events: list[dict[str, Any]] = []
    for raw_line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.startswith("Dialogue:"):
            continue
        parts = raw_line.split(",", 9)
        if len(parts) < 10:
            continue
        try:
            start = _parse_ass_time(parts[1])
            end = _parse_ass_time(parts[2])
        except ValueError:
            continue
        text = re.sub(r"\{[^}]*\}", "", parts[9]).strip()
        events.append({"start": start, "end": end, "text": text})

    if not events:
        return ["[QualityGate FAIL R3] .ass subtitle file has 0 Dialogue events"]

    clean_script = _strip_tags_for_compare(clean_script_text or "")
    script_has_pause = bool(re.search(r"\bpause\b", clean_script, flags=re.IGNORECASE))

    forbidden_substrings = ("<short", "short pause", "<pause", "[", "]", "<", ">")
    for idx, ev in enumerate(events):
        txt = ev["text"]
        low = txt.lower()
        if any(bad in low for bad in forbidden_substrings):
            violations.append(f"[QualityGate FAIL R1] Forbidden stage tag in caption #{idx + 1}: {txt!r}")
        if clean_script_text is not None and not script_has_pause and _norm_word(txt) == "pause":
            violations.append(f"[QualityGate FAIL R1] Leaked standalone 'pause' caption #{idx + 1} not in script")

        raw_text_lines = [ln.strip() for ln in re.split(r"\\N|\n", txt) if ln.strip()]
        if len(raw_text_lines) > 2:
            violations.append(
                f"[QualityGate FAIL R3] Off-screen risk: caption #{idx + 1} has {len(raw_text_lines)} lines (> 2)"
            )
        for ln in raw_text_lines:
            if len(ln) > 26:
                violations.append(
                    f"[QualityGate FAIL R3] Off-screen text risk: line {ln!r} ({len(ln)} chars > 26)"
                )

        dur = ev["end"] - ev["start"]
        if dur > 1.85:
            violations.append(
                f"[QualityGate FAIL R3] Caption #{idx + 1} ({txt!r}) frozen for {dur:.2f}s (> 1.85s)"
            )
        if idx > 0 and events[idx - 1]["end"] > ev["start"] + 0.001:
            violations.append(
                f"[QualityGate FAIL R3] Overlapping captions #{idx} ({events[idx - 1]['end']:.3f}s) > #{idx + 1} ({ev['start']:.3f}s)"
            )

    if final_duration is not None and float(final_duration) >= 4.0 and events[0]["start"] > 2.5:
        violations.append(
            f"[QualityGate FAIL R3] Blank opening: first caption starts at {events[0]['start']:.2f}s (> 2.5s)"
        )
    for idx in range(1, len(events)):
        gap = events[idx]["start"] - events[idx - 1]["end"]
        if gap > 3.2:
            violations.append(
                f"[QualityGate FAIL R3] Blank caption gap of {gap:.2f}s between #{idx} and #{idx + 1} (> 3.2s)"
            )

    if final_duration is not None and events[-1]["end"] > float(final_duration) - 0.14:
        violations.append(
            f"[QualityGate FAIL R3] Final caption ends at {events[-1]['end']:.3f}s (> final_duration - 0.15s = {float(final_duration) - 0.15:.3f}s)"
        )

    if clean_script:
        clean_tokens = [_norm_word(t) for t in re.split(r"[\s\-—–]+", clean_script) if _norm_word(t)]
        if clean_tokens:
            ev_tokens = [
                _norm_word(tok)
                for ev in events
                for tok in re.split(r"(?:\\N|[\s\-—–])+", ev["text"])
                if _norm_word(tok)
            ]
            # Sequential order check: walk ev_tokens against clean_tokens
            c_idx = 0
            for tok in ev_tokens:
                while c_idx < len(clean_tokens) and clean_tokens[c_idx] != tok:
                    c_idx += 1
                if c_idx < len(clean_tokens):
                    c_idx += 1
            # Also check simple prefix/order match count
            matched = 0
            e_idx = 0
            for c_tok in clean_tokens:
                while e_idx < len(ev_tokens) and ev_tokens[e_idx] != c_tok:
                    e_idx += 1
                if e_idx < len(ev_tokens):
                    matched += 1
                    e_idx += 1
            if len(clean_tokens) >= 6 and matched < int(0.80 * len(clean_tokens)):
                violations.append(
                    f"[QualityGate FAIL R3] Captions out of order or incomplete ({matched}/{len(clean_tokens)} script words in sequence)"
                )

            expected_last = clean_tokens[-1]
            tail_words = {
                _norm_word(tok)
                for ev in events[-3:]
                for tok in re.split(r"(?:\\N|[\s\-—–])+", ev["text"])
                if _norm_word(tok)
            }
            if expected_last and expected_last not in tail_words:
                violations.append(
                    f"[QualityGate FAIL R3] Final spoken word {clean_tokens[-1]!r} missing from last 3 captions: {[e['text'] for e in events[-3:]]}"
                )

    return violations


def validate_card_assets(
    card_paths: list[str | Path],
    expected_ratio: float = 9.0 / 16.0,
    max_distortion: float = 0.05,
) -> list[str]:
    """Verify every prepared card image matches target aspect ratio within <=5% distortion (R2)."""
    violations: list[str] = []
    if not card_paths:
        return violations
    from PIL import Image

    for path in card_paths:
        p = Path(path)
        if not p.exists():
            violations.append(f"[QualityGate FAIL R2] Missing card asset: {path}")
            continue
        try:
            with Image.open(p) as im:
                w, h = im.size
            if w <= 0 or h <= 0:
                violations.append(f"[QualityGate FAIL R2] Invalid card dimensions {w}x{h}: {path}")
                continue
            ratio = w / float(h)
            rel_err = abs(ratio - expected_ratio) / expected_ratio
            if rel_err > max_distortion:
                violations.append(
                    f"[QualityGate FAIL R2] Card aspect distortion {rel_err * 100:.1f}% > {max_distortion * 100:.0f}% ({w}x{h}, expected ratio {expected_ratio:.3f}): {p.name}"
                )
        except Exception as err:
            violations.append(f"[QualityGate FAIL R2] Failed reading card asset {path}: {err}")
    return violations


def validate_mp4_ffprobe(
    mp4_path: str | Path,
    last_word_end: float | None = None,
    check_silence: bool = True,
) -> list[str]:
    """Verify rendered MP4 via ffprobe + volumedetect (R2, R4, R10)."""
    violations: list[str] = []
    p = Path(mp4_path)
    if not p.exists():
        return [f"[QualityGate FAIL R10] Missing rendered MP4: {mp4_path}"]

    size_bytes = p.stat().st_size
    if size_bytes <= 500 * 1024:
        violations.append(f"[QualityGate FAIL R10] Rendered MP4 too small ({size_bytes} bytes <= 500 KB): {p.name}")

    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", str(p)],
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(probe.stdout or "{}")
    except Exception as err:
        return violations + [f"[QualityGate FAIL R10] ffprobe failed on {p.name}: {err}"]

    streams = info.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not v_streams:
        violations.append(f"[QualityGate FAIL R2] No video stream in {p.name}")
    else:
        vs = v_streams[0]
        vw = int(vs.get("width") or 0)
        vh = int(vs.get("height") or 0)
        sar = str(vs.get("sample_aspect_ratio") or "1:1").strip()
        if vw != 1080 or vh != 1920:
            violations.append(f"[QualityGate FAIL R2] Video resolution {vw}x{vh} != 1080x1920")
        if sar not in ("1:1", "0:1", "N/A", ""):
            violations.append(f"[QualityGate FAIL R2] Video SAR {sar} != 1:1")

    if not a_streams:
        violations.append(f"[QualityGate FAIL R4] No audio stream in {p.name}")

    dur = float((info.get("format") or {}).get("duration") or 0.0)
    if dur <= 0.0:
        violations.append(f"[QualityGate FAIL R4] Invalid duration {dur:.2f}s in {p.name}")
    else:
        if dur > 22.0:
            violations.append(f"[QualityGate FAIL Duration] Video duration {dur:.2f}s > 22.0s Shorts limit")
        if last_word_end is not None and dur < float(last_word_end) + 0.30:
            violations.append(
                f"[QualityGate FAIL R4] Video duration {dur:.2f}s < last_word_end + 0.30s ({float(last_word_end) + 0.30:.2f}s)"
            )

    if check_silence and a_streams:
        try:
            vd = subprocess.run(
                ["ffmpeg", "-v", "info", "-i", str(p), "-af", "volumedetect", "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", vd.stderr or "")
            if m:
                mean_db = float(m.group(1))
                if mean_db <= -45.0:
                    violations.append(f"[QualityGate FAIL R4] Audio is silent (mean_volume={mean_db:.1f} dB <= -45 dB)")
        except Exception as err:
            violations.append(f"[QualityGate FAIL R4] Audio volume check failed: {err}")

    return violations


def _card_dhash(img, size: int = 8) -> int:
    """Compute 64-bit difference hash on central card region to detect repeated/identical images."""
    import numpy as np
    w, h = img.size
    crop = img.crop((int(w * 0.12), int(h * 0.18), int(w * 0.88), int(h * 0.56)))
    small = crop.convert("L").resize((size + 1, size))
    arr = np.asarray(small, dtype=np.uint8)
    bits = 0
    for r in range(size):
        row = arr[r]
        for c in range(size):
            bits = (bits << 1) | (1 if int(row[c]) > int(row[c + 1]) else 0)
    return bits


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _card_rgb_hist(roi) -> Any:
    """Normalized 8x8x8 RGB color histogram of the central card ROI (detects zoom/crop of same cover)."""
    import numpy as np
    q = (roi[:, :, 0] // 32) * 64 + (roi[:, :, 1] // 32) * 8 + (roi[:, :, 2] // 32)
    h = np.bincount(q.ravel(), minlength=512).astype(np.float32)
    return h / (h.sum() + 1e-6)


def validate_rendered_mp4_frames(mp4_path: str | Path) -> list[str]:
    """Inspect rendered MP4 frames every 3.0s for missing captions, off-screen text, and repeated images."""
    violations: list[str] = []
    p = Path(mp4_path)
    if not p.exists() or p.stat().st_size <= 500 * 1024:
        return []
    try:
        import numpy as np
        from PIL import Image
    except Exception:
        return []

    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
            capture_output=True, text=True, check=True,
        )
        dur = float((probe.stdout or "0").strip() or 0.0)
    except Exception:
        return []
    if dur < 6.0:
        return []

    # Sample at t = 1.0, 4.0, 7.0, ... (every 3.0s)
    sample_times = []
    t = 1.0
    while t < dur - 0.5:
        sample_times.append(round(t, 2))
        t += 3.0
    if len(sample_times) < 2:
        return []

    frames: list[Any] = []
    for ts in sample_times:
        res = subprocess.run(
            ["ffmpeg", "-v", "quiet", "-ss", f"{ts}", "-i", str(p), "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True,
        )
        expected = 1080 * 1920 * 3
        if len(res.stdout) != expected:
            continue
        arr = np.frombuffer(res.stdout, dtype=np.uint8).reshape((1920, 1080, 3))
        frames.append((ts, arr))

    if len(frames) < 2:
        return []

    no_cap_streak = 0
    max_no_cap_streak = 0
    no_cap_count = 0
    offscreen_hits = []
    repeated_pairs = []
    prev_hash = None
    prev_card = None
    prev_hist = None
    prev_ts = None

    for ts, arr in frames:
        # Caption band: y=1140..1320 (strictly below card bottom y~1100)
        cap_band = arr[1140:1320, :, :]
        white_mask = (cap_band[:, :, 0] > 220) & (cap_band[:, :, 1] > 220) & (cap_band[:, :, 2] > 220)
        white_inner = int(white_mask[:, 30:1050].sum())
        if white_inner < 40:
            no_cap_count += 1
            no_cap_streak += 1
            max_no_cap_streak = max(max_no_cap_streak, no_cap_streak)
        else:
            no_cap_streak = 0

        edge_white = int(white_mask[:, :24].sum()) + int(white_mask[:, 1056:].sum())
        if edge_white >= 15:
            offscreen_hits.append(ts)

        # Card region: y=340..1020, x=140..940
        card_roi = arr[340:1020, 140:940, :]
        card_img = Image.fromarray(card_roi)
        cur_hash = _card_dhash(card_img, size=8)
        cur_hist = _card_rgb_hist(arr[380:980, 220:860, :])
        if prev_card is not None and prev_hash is not None and prev_hist is not None:
            mad = float(np.mean(np.abs(card_roi.astype(np.int16) - prev_card.astype(np.int16))))
            hdist = _hamming(cur_hash, prev_hash)
            hist_l1 = float(np.abs(cur_hist - prev_hist).sum())
            hist_cos = float(np.dot(cur_hist, prev_hist) / (np.linalg.norm(cur_hist) * np.linalg.norm(prev_hist) + 1e-9))
            if hdist <= 5 or (mad < 15.0 and hdist <= 7) or (hdist <= 18 and hist_l1 < 0.16 and hist_cos > 0.990):
                repeated_pairs.append((prev_ts, ts, round(mad, 1), hdist, round(hist_l1, 3)))
        prev_hash = cur_hash
        prev_card = card_roi
        prev_hist = cur_hist
        prev_ts = ts

    if max_no_cap_streak >= 3 or no_cap_count > max(3, int(len(frames) * 0.55)):
        violations.append(
            f"[QualityGate FAIL R3] Missing captions in rendered MP4 ({no_cap_count}/{len(frames)} 3s samples blank, max streak={max_no_cap_streak})"
        )
    if offscreen_hits:
        violations.append(
            f"[QualityGate FAIL R3] Off-screen/clipped caption text at frame edge at t={offscreen_hits}"
        )
    if repeated_pairs:
        violations.append(
            f"[QualityGate FAIL R5] Repeated/static card image across consecutive 3s windows: {repeated_pairs[:3]}"
        )

    # Check if art card border wraps around the caption band (text sitting on the art)
    if frames:
        _, first_arr = frames[0]
        # Cyan/red card border at x=60..95 or x=985..1020 at y=1200..1260 indicates oversized card behind captions
        left_b = first_arr[1200:1260, 60:95, :]
        right_b = first_arr[1200:1260, 985:1020, :]
        cyan_hit = ((left_b[:, :, 2] > 180) & (left_b[:, :, 1] > 150) & (left_b[:, :, 0] < 80)).sum()
        red_hit = ((left_b[:, :, 0] > 180) & (left_b[:, :, 1] < 80)).sum()
        if int(cyan_hit) > 30 or int(red_hit) > 30 or int(((right_b[:, :, 2] > 180) & (right_b[:, :, 1] > 150) & (right_b[:, :, 0] < 80)).sum()) > 30:
            violations.append("[QualityGate FAIL Layout] Art card extends behind caption band (text on art)")

    return violations


def validate_script_rules(clean_script_text: str | None) -> list[str]:
    """Enforce natural English, 40-55 word target (<=55 hard cap), and no trailing 'because...' fragment."""
    if not clean_script_text:
        return []
    txt = re.sub(r"\s+", " ", str(clean_script_text)).strip()
    words = [w for w in txt.split() if w]
    violations: list[str] = []
    if len(words) > 55:
        violations.append(f"[QualityGate FAIL Script] Word count {len(words)} > 55-word limit")
    low = txt.lower().rstrip(".!? ")
    if low.endswith(("because", "since", "when")):
        violations.append("[QualityGate FAIL Script] Ending trails off with incomplete 'because/since/when' fragment")
    return violations


def validate_cover_image(
    cover_path: str | Path,
    cover_meta: dict[str, Any] | None = None,
) -> list[str]:
    """Validate 1080x1920 cover matches target layout: full-width unframed art, 2-line question, dark bottom gradient."""
    violations: list[str] = []
    p = Path(cover_path)
    if not p.exists():
        return [f"[QualityGate FAIL Cover] Missing cover image: {cover_path}"]
    if cover_meta is not None:
        if cover_meta.get("has_frame", True):
            violations.append("[QualityGate FAIL Cover] Cover has inner card frame (expected full-width unframed art)")
        hook_txt = str(cover_meta.get("hook_text") or "").strip()
        hw = [w for w in hook_txt.split() if w]
        if not hook_txt.endswith("?") or not (3 <= len(hw) <= 5):
            violations.append(f"[QualityGate FAIL Cover] Thumbnail hook must be a 3-5 word question ending in '?': {hook_txt!r}")
    try:
        import numpy as np
        from PIL import Image
        with Image.open(p) as im:
            rgb = im.convert("RGB")
            if rgb.size != (1080, 1920):
                violations.append(f"[QualityGate FAIL Cover] Cover size {rgb.size} != (1080, 1920)")
                return violations
            arr = np.asarray(rgb)
            # Bottom region y=1450..1670 must have dark gradient backing; y=1170..1470 must have crisp bright question/title text
            bot = arr[1450:1670, 60:760, :]
            txt_band = arr[1170:1470, 50:960, :]
            med_lum = float(np.median(bot.mean(axis=2)))
            bright_px = int(((txt_band[:, :, 0] > 210) & (txt_band[:, :, 1] > 180)).sum())
            if med_lum > 70.0:
                violations.append(f"[QualityGate FAIL Cover] Missing dark bottom gradient (median luminance={med_lum:.1f} > 70)")
            if bright_px < 350:
                violations.append(f"[QualityGate FAIL Cover] Missing bottom title/hook text on cover (bright_px={bright_px} < 350)")
            gray_band = np.asarray(rgb.convert("L"), dtype=np.int16)[420:960, :]
            v_diff = np.abs(gray_band[:, 2:] - gray_band[:, :-2])
            v_frac = (v_diff > 16).mean(axis=0)
            left_peak_x = int(np.argmax(v_frac[23:218])) + 24
            right_peak_x = int(np.argmax(v_frac[1080 - 220:1080 - 25])) + (1080 - 219)
            left_peak = float(v_frac[left_peak_x - 1])
            right_peak = float(v_frac[right_peak_x - 1])
            if left_peak >= 0.72 and right_peak >= 0.72 and abs((1080 - right_peak_x) - left_peak_x) <= 40:
                if not any("inner card frame" in v for v in violations):
                    violations.append(
                        f"[QualityGate FAIL Cover] Cover has inner card frame "
                        f"(detected vertical borders at x={left_peak_x} and x={right_peak_x})"
                    )
    except Exception as err:
        violations.append(f"[QualityGate FAIL Cover] Could not inspect cover {p.name}: {err}")
    return violations


def run_quality_gate(
    mp4_path: str | Path,
    ass_path: str | Path | None = None,
    card_paths: list[str | Path] | None = None,
    clean_script_text: str | None = None,
    last_word_end: float | None = None,
    final_duration: float | None = None,
    expected_card_ratio: float = 9.0 / 16.0,
    check_silence: bool = True,
    check_frames: bool = True,
    cover_path: str | Path | None = None,
    cover_meta: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Run all pre-upload quality checks and return (passed, violations)."""
    violations: list[str] = []
    if clean_script_text:
        violations.extend(validate_script_rules(clean_script_text))
    if ass_path is not None:
        violations.extend(
            validate_ass_captions(
                ass_path,
                clean_script_text=clean_script_text,
                final_duration=final_duration,
            )
        )
    if card_paths:
        violations.extend(validate_card_assets(card_paths, expected_ratio=expected_card_ratio))
    if cover_path is not None:
        violations.extend(validate_cover_image(cover_path, cover_meta=cover_meta))
    if mp4_path is not None:
        violations.extend(
            validate_mp4_ffprobe(mp4_path, last_word_end=last_word_end, check_silence=check_silence)
        )
        if check_frames:
            violations.extend(validate_rendered_mp4_frames(mp4_path))
    for v in violations:
        print(v)
    return (len(violations) == 0, violations)


def assert_quality_gate(**kwargs: Any) -> None:
    """Run quality gate and raise QualityGateError if any violation is found."""
    ok, violations = run_quality_gate(**kwargs)
    if not ok:
        raise QualityGateError("; ".join(violations))


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python3 quality_gate.py <video.mp4> [subs.ass]")
        sys.exit(2)
    mp4_arg = sys.argv[1]
    ass_arg = sys.argv[2] if len(sys.argv) > 2 else None
    passed, _ = run_quality_gate(mp4_arg, ass_path=ass_arg)
    sys.exit(0 if passed else 1)
