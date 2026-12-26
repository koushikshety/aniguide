#!/usr/bin/env python3
"""Full historical regression test suite for aniguide (PIPELINE_RULES.md R1-R10).

Run with: python3 tests/test_regression_all.py (or pytest).
"""
from __future__ import annotations

import importlib
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml
from PIL import Image

import generate_rss
import quality_gate
import short_voice_engine
import social_publisher


class TestAniguideRegressionAll(unittest.TestCase):
    def test_r7_runtime_imports_and_av_pin(self) -> None:
        """R7: Runtime import of every top-level .py module & av<19 pin in requirements.txt."""
        req_text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("av<19", req_text)
        for py_file in sorted(ROOT.glob("*.py")):
            mod_name = py_file.stem
            mod = importlib.import_module(mod_name)
            self.assertIsNotNone(mod)

    def test_r8_zero_cron_schedule_in_workflows(self) -> None:
        """R8: YAML validation confirming zero on.schedule: triggers (cron-job.org is sole trigger)."""
        wf_dir = ROOT / ".github" / "workflows"
        ymls = list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))
        self.assertTrue(ymls, "Expected workflow YAML files")
        for yml in ymls:
            data = yaml.safe_load(yml.read_text(encoding="utf-8")) or {}
            on_block = data.get("on") if "on" in data else data.get(True)
            if isinstance(on_block, dict):
                self.assertNotIn("schedule", on_block, f"{yml.name} must not have on.schedule:")

    def test_r6_v1beta_tts_client_and_22s_pacer_and_429_breaker(self) -> None:
        """R6: v1beta TTS client assertion, 22s per-key RPM pacer, and 429 daily-quota breaker."""
        client = short_voice_engine._make_client("AIzaDummyKeyForUnitTestOnly")
        self.assertIsNotNone(client)
        self.assertGreaterEqual(short_voice_engine.TTS_MIN_INTERVAL_PER_KEY_SEC, 22.0)
        self.assertIn("gemini-3.8-flash-tts", short_voice_engine._get_tts_model_order())
        self.assertTrue(
            short_voice_engine._is_daily_quota_429(
                RuntimeError("429 RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel")
            )
        )

    def test_r1_strip_stage_tags_and_quality_gate_rejects_pause_leak(self) -> None:
        """R1: <short pause> and [style] stripped from display_text; quality_gate rejects leaks."""
        raw = "<short pause> Say excitedly: [dramatic] Hero leaps into the abyss."
        cleaned = short_voice_engine.strip_stage_tags(raw)
        self.assertNotIn("<", cleaned)
        self.assertNotIn("[", cleaned)
        self.assertNotIn("pause", cleaned.lower())
        toks = short_voice_engine.tokenize_display_words("<short pause> Link's in description.")
        self.assertEqual(toks, ["Link's", "in", "description"])

        with tempfile.TemporaryDirectory() as td:
            bad_ass = Path(td) / "bad.ass"
            bad_ass.write_text(
                "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                "Dialogue: 0,0:00:00.00,0:00:00.40,WordCap,,0,0,0,,<short\n"
                "Dialogue: 0,0:00:00.40,0:00:00.80,WordCap,,0,0,0,,pause\n",
                encoding="utf-8",
            )
            violations = quality_gate.validate_ass_captions(bad_ass, clean_script_text="Hero leaps.")
            self.assertTrue(any("FAIL R1" in v for v in violations), violations)

    def test_r2_16_9_banner_cover_crop_and_multicrop_count(self) -> None:
        """R2: 16:9 banner cover-crop produces zero aspect distortion and >=5 distinct 1080x1920 cards."""
        banner = Image.new("RGB", (1920, 1080), (120, 40, 80))
        fitted = generate_rss.fit_cover_image(banner, 1080, 1920, focal_x=0.5, focal_y=0.35)
        self.assertEqual(fitted.size, (1080, 1920))

        with tempfile.TemporaryDirectory() as td:
            s1 = Path(td) / "s1.jpg"
            s2 = Path(td) / "s2.jpg"
            generate_rss.build_graphic(banner, "Test Banner Title", "Action", 85, 1080, 1920, str(s1), media_label="DONGHUA")
            generate_rss.build_reel_slide2(banner, "Test Banner Title", "Test desc", str(s2), media_label="DONGHUA")
            cards = generate_rss.generate_multicrop_cards([banner], td, prefix="test", media_label="DONGHUA", target_count=5)
            self.assertGreaterEqual(len(cards), 5)
            violations = quality_gate.validate_card_assets([str(s1), str(s2), *cards], expected_ratio=9.0 / 16.0)
            self.assertEqual(violations, [])

    def test_r3_hyphen_splitting_zero_overlap_and_final_word(self) -> None:
        """R3: Hyphen splitting, zero-overlap ASS, max 1.85s cap, and final word emitted <= dur-0.15s."""
        self.assertEqual(short_voice_engine.tokenize_display_words("long-awaited"), ["long", "awaited"])
        words = [
            {"w": "long", "s": 0.0, "e": 0.6},
            {"w": "awaited", "s": 0.5, "e": 3.5},
            {"w": "description", "s": 3.4, "e": 4.95},
        ]
        with tempfile.TemporaryDirectory() as td:
            ass_path = Path(td) / "caps.ass"
            short_voice_engine.build_ass_subtitles(words, str(ass_path), final_duration=5.0)
            violations = quality_gate.validate_ass_captions(
                ass_path,
                clean_script_text="long-awaited description",
                final_duration=5.0,
            )
            self.assertEqual(violations, [])

    def test_r4_truncated_tts_tail_completion_trigger(self) -> None:
        """R4: detect_tts_truncation flags MAX_TOKENS / low Whisper coverage / missing tail."""
        beats = [
            {"display_text": "One two three four"},
            {"display_text": "Five six seven eight"},
            {"display_text": "Nine ten eleven twelve"},
        ]
        short_whisper = [("One", 0.0, 0.3), ("two", 0.3, 0.6)]
        is_trunc, resume_idx = short_voice_engine.detect_tts_truncation(beats, short_whisper, finish_reason="MAX_TOKENS")
        self.assertTrue(is_trunc)
        self.assertGreaterEqual(resume_idx, 1)

    def test_r5_balanced_card_durations(self) -> None:
        """R5: Card schedule keeps balanced 2.4s-4.5s durations across total_dur."""
        sched = generate_rss.compute_balanced_card_schedule(24.0, target_card_sec=3.0, min_cards=5)
        self.assertGreaterEqual(len(sched), 5)
        for _, dur in sched:
            self.assertGreaterEqual(dur, 2.4)
            self.assertLessEqual(dur, 4.5)

    def test_r9_sports_mood_and_movie_release_date_cta(self) -> None:
        """R9: Sports -> epic mood; past (>45d) vs upcoming movie release-date accuracy."""
        self.assertEqual(generate_rss._classify_bgm_mood("Sports, Drama"), "epic")

        now_dec = datetime(2026, 12, 24, 9, 0, tzinfo=generate_rss.IST)
        aug_movie = {"format": "MOVIE", "status": "FINISHED", "startDate": {"year": 2026, "month": 8, "day": 7}}
        days_aug = generate_rss.compute_days_since_release(aug_movie, now_ist=now_dec)
        self.assertGreater(days_aug, 45)

        past_script = short_voice_engine._fallback_script(
            "To Your Island",
            "Adventure, Fantasy",
            78,
            "A tale of a floating island.",
            "DONGHUA",
            is_movie=True,
            release_date="Released Aug 07, 2026",
            is_upcoming=False,
            days_since_release=days_aug,
        )
        self.assertEqual(past_script["series_badge"], "2026 CN MOVIE")
        self.assertNotIn("in theaters", past_script["beats"][-1]["display_text"].lower())
        self.assertIn("masterpiece", past_script["beats"][-1]["display_text"].lower())

        upcoming_script = short_voice_engine._fallback_script(
            "Future Film",
            "Action",
            85,
            "Coming soon.",
            "ANIME",
            is_movie=True,
            release_date="Releasing Mar 15, 2027",
            is_upcoming=True,
            days_since_release=-81,
        )
        self.assertIn("in theaters", upcoming_script["beats"][-1]["display_text"].lower())

    def test_r8_telegram_ist_cap_and_yt_ig_idempotency(self) -> None:
        """R8: Telegram IST cap (2 JP + 1 CN = 3) and per-platform YT/IG idempotency."""
        hist: dict = {}
        day = "2026-12-24"
        self.assertTrue(generate_rss.can_post_to_telegram(hist, category="jp_anime", date_ist=day, item_id=1))
        generate_rss.record_telegram_post(hist, category="jp_anime", date_ist=day, item_id=1, title="A")
        generate_rss.record_telegram_post(hist, category="jp_anime", date_ist=day, item_id=2, title="B")
        self.assertFalse(generate_rss.can_post_to_telegram(hist, category="jp_anime", date_ist=day, item_id=3))
        self.assertTrue(generate_rss.can_post_to_telegram(hist, category="cn_donghua", date_ist=day, item_id=4))
        generate_rss.record_telegram_post(hist, category="cn_donghua", date_ist=day, item_id=4, title="C")
        self.assertFalse(generate_rss.can_post_to_telegram(hist, category="cn_donghua", date_ist=day, item_id=5))

        # Per-platform idempotency: if youtube is done but instagram is not, only instagram uploads
        with tempfile.TemporaryDirectory() as td:
            reel_p = Path(td) / "reel.mp4"
            reel_p.write_bytes(b"0" * (600 * 1024))
            hist_p = Path(td) / "posted_history.json"
            hist_p.write_text(
                '{"_shorts_posts": {"2026-12-24": [{"id": 99, "category": "jp_anime", "title": "Test", '
                '"reel_file": "' + str(reel_p) + '", "youtube": true, "youtube_id": "yt123", '
                '"instagram": false, "instagram_id": ""}]}}',
                encoding="utf-8",
            )
            with (
                mock.patch.object(social_publisher, "run_quality_gate", create=True, return_value=(True, [])),
                mock.patch.object(social_publisher, "verify_reel_visuals", return_value=True),
                mock.patch.object(social_publisher, "upload_to_youtube") as m_yt,
                mock.patch.object(social_publisher, "wait_for_public_video", return_value=True),
                mock.patch.object(social_publisher, "upload_to_instagram", return_value="ig456") as m_ig,
                mock.patch("quality_gate.run_quality_gate", return_value=(True, [])),
            ):
                social_publisher.publish_daily_donghua(history_file=str(hist_p), date_iso="2026-12-24")
                m_yt.assert_not_called()
                m_ig.assert_called_once()

    def test_cover_selector_fullbleed_queued_records_and_failopen_upload(self) -> None:
        """Cover selector, 1080x1920 full-bleed cover, queued cover_file/cover_url, and fail-open YT/IG cover upload."""
        from PIL import ImageDraw

        def _textured_img(w: int, h: int, color_a: tuple[int, int, int], color_b: tuple[int, int, int]) -> Image.Image:
            im = Image.new("RGB", (w, h), color_a)
            dr = ImageDraw.Draw(im)
            for step in range(0, max(w, h), 24):
                dr.line([(0, step), (w, step // 2)], fill=color_b, width=6)
                dr.rectangle([step % w, (step * 2) % h, (step % w) + 18, ((step * 2) % h) + 18], fill=color_b)
            return im

        low_res = _textured_img(200, 280, (40, 60, 120), (220, 200, 180))
        wide_banner = _textured_img(1920, 600, (80, 40, 100), (240, 190, 90))
        portrait_hi = _textured_img(1000, 1420, (25, 35, 70), (245, 220, 130))

        best = generate_rss.select_best_cover_image([low_res, wide_banner, portrait_hi], prefer_portrait=True)
        self.assertIs(best, portrait_hi)

        with tempfile.TemporaryDirectory() as td:
            cover_out = Path(td) / "test_cover.jpg"
            generate_rss.build_fullbleed_cover(portrait_hi, str(cover_out))
            self.assertTrue(cover_out.exists())
            with Image.open(cover_out) as cov:
                self.assertEqual(cov.mode, "RGB")
                self.assertEqual(cov.size, (1080, 1920))
            self.assertEqual(
                quality_gate.validate_card_assets([str(cover_out)], expected_ratio=9.0 / 16.0),
                [],
            )

            # Verify queued Short records include cover_file and cover_url
            fake_media = {
                "id": 999001,
                "format": "TV",
                "countryOfOrigin": "JP",
                "title": {"english": "Cover Test Anime", "romaji": "Cover Test"},
                "synonyms": [],
                "genres": ["Action"],
                "averageScore": 88,
                "description": "A hero tests full-bleed cover generation.",
                "coverImage": {"extraLarge": "https://example.com/poster.jpg", "large": "https://example.com/large.jpg"},
                "bannerImage": "https://example.com/banner.jpg",
            }
            buf = __import__("io").BytesIO()
            portrait_hi.save(buf, format="JPEG")
            fake_jpg_bytes = buf.getvalue()

            class _FakeResp:
                def __init__(self, data: bytes) -> None:
                    self._data = data

                def read(self) -> bytes:
                    return self._data

                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

            def _fake_create_reel(s1, s2, mp4_path, **kwargs):
                Path(mp4_path).parent.mkdir(parents=True, exist_ok=True)
                Path(mp4_path).write_bytes(b"0" * (600 * 1024))
                self.assertTrue(kwargs.get("cover_frame_path"))
                self.assertTrue(Path(kwargs["cover_frame_path"]).exists())

            hist: dict = {}
            with (
                mock.patch.object(generate_rss, "REELS_DIR", td),
                mock.patch.object(generate_rss, "build_blocked_lock", return_value={"ids": set(), "titles": set(), "yt_titles": set()}),
                mock.patch.object(generate_rss, "fetch_jp_anime_for_shorts", return_value=[fake_media]),
                mock.patch.object(generate_rss, "save_history"),
                mock.patch.object(generate_rss.urllib.request, "urlopen", side_effect=lambda *a, **kw: _FakeResp(fake_jpg_bytes)),
                mock.patch.object(generate_rss, "create_reel_video", side_effect=_fake_create_reel),
            ):
                queued = generate_rss.prepare_daily_jp_anime_shorts(hist)
            self.assertEqual(len(queued), 1)
            self.assertTrue(queued[0]["cover_file"].endswith("_cover.jpg"))
            self.assertTrue(queued[0]["cover_url"].startswith(generate_rss.RAW_BASE))
            self.assertTrue(queued[0]["cover_url"].endswith("_cover.jpg"))

            # Verify fail-open YouTube thumbnails.set failure does not break publish status
            fake_mp4 = Path(td) / "short.mp4"
            fake_mp4.write_bytes(b"0" * 1024)
            fake_yt = mock.MagicMock()
            fake_insert_req = mock.MagicMock()
            fake_insert_req.next_chunk.return_value = (None, {"id": "yt_cov_123"})
            fake_yt.videos.return_value.insert.return_value = fake_insert_req
            fake_yt.thumbnails.return_value.set.return_value.execute.side_effect = RuntimeError("403 forbidden")

            fake_google_creds = mock.MagicMock()
            fake_discovery = mock.MagicMock()
            fake_discovery.build.return_value = fake_yt
            fake_http = mock.MagicMock()
            fake_modules = {
                "google.oauth2.credentials": fake_google_creds,
                "googleapiclient": mock.MagicMock(),
                "googleapiclient.discovery": fake_discovery,
                "googleapiclient.http": fake_http,
            }

            with (
                mock.patch.dict(
                    "os.environ",
                    {"YT_CLIENT_ID": "cid", "YT_CLIENT_SECRET": "csec", "YT_REFRESH_TOKEN": "rtok"},
                    clear=False,
                ),
                mock.patch.dict(sys.modules, fake_modules),
            ):
                vid = social_publisher.upload_to_youtube(
                    str(fake_mp4),
                    {"title": "Cover Test Anime", "category": "jp_anime", "cover_file": str(cover_out)},
                )
            self.assertEqual(vid, "yt_cov_123")
            fake_yt.thumbnails.return_value.set.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
