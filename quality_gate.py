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

        dur = ev["end"] - ev["start"]
        if dur > 1.85:
            violations.append(
                f"[QualityGate FAIL R3] Caption #{idx + 1} ({txt!r}) frozen for {dur:.2f}s (> 1.85s)"
            )
        if idx > 0 and events[idx - 1]["end"] > ev["start"] + 0.001:
            violations.append(
                f"[QualityGate FAIL R3] Overlapping captions #{idx} ({events[idx - 1]['end']:.3f}s) > #{idx + 1} ({ev['start']:.3f}s)"
            )

    if final_duration is not None and events[-1]["end"] > float(final_duration) - 0.14:
        violations.append(
            f"[QualityGate FAIL R3] Final caption ends at {events[-1]['end']:.3f}s (> final_duration - 0.15s = {float(final_duration) - 0.15:.3f}s)"
        )

    if clean_script:
        clean_tokens = [t for t in re.split(r"[\s\-—–]+", clean_script) if _norm_word(t)]
        if clean_tokens:
            expected_last = _norm_word(clean_tokens[-1])
            tail_words = {_norm_word(ev["text"]) for ev in events[-3:]}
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
        if dur > 59.5:
            violations.append(f"[QualityGate FAIL R4] Video duration {dur:.2f}s > 59.5s Shorts limit")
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


def run_quality_gate(
    mp4_path: str | Path,
    ass_path: str | Path | None = None,
    card_paths: list[str | Path] | None = None,
    clean_script_text: str | None = None,
    last_word_end: float | None = None,
    final_duration: float | None = None,
    expected_card_ratio: float = 9.0 / 16.0,
    check_silence: bool = True,
) -> tuple[bool, list[str]]:
    """Run all pre-upload quality checks and return (passed, violations)."""
    violations: list[str] = []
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
    if mp4_path is not None:
        violations.extend(
            validate_mp4_ffprobe(mp4_path, last_word_end=last_word_end, check_silence=check_silence)
        )
    for v in violations:
        print(v)
    return (len(violations) == 0, violations)


def assert_quality_gate(**kwargs: Any) -> None:
    """Run quality gate and raise QualityGateError if any violation is found."""
    ok, violations = run_quality_gate(**kwargs)
    if not ok:
        raise QualityGateError("; ".join(violations))
