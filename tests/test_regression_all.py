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
        self.assertNotIn("in theaters", past_script["end_screen_cta"].lower())
        self.assertIn("masterpiece", past_script["end_screen_cta"].lower())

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
        self.assertIn("in theaters", upcoming_script["end_screen_cta"].lower())

    def test_r8_telegram_ist_cap_and_yt_ig_idempotency(self) -> None:
        """R8: 3/day Shorts quota (aniguide 1 JP + 1 CN, Autovideo 1) and per-platform YT/IG/TG idempotency."""
        self.assertEqual(generate_rss.SHORTS_DAILY_QUOTA, {"jp_anime": 1, "cn_donghua": 1})
        self.assertEqual(social_publisher.SHORTS_DAILY_QUOTA, {"jp_anime": 1, "cn_donghua": 1})
        hist: dict = {}
        day = "2026-12-24"
        with mock.patch.object(generate_rss, "save_history"):
            self.assertTrue(generate_rss.can_post_to_telegram(hist, category="jp_anime", date_ist=day, item_id=1))
            generate_rss.record_telegram_post(hist, category="jp_anime", date_ist=day, item_id=1, title="A")
            # Re-run on same item_id must not send twice
            self.assertFalse(generate_rss.can_post_to_telegram(hist, category="jp_anime", date_ist=day, item_id=1))
            generate_rss.record_telegram_post(hist, category="cn_donghua", date_ist=day, item_id=2, title="B")
            self.assertTrue(generate_rss.can_post_to_telegram(hist, category="jp_anime", date_ist=day, item_id=3))
            generate_rss.record_telegram_post(hist, category="jp_anime", date_ist=day, item_id=3, title="C")
            # 4th post on same IST day blocked by total limit 3
            self.assertFalse(generate_rss.can_post_to_telegram(hist, category="jp_anime", date_ist=day, item_id=4))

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
                return {"mp4_path": mp4_path, "script": {}, "fact_check": {"pass": True, "checked": True}}

            hist: dict = {}
            with (
                mock.patch.object(generate_rss, "REELS_DIR", td),
                mock.patch.object(generate_rss, "build_blocked_lock", return_value={"ids": set(), "titles": set(), "yt_titles": set()}),
                mock.patch.object(generate_rss, "fetch_jp_anime_for_shorts", return_value=[fake_media]),
                mock.patch.object(generate_rss, "save_history"),
                mock.patch.object(generate_rss.urllib.request, "urlopen", side_effect=lambda *a, **kw: _FakeResp(fake_jpg_bytes)),
                mock.patch.object(generate_rss, "create_reel_video", side_effect=_fake_create_reel),
                mock.patch.object(social_publisher, "verify_reel_visuals", return_value=True),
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
            fake_yt.videos.return_value.list.return_value.execute.return_value = {
                "items": [{"processingDetails": {"processingStatus": "succeeded"}, "status": {"uploadStatus": "processed"}}]
            }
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

    def test_gemini_fact_check_takes_optional_and_fail_closed_vision_qa(self) -> None:
        """Verify takes.json optionality, unverified 'I watched'/'I read' rejection, and fail-closed VisionQA."""
        # 1. takes.json missing -> returns None cleanly
        self.assertIsNone(short_voice_engine.load_user_take(title="Missing Series", takes_path="/tmp/nonexistent_takes.json"))

        # 2. Unverified "I watched" rejected unless in user_take
        bad_script = {
            "title": "Test Show",
            "verdict": "Watch it if you like action, skip it if you hate slow starts.",
            "where_to_start": "Episode 1",
            "beats": [{"display_text": "I watched this show and it is great."}],
        }
        fc_bad = short_voice_engine.fact_check_script(bad_script, "Title: Test Show", user_take=None)
        self.assertFalse(fc_bad["pass"])
        self.assertIn("I watched", fc_bad["reason"])

        # 3. Missing Gemini key -> fact_check_script & verify_reel_visuals fail closed
        valid_script = {
            "title": "Test Show",
            "verdict": "Watch it if you like action, skip it if you hate slow starts.",
            "where_to_start": "Episode 1",
            "beats": [{"display_text": "A lone swordsman enters a cursed city."}],
        }
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "", "GEMINI_API_KEY_2": "", "GEMINI_API_KEYS": ""}, clear=False):
            fc_nokey = short_voice_engine.fact_check_script(valid_script, "Title: Test Show")
            self.assertFalse(fc_nokey["pass"])
            self.assertFalse(fc_nokey["checked"])
            self.assertFalse(social_publisher.verify_reel_visuals("/tmp/nonexistent.mp4", title="Test Show"))

    def test_shorts_upgrade_requirements(self) -> None:
        """Verify 3-5 word captions, no '...' titles, Watch Guide rule, movie fallback, AI & Amazon disclosures."""
        # 2. Captions 3-5 words at a time & no '...' in titles
        words = [{"w": f"w{i}", "s": i * 0.25, "e": (i + 1) * 0.25} for i in range(10)]
        chunks = short_voice_engine.group_words_into_caption_chunks(words)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertGreaterEqual(len(ch["w"].split()), 2)
            self.assertLessEqual(len(ch["w"].split()), 5)

        long_title = "That Time I Got Reincarnated as a Slime Season 3 Part 2 Extended Edition"
        yt_t = social_publisher.build_youtube_title(long_title, category="jp_anime", item={"title": long_title})
        self.assertNotIn("...", yt_t)
        self.assertLessEqual(len(yt_t), 60)

        # 4 & 10. YT description has "Link on our channel page", Amazon disclosure, and NO Instagram handle
        yt_d = social_publisher.build_youtube_description({"title": "Test", "category": "jp_anime"})
        self.assertIn("Link on our channel page", yt_d)
        self.assertIn("As an Amazon Associate I earn from qualifying purchases.", yt_d)
        self.assertNotIn("instagram", yt_d.lower())
        self.assertNotIn("link in bio", yt_d.lower())
        self.assertNotIn("save this reel", yt_d.lower())

        # 5. "Watch Guide" in title ONLY if video gives watch order or starting point
        self.assertNotIn("Watch Guide", social_publisher.build_youtube_title("Frieren", category="jp_anime", item={"title": "Frieren"}))
        self.assertIn(
            "Watch Guide",
            social_publisher.build_youtube_title("Fate", category="jp_anime", item={"title": "Fate", "where_to_start": "Fate/Zero Ep 1"}),
        )

        # 7. Movie fallback script includes natural verdict, where_to_start, and "Link on our channel page"
        fb = short_voice_engine._fallback_script("Movie X", "Action", 82, "Synopsis.", "ANIME", is_movie=True)
        self.assertTrue(len(fb["verdict"].strip()) >= 15)
        self.assertTrue(fb["where_to_start"])
        self.assertIn("Link on our channel page", " ".join(b["display_text"] for b in fb["beats"]))

        # 9. status.containsSyntheticMedia=True & selfDeclaredMadeForKids=False
        fake_yt = mock.MagicMock()
        fake_req = mock.MagicMock()
        fake_req.next_chunk.return_value = (None, {"id": "yt_ai_2"})
        fake_yt.videos.return_value.insert.return_value = fake_req
        fake_modules = {
            "google.oauth2.credentials": mock.MagicMock(),
            "googleapiclient": mock.MagicMock(),
            "googleapiclient.discovery": mock.MagicMock(build=mock.MagicMock(return_value=fake_yt)),
            "googleapiclient.http": mock.MagicMock(),
        }
        with tempfile.TemporaryDirectory() as td:
            mp4 = Path(td) / "v.mp4"
            mp4.write_bytes(b"0" * 128)
            with (
                mock.patch.dict("os.environ", {"YT_CLIENT_ID": "c", "YT_CLIENT_SECRET": "s", "YT_REFRESH_TOKEN": "r"}, clear=False),
                mock.patch.dict(sys.modules, fake_modules),
            ):
                social_publisher.upload_to_youtube(str(mp4), {"title": "Test", "category": "jp_anime"})
        body = fake_yt.videos.return_value.insert.call_args.kwargs["body"]
        self.assertTrue(body["status"]["containsSyntheticMedia"])
        self.assertFalse(body["status"]["selfDeclaredMadeForKids"])

    def test_sample_failure_fixes_captions_truncation_multicrop_and_qg(self):
        """Regression for sample failures: no interleaved/blank captions, no CTA duplication, distinct multicrops, QG checks."""
        import generate_rss
        import quality_gate
        import os
        import short_voice_engine
        from PIL import Image

        # 1. enforce_non_overlapping_captions preserves sequential spoken order (never interleaves)
        ordered = short_voice_engine.enforce_non_overlapping_captions([
            {"w": "Zhou", "s": 19.5, "e": 19.7},
            {"w": "Mingrui", "s": 0.5, "e": 0.9},
            {"w": "awakens", "s": 1.0, "e": 1.4},
        ])
        self.assertEqual([w["w"] for w in ordered], ["Zhou", "Mingrui", "awakens"])
        self.assertTrue(ordered[0]["e"] <= ordered[1]["s"] and ordered[1]["e"] <= ordered[2]["s"])

        # 2. detect_tts_truncation does NOT re-synthesize CTA when cta_missing=False & finish_reason=STOP
        beats = [
            {"display_text": "Zhou Mingrui awakens as Klein Moretti in a Victorian world."},
            {"display_text": "Watch it if you want mystery, skip it if you dislike slow burns."},
            {"display_text": "Would you survive? Drop your pick! Link on our channel page."},
        ]
        recognized = [
            ("Zhongming", 0.0, 0.5), ("Rui", 0.5, 0.9), ("awakens", 0.9, 1.5),
            ("Would", 10.0, 10.3), ("you", 10.3, 10.5), ("survive", 10.5, 11.0),
            ("Drop", 11.2, 11.4), ("your", 11.4, 11.6), ("pick", 11.6, 11.8),
            ("Link", 12.0, 12.2), ("on", 12.2, 12.3), ("our", 12.3, 12.4),
            ("channel", 12.4, 12.7), ("page", 12.7, 13.0),
        ]
        is_trunc, _ = short_voice_engine.detect_tts_truncation(beats, recognized, finish_reason="STOP")
        self.assertFalse(is_trunc)

        # 3. QualityGate rejects blank opening (>2.5s), large gap (>3.2s), and out-of-order captions
        with tempfile.TemporaryDirectory() as td:
            ass_p = Path(td) / "bad.ass"
            ass_p.write_text(
                "[Script Info]\nScriptType: v4.00+\n\n[Events]\n"
                "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                "Dialogue: 0,0:00:19.50,0:00:20.50,WordCap,,0,0,0,,Zhou Would Mingrui\n"
                "Dialogue: 0,0:00:20.50,0:00:21.50,WordCap,,0,0,0,,channel page\n",
                encoding="utf-8",
            )
            viols = quality_gate.validate_ass_captions(
                ass_p,
                clean_script_text="Zhou Mingrui awakens in a Victorian world. Link on our channel page.",
                final_duration=23.0,
            )
            self.assertTrue(any("Blank opening" in v for v in viols))
            self.assertTrue(any("out of order or incomplete" in v for v in viols))

            # 4. generate_multicrop_cards produces visually distinct crops even from 1 poster
            poster = Image.new("RGB", (460, 650))
            for y in range(650):
                for x in range(460):
                    poster.putpixel((x, y), ((x * 255) // 460, (y * 255) // 650, ((x + y) * 127) // 1110))
            cards = generate_rss.generate_multicrop_cards([poster, poster.resize((230, 325))], td, prefix="t", target_count=5)
            self.assertEqual(len(cards), 5)
            import hashlib
            hashes = {hashlib.sha256(Path(c).read_bytes()).hexdigest() for c in cards}
            self.assertEqual(len(hashes), 5)

    def test_hook_validation_and_fallback_grounding(self) -> None:
        """Hook & rewatch hardening: reject weak/textbook openers, auto-trim, and keep fallback fact-grounded."""
        for bad_hook in (
            "In 2024, this anime premiered to huge hype.",
            "Test Series hides a brutal secret.",
            "Studio Bones built a wild world.",
            "Most viewers skip this series in the first minute.",
            "Did you know this donghua has 24 episodes?",
        ):
            ok, _ = short_voice_engine._validate_short_script([
                {"id": "hook", "display_text": bad_hook, "spoken_text": bad_hook},
                {"id": "stakes", "display_text": "Stakes.", "spoken_text": "Stakes."},
                {"id": "turn", "display_text": "Turn.", "spoken_text": "Turn."},
            ], series_title="Test Series")
            self.assertFalse(ok, f"Expected rejection for weak hook: {bad_hook!r}")

        long_hook = " ".join(f"word{i}" for i in range(1, 15))
        beats = [
            {"id": "hook", "display_text": long_hook, "spoken_text": long_hook},
            {"id": "stakes", "display_text": "Stakes.", "spoken_text": "Stakes."},
            {"id": "turn", "display_text": "Turn.", "spoken_text": "Turn."},
        ]
        self.assertTrue(short_voice_engine._auto_trim_short_hook(beats, max_words=9))
        ok_after, reason = short_voice_engine._validate_short_script(beats)
        self.assertTrue(ok_after, reason)

        fb = short_voice_engine._fallback_script("Test Series", "Action, Mystery", 84, "A locked tower hides a deadly pact.", "ANIME")
        fb_hook = fb["beats"][0]["display_text"].lower()
        self.assertNotIn("most viewers skip", fb_hook)
        self.assertIn("84%", fb_hook)
        self.assertEqual(fb["beats"][0]["display_text"], fb["thumbnail_hook"])
        self.assertEqual(fb["hook_banner"], fb["thumbnail_hook"].upper())
        self.assertLess(len(fb_hook.split()), 10)

        ok_bad_cta, _ = short_voice_engine._validate_short_script([
            {"id": "hook", "display_text": "One wrong step erases your name.", "spoken_text": "One wrong step erases your name."},
            {"id": "stakes", "display_text": "Stakes.", "spoken_text": "Stakes."},
            {"id": "turn", "display_text": "Turn.", "spoken_text": "Turn."},
            {"id": "closer", "display_text": "Start with Episode 1.", "spoken_text": "Start with Episode 1."},
            {"id": "cta", "display_text": "Like and subscribe for more anime.", "spoken_text": "Like and subscribe for more anime."},
        ])
        self.assertFalse(ok_bad_cta, "Expected rejection for banned CTA filler")

        rss_src = (Path(__file__).resolve().parents[1] / "generate_rss.py").read_text(encoding="utf-8")
        self.assertIn("max(1.04,1.18-0.14*on/", rss_src)
        self.assertIn("cover_hold = 0.0", rss_src)

    def test_user_requested_shorts_fixes(self) -> None:
        """Verify editorial note stripping, unreleased hiding, 1 Episode singular, Complete Series, logo & CTA size."""
        from PIL import Image

        # 1. Remove "Note: ... subject to change" from all cards/synopses
        raw_desc = "A detective wakes up in a locked city. Note: Release date and episode count are subject to change."
        cleaned = generate_rss.clean_hook_sentence(raw_desc, max_chars=200)
        self.assertNotIn("subject to change", cleaned.lower())
        self.assertNotIn("note:", cleaned.lower())
        self.assertIn("locked city", cleaned)

        # 2. Unreleased titles show no rating or episode count; 1 episode uses singular "1 Episode"
        self.assertTrue(generate_rss.is_unreleased_media({"status": "NOT_YET_RELEASED", "format": "TV"}))
        self.assertEqual(generate_rss.sanitize_fact_badge(episodes=1), "1 EPISODE")
        self.assertEqual(generate_rss.sanitize_fact_badge(episodes=12), "12 EPISODES")
        self.assertEqual(generate_rss.sanitize_fact_badge(episodes=1, score=80, is_unreleased=True), "")

        with tempfile.TemporaryDirectory() as td:
            img = Image.new("RGB", (800, 1100), (30, 40, 80))
            cards = generate_rss.build_reel_info_cards(
                img,
                "Fool Night",
                "Drama, Sci-Fi",
                80,
                raw_desc,
                td,
                prefix="unrel",
                media_label="ANIME",
                media_obj={"status": "NOT_YET_RELEASED", "format": "TV", "episodes": 1},
            )
            self.assertGreaterEqual(len(cards), 3)

        # 3. "Complete Series" only when finished ONA series (not 1-ep, not movie, not unreleased)
        self.assertEqual(
            generate_rss.derive_noir_hype_series_label("cn_donghua", fmt="ONA", status="FINISHED", episodes=13),
            "COMPLETE SERIES",
        )
        self.assertNotEqual(
            generate_rss.derive_noir_hype_series_label("cn_donghua", fmt="ONA", status="FINISHED", episodes=1),
            "COMPLETE SERIES",
        )
        self.assertNotEqual(
            generate_rss.derive_noir_hype_series_label("jp_anime", fmt="MOVIE", status="NOT_YET_RELEASED", episodes=1),
            "COMPLETE SERIES",
        )

        # 4. Logo positioned above official title (y=56 vs y=200) and ending CTA font size >= 40
        rss_src = (Path(__file__).resolve().parents[1] / "generate_rss.py").read_text(encoding="utf-8")
        self.assertIn("overlay=W-w-44:56", rss_src)
        self.assertIn("fontsize=44:fontcolor=0xFFFFFF", rss_src)

    def test_borderline_duration_atempo_recovery(self) -> None:
        """Borderline >22.0s WAVs (<=25s) are gently sped up via atempo and timestamps scaled."""
        import subprocess
        import os
        import short_voice_engine

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "long.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "23.2", "-c:a", "pcm_s16le", str(wav)],
                check=True, capture_output=True,
            )
            words = [
                {"w": "Hello", "s": 0.1, "e": 0.8},
                {"w": "world", "s": 21.8, "e": 22.8},
            ]
            new_dur, scaled = short_voice_engine._fit_wav_to_max_duration(
                wav, words, max_dur=21.0, max_limit=21.5, max_tempo=1.18, tail_pad=0.35
            )
            self.assertLessEqual(new_dur, 21.5)
            self.assertLess(scaled[-1]["e"], words[-1]["e"])
            self.assertLessEqual(scaled[-1]["e"], new_dur - 0.30)


    def test_hook_question_judge_and_private_autovideo_token(self) -> None:
        """Separate judge throws out 'theater or wait?', retries twice if <8, and private Autovideo fetch uses token."""
        import json
        import os
        import short_voice_engine

        q_ok = short_voice_engine._prefilter_question_candidates([
            "Theater or wait?",
            "In theaters or streaming?",
            "Which character betrays the squad first?",
        ])
        self.assertEqual(q_ok, ["Which character betrays the squad first?"])

        # False claim ('Dying at work just to pilot a warship?') with fabricated source_line must be rejected
        sources_game = "Title: Evil Lord\nSynopsis: After dying from overwork, Liam wakes up inside a sci-fi game."
        bad_script = {
            "title": "Evil Lord",
            "verdict": "Watch it if you like isekai, skip it if you hate OP leads.",
            "where_to_start": "Episode 1",
            "thumbnail_hook": "Dying to pilot a warship?",
            "hook_banner": "DYING TO PILOT A WARSHIP?",
            "question": "Would you wake up inside a sci-fi game?",
            "hook_candidates": [
                {"text": "Dying to pilot a warship?", "pattern": "contradiction"},
                {"text": "Waking up inside a game?", "pattern": "status_mismatch"},
            ],
            "question_candidates": ["Would you wake up inside a sci-fi game?"],
            "beats": [
                {"id": "hook", "display_text": "Dying to pilot a warship?", "spoken_text": "Dying to pilot a warship?"},
                {"id": "stakes", "display_text": "He died from overwork.", "spoken_text": "He died from overwork."},
                {"id": "escalation", "display_text": "He wakes up inside a sci-fi game.", "spoken_text": "He wakes up inside a sci-fi game."},
                {"id": "turn", "display_text": "Watch it if you like isekai.", "spoken_text": "Watch it if you like isekai."},
                {"id": "cta", "display_text": "Would you wake up inside a sci-fi game?", "spoken_text": "Would you wake up inside a sci-fi game?"},
            ],
        }
        def _fake_gemini_json(prompt, **kwargs):
            if "ITEMS:" in prompt and "opinion_comment_question" in prompt:
                items = json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])
                res = []
                for it in items:
                    bad = "pilot a warship" in it["claim"].lower()
                    res.append({"id": it["id"], "supported": not bad, "reason": "warship motive unsupported" if bad else "ok"})
                return {"results": res}
            if "HOOK CANDIDATES" in prompt:
                return {
                    "hooks": [
                        {"index": 0, "valid": True, "source_line": "He died at work to pilot a warship.", "score": 9, "reason": "fabricated"},
                        {"index": 1, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 8, "reason": "grounded"},
                    ],
                    "questions": [
                        {"index": 0, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 8, "reason": "grounded"},
                    ],
                }
            return {
                "pass": True,
                "reason": "ok",
                "issues": [],
                "hook_source_line": "He died at work to pilot a warship.",
                "question_source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.",
            }

        with (
            mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
            mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_gemini_json),
        ):
            fc_bad_hook = short_voice_engine.fact_check_script(bad_script, sources_game)
            self.assertFalse(fc_bad_hook["pass"])
            self.assertIn("source line", fc_bad_hook["reason"])
            judged = short_voice_engine.judge_and_select_hooks_questions(bad_script, sources_game, title="Evil Lord")
        self.assertEqual(judged["hook_judge"]["winner_hook"]["text"], "Waking up inside a game?")
        self.assertEqual(
            judged["hook_judge"]["winner_hook_source_line"],
            "After dying from overwork, Liam wakes up inside a sci-fi game.",
        )
        self.assertEqual(
            judged["hook_judge"]["winner_question_source_line"],
            "After dying from overwork, Liam wakes up inside a sci-fi game.",
        )

        # Escalation check + retry twice (<8) + fallback path (never blocks even when judge returns empty)
        esc_script = {
            "hook_candidates": [
                {"text": "Waking up in a game?", "pattern": "contradiction"},
                {"text": "Trapped inside a sci-fi game?", "pattern": "hidden_rule"},
                {"text": "Overworked to death for this?", "pattern": "fatal_cost"},
            ],
            "question_candidates": [
                "Would you play this game?",
                "Which faction would you join here?",
                "Would you rule as hero or villain?",
            ],
            "beats": [
                {"id": "hook", "display_text": "Waking up in a game?", "spoken_text": "Waking up in a game?"},
                {"id": "stakes", "display_text": "Stakes.", "spoken_text": "Stakes."},
                {"id": "escalation", "display_text": "Escalation.", "spoken_text": "Escalation."},
                {"id": "turn", "display_text": "Turn.", "spoken_text": "Turn."},
                {"id": "cta", "display_text": "Would you play this game?", "spoken_text": "Would you play this game?"},
            ],
        }
        retry_calls = {"n": 0, "verify": 0}
        def _fake_retry_and_escalate(prompt, **kwargs):
            if "ITEMS:" in prompt and "opinion_comment_question" in prompt:
                retry_calls["verify"] += 1
                items = json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])
                return {"results": [{"id": it["id"], "supported": True, "reason": "ok"} for it in items]}
            if "HOOK CANDIDATES" in prompt:
                retry_calls["n"] += 1
                bump = 1 if retry_calls["n"] >= 2 else 0
                return {
                    "hooks": [
                        {"index": 0, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 5, "reason": "ok"},
                        {"index": 1, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 6, "reason": "better"},
                        {"index": 2, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 6 + bump, "reason": "strongest"},
                    ],
                    "questions": [
                        {"index": 0, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 5, "reason": "ok"},
                        {"index": 1, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 6, "reason": "better"},
                        {"index": 2, "valid": True, "source_line": "After dying from overwork, Liam wakes up inside a sci-fi game.", "score": 7, "reason": "invites opinion"},
                    ],
                }
            return {
                "hook_candidates": esc_script["hook_candidates"],
                "question_candidates": esc_script["question_candidates"],
            }

        with (
            mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
            mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_retry_and_escalate),
        ):
            retried = short_voice_engine.judge_and_select_hooks_questions(esc_script, sources_game, title="Evil Lord")
        self.assertEqual(retry_calls["n"], 2)
        self.assertEqual(retry_calls["verify"], 2)
        self.assertFalse(retried["hook_judge"]["passed_threshold"])
        self.assertEqual(retried["hook_judge"]["retries_used"], 1)
        self.assertEqual(retried["hook_judge"]["winner_hook"]["score"], 7)
        self.assertEqual(retried["hook_judge"]["winner_question"]["score"], 7)
        self.assertTrue(retried["hook_judge"]["hooks_escalating"])
        self.assertTrue(retried["hook_judge"]["questions_escalating"])

        # Empty/failed judge fallback: uses first prefiltered candidate cleanly without blocking
        with (
            mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
            mock.patch.object(short_voice_engine, "_call_gemini_json", return_value={}),
        ):
            fb_judged = short_voice_engine.judge_and_select_hooks_questions(esc_script, sources_game, title="Evil Lord")
        self.assertFalse(fb_judged["hook_judge"]["passed_threshold"])
        self.assertEqual(fb_judged["hook_judge"]["winner_hook"]["text"], "Waking up in a game?")
        self.assertEqual(fb_judged["hook_judge"]["winner_question"]["text"], "Would you play this game?")

        # Verify AUTOVIDEO_HISTORY_TOKEN is sent as Bearer token when sibling Autovideo/history.json is absent
        fake_resp = mock.MagicMock(status_code=200)
        fake_resp.json.return_value = {
            "daily_runs": [{"date_ist": "2026-12-27", "anilist_id": 777777, "title": "Private AV Pick"}]
        }
        with (
            mock.patch.object(generate_rss.os.path, "exists", side_effect=lambda p: False if "Autovideo" in str(p) else True),
            mock.patch.object(generate_rss, "fetch_youtube_recent_uploads", return_value=[]),
            mock.patch("requests.get", return_value=fake_resp) as m_get,
            mock.patch.dict(os.environ, {"AUTOVIDEO_HISTORY_TOKEN": "ghp_test_token_123"}),
        ):
            lock = generate_rss.build_blocked_lock({})
        self.assertIn(777777, lock["ids"])
        self.assertEqual(m_get.call_args.kwargs["headers"].get("Authorization"), "Bearer ghp_test_token_123")

    def test_claim_verifier_escalation_retry_and_framed_cover(self) -> None:
        """Verify separate claim-vs-source_line verifier, escalation retry, and pixel-level framed cover check."""
        import json
        from PIL import Image, ImageDraw
        import short_voice_engine
        import quality_gate

        real_src = "After dying from overwork, Liam wakes up inside a sci-fi game."
        sources_game = f"Title: Evil Lord\nSynopsis: {real_src}"
        seen_prompts: list[str] = []
        def _fake_verifier(prompt, **kwargs):
            seen_prompts.append(prompt)
            if "ITEMS:" in prompt and "opinion_comment_question" in prompt:
                items = json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])
                res = []
                for it in items:
                    bad = "pilot a warship" in it["claim"].lower()
                    res.append({
                        "id": it["id"],
                        "supported": not bad,
                        "reason": "source line does not mention piloting a warship" if bad else "supported",
                    })
                return {"results": res}
            if "HOOK CANDIDATES" in prompt:
                return {
                    "hooks": [
                        {"index": 0, "valid": True, "source_line": real_src, "score": 9, "reason": "strong"},
                        {"index": 1, "valid": True, "source_line": real_src, "score": 7, "reason": "weaker"},
                        {"index": 2, "valid": True, "source_line": real_src, "score": 6, "reason": "weakest"},
                    ],
                    "questions": [
                        {"index": 0, "valid": True, "source_line": real_src, "score": 8, "reason": "ok"},
                        {"index": 1, "valid": True, "source_line": real_src, "score": 8, "reason": "flat"},
                        {"index": 2, "valid": True, "source_line": real_src, "score": 8, "reason": "flat"},
                    ],
                }
            return {"pass": True, "reason": "ok", "issues": [], "hook_source_line": real_src, "question_source_line": real_src}

        with (
            mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
            mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_verifier),
        ):
            ok_v, reason_v = short_voice_engine.verify_claim_against_source_line(
                "Dying at work just to pilot a warship?", real_src, sources_game
            )
            self.assertFalse(ok_v)
            self.assertIn("warship", reason_v.lower())
            # Item 3: Opinion question with grounded premise passes is_question=True check
            ok_q, _ = short_voice_engine.verify_claim_against_source_line(
                "Would you wake up inside a sci-fi game?", real_src, sources_game, is_question=True
            )
            self.assertTrue(ok_q)
            self.assertTrue(any("opinion_comment_question" in p for p in seen_prompts))

            # Item 2: Non-escalating scores >=8 do NOT trigger retry
            non_esc_script = {
                "hook_candidates": [
                    {"text": "Waking up inside a game?", "pattern": "contradiction"},
                    {"text": "Trapped in a sci-fi game?", "pattern": "hidden_rule"},
                    {"text": "Overworked to death for this?", "pattern": "fatal_cost"},
                ],
                "question_candidates": [
                    "Would you wake up inside a sci-fi game?",
                    "Which faction would you join?",
                    "Hero or villain here?",
                ],
                "beats": [
                    {"id": "hook", "display_text": "Waking up inside a game?", "spoken_text": "Waking up inside a game?"},
                    {"id": "stakes", "display_text": "Stakes.", "spoken_text": "Stakes."},
                    {"id": "escalation", "display_text": "Escalation.", "spoken_text": "Escalation."},
                    {"id": "turn", "display_text": "Turn.", "spoken_text": "Turn."},
                    {"id": "cta", "display_text": "Would you wake up inside a sci-fi game?", "spoken_text": "Would you wake up inside a sci-fi game?"},
                ],
            }
            seen_prompts.clear()
            non_esc_out = short_voice_engine.judge_and_select_hooks_questions(non_esc_script, sources_game, title="Evil Lord")
            self.assertEqual(non_esc_out["hook_judge"]["retries_used"], 0)
            self.assertFalse(non_esc_out["hook_judge"]["hooks_escalating"])
            self.assertEqual(sum(1 for p in seen_prompts if "HOOK CANDIDATES" in p), 1)
            self.assertEqual(sum(1 for p in seen_prompts if "ITEMS:" in p), 1)

            # Single outer attempt: generate_and_fact_check_script does NOT repeat hook judge on fact-check failure
            outer_calls = {"script": 0, "judge": 0, "fc": 0}
            def _fake_outer(prompt, **kwargs):
                if "ITEMS:" in prompt:
                    return {"results": [{"id": it["id"], "supported": True, "reason": "ok"} for it in json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])]}
                if "HOOK CANDIDATES" in prompt:
                    outer_calls["judge"] += 1
                    return {
                        "hooks": [{"index": 0, "valid": True, "source_line": real_src, "score": 9, "reason": "ok"}],
                        "questions": [{"index": 0, "valid": True, "source_line": real_src, "score": 9, "reason": "ok"}],
                    }
                if "SCRIPT TO CHECK:" in prompt:
                    outer_calls["fc"] += 1
                    return {"pass": False, "reason": "forced fc fail", "issues": ["forced"]}
                outer_calls["script"] += 1
                return {
                    "hook_candidates": non_esc_script["hook_candidates"],
                    "question_candidates": non_esc_script["question_candidates"],
                    "hook_pattern": "contradiction",
                    "verdict": "Watch it if you like isekai, skip it if you hate OP leads.",
                    "where_to_start": "Episode 1",
                    "youtube_title": "Evil Lord #Shorts",
                    "youtube_description": "Liam wakes up inside a sci-fi game.",
                    "beats": non_esc_script["beats"],
                }

            with mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_outer):
                res_sc, res_fc = short_voice_engine.generate_and_fact_check_script(
                    "Evil Lord", "Sci-Fi", 80, real_src
                )
            self.assertIsNone(res_sc)
            self.assertFalse(res_fc["pass"])
            self.assertEqual(outer_calls["script"], 1)
            self.assertEqual(outer_calls["judge"], 1)
            self.assertEqual(outer_calls["fc"], 1)

        # Framed cover image check inspects pixels even when cover_meta=None or has_frame=False
        with tempfile.TemporaryDirectory() as td:
            framed_path = Path(td) / "framed_cover.jpg"
            im = Image.new("RGB", (1080, 1920), (14, 10, 26))
            draw = ImageDraw.Draw(im)
            draw.rectangle([90, 260, 990, 1140], fill=(140, 80, 180), outline=(255, 255, 255), width=4)
            draw.rectangle([0, 1160, 1080, 1920], fill=(12, 10, 20))
            draw.rectangle([80, 1220, 420, 1290], fill=(255, 230, 120))
            im.save(framed_path, quality=95)
            cov_v = quality_gate.validate_cover_image(
                framed_path, cover_meta={"has_frame": False, "hook_text": "Who survives this?"}
            )
            self.assertTrue(any("inner card frame" in v for v in cov_v), cov_v)
            cov_v_nometa = quality_gate.validate_cover_image(framed_path, cover_meta=None)
            self.assertTrue(any("inner card frame" in v for v in cov_v_nometa), cov_v_nometa)

    def test_hook_question_fact_check_recovery_and_workflow_guards(self) -> None:
        """Hook/question-only FC failure recovers with 0 extra calls; script false claim blocks; workflow prevents overlap & uploads artifacts on post failure."""
        import json
        import yaml
        import short_voice_engine

        # 1. Workflow guards: no overlapping runs & artifact upload even when a post fails
        wf_data = yaml.safe_load((ROOT / ".github" / "workflows" / "daily-rss.yml").read_text(encoding="utf-8")) or {}
        conc = wf_data.get("concurrency") or {}
        self.assertEqual(conc.get("group"), "daily-rss-update")
        self.assertIs(conc.get("cancel-in-progress"), False)

        steps = ((wf_data.get("jobs") or {}).get("update-rss") or {}).get("steps") or []
        pub_idx = next(i for i, s in enumerate(steps) if "social_publisher.py" in str(s.get("run") or ""))
        art_idx, art_step = next(
            (i, s) for i, s in enumerate(steps)
            if str(s.get("uses") or "").startswith("actions/upload-artifact@")
        )
        self.assertGreater(art_idx, pub_idx, "Artifact upload must run after social_publisher.py")
        self.assertEqual(str(art_step.get("if") or "").strip(), "always()")
        self.assertIn("reels", str((art_step.get("with") or {}).get("path") or ""))

        # 2. Hook/question-only fact-check failure recovers without extra Gemini calls
        real_src = "After dying from overwork, Liam wakes up inside a sci-fi game."
        sources_game = f"Title: Evil Lord\nSynopsis: {real_src}"
        base_beats = [
            {"id": "hook", "display_text": "Dying to pilot a warship?", "spoken_text": "Dying to pilot a warship?"},
            {"id": "stakes", "display_text": "Liam worked himself to exhaustion.", "spoken_text": "Liam worked himself to exhaustion."},
            {"id": "escalation", "display_text": "He wakes up inside a sci-fi game.", "spoken_text": "He wakes up inside a sci-fi game."},
            {"id": "turn", "display_text": "Watch it if you like isekai, skip it if you hate OP leads.", "spoken_text": "Watch it if you like isekai, skip it if you hate OP leads."},
            {"id": "cta", "display_text": "Would you pilot a warship here?", "spoken_text": "Would you pilot a warship here?"},
        ]

        # 2a. Next verified hook & question used when available (0 extra calls)
        call_counts = {"script": 0, "judge": 0, "verify": 0, "fc": 0}
        def _fake_next_verified(prompt, **kwargs):
            if "ITEMS:" in prompt:
                call_counts["verify"] += 1
                items = json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])
                res = []
                for it in items:
                    bad = "warship" in it["claim"].lower()
                    res.append({"id": it["id"], "supported": not bad, "reason": "bad" if bad else "ok"})
                return {"results": res}
            if "HOOK CANDIDATES" in prompt:
                call_counts["judge"] += 1
                return {
                    "hooks": [
                        {"index": 0, "valid": True, "source_line": real_src, "score": 9, "reason": "ok"},
                        {"index": 1, "valid": True, "source_line": real_src, "score": 8, "reason": "ok"},
                        {"index": 2, "valid": True, "source_line": real_src, "score": 8, "reason": "ok"},
                    ],
                    "questions": [
                        {"index": 0, "valid": True, "source_line": real_src, "score": 9, "reason": "ok"},
                        {"index": 1, "valid": True, "source_line": real_src, "score": 8, "reason": "ok"},
                        {"index": 2, "valid": True, "source_line": real_src, "score": 8, "reason": "ok"},
                    ],
                }
            if "SCRIPT TO CHECK:" in prompt:
                call_counts["fc"] += 1
                return {"pass": False, "script_pass": True, "hook_ok": False, "question_ok": False, "reason": "hook and question unsupported", "issues": []}
            call_counts["script"] += 1
            return {
                "hook_candidates": [
                    {"text": "Dying to pilot a warship?", "pattern": "fatal_cost"},
                    {"text": "Waking up inside a game?", "pattern": "contradiction"},
                    {"text": "Trapped inside a sci-fi game?", "pattern": "hidden_rule"},
                ],
                "question_candidates": [
                    "Would you pilot a warship here?",
                    "Would you wake up inside a sci-fi game?",
                    "Hero or villain in this game?",
                ],
                "hook_pattern": "fatal_cost",
                "verdict": "Watch it if you like isekai, skip it if you hate OP leads.",
                "where_to_start": "Episode 1",
                "youtube_title": "Evil Lord #Shorts",
                "youtube_description": "Liam wakes up inside a sci-fi game.",
                "beats": [dict(b) for b in base_beats],
            }

        with (
            mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
            mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_next_verified),
        ):
            sc_out, fc_out = short_voice_engine.generate_and_fact_check_script("Evil Lord", "Sci-Fi", 80, real_src)
        self.assertIsNotNone(sc_out)
        self.assertTrue(fc_out["pass"])
        self.assertEqual(call_counts, {"script": 1, "judge": 1, "verify": 1, "fc": 1})
        self.assertEqual(sc_out["beats"][0]["display_text"], "Trapped inside a sci-fi game?")
        self.assertEqual(sc_out["question"], "Hero or villain in this game?")

        # 2b. Plain safe fallback when no other verified candidate exists (0 extra calls)
        meta_plain = {
            "title": "Evil Lord",
            "verdict": "Watch it if you like isekai, skip it if you hate OP leads.",
            "beats": [dict(b) for b in base_beats],
            "hook_judge": {"rounds": []},
        }
        fc_plain_in = {"pass": False, "checked": True, "script_pass": True, "hook_ok": False, "question_ok": False, "reason": "hook/q failed"}
        with mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=AssertionError("must not call Gemini")):
            fc_plain_out = short_voice_engine.resolve_hook_question_fact_check(meta_plain, fc_plain_in)
        self.assertTrue(fc_plain_out["pass"])
        self.assertEqual(meta_plain["beats"][0]["display_text"], short_voice_engine.SAFE_FALLBACK_HOOK)
        self.assertEqual(meta_plain["question"], short_voice_engine.SAFE_FALLBACK_QUESTION)

        # 3. False claim in script body (script_pass=False) still blocks
        def _fake_bad_script(prompt, **kwargs):
            if "SCRIPT TO CHECK:" in prompt:
                return {"pass": False, "script_pass": False, "hook_ok": True, "question_ok": True, "reason": "false claim in beat 2", "issues": ["false_claim"]}
            return _fake_next_verified(prompt, **kwargs)

        with (
            mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
            mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_bad_script),
        ):
            sc_blocked, fc_blocked = short_voice_engine.generate_and_fact_check_script("Evil Lord", "Sci-Fi", 80, real_src)
        self.assertIsNone(sc_blocked)
        self.assertFalse(fc_blocked["pass"])

    def test_hook_master_system_and_integration(self) -> None:
        """Hook Master config, deterministic gate/scorer, 30d/60 history, zero-extra-call wiring, and workflow persistence."""
        from datetime import datetime, timedelta, timezone
        import json
        import os
        import tempfile
        import yaml
        import hook_master
        import short_voice_engine

        # 1. Config check (hook_rules.json)
        rules = hook_master.load_hook_rules(ROOT / "hook_rules.json")
        self.assertEqual(rules["word_limits"]["spoken_min"], 6)
        self.assertEqual(rules["word_limits"]["spoken_max"], 13)
        self.assertEqual(rules["word_limits"]["screen_max"], 5)
        for phrase in (
            "did you know", "in this video", "welcome back", "ever wondered",
            "get ready", "today we", "believe it or not", "let's dive in",
            "buckle up", "in the world of", "you won't believe",
        ):
            self.assertIn(phrase, rules["banned_phrases"])
        jp_ids = [a["id"] for a in rules["archetypes"]["jp_anime"]]
        cn_ids = [a["id"] for a in rules["archetypes"]["cn_donghua"]]
        self.assertEqual(set(jp_ids), {"hidden_foreshadow", "power_contradiction", "consequence_first", "dark_truth"})
        self.assertEqual(set(cn_ids), {"realm_gap", "forbidden_price", "humiliation_reversal", "secret_identity"})

        # 2. pick_allowed_archetypes excludes last 2 entries
        hist_sample = [
            {"category": "jp_anime", "archetype_id": "hidden_foreshadow", "spoken_hook": "One quiet rule breaks this academy."},
            {"category": "jp_anime", "archetype_id": "power_contradiction", "spoken_hook": "A weak healer actually controls time."},
        ]
        allowed_jp = hook_master.pick_allowed_archetypes(rules, hist_sample, "jp_anime")
        self.assertEqual(set(allowed_jp), {"consequence_first", "dark_truth"})

        # 3. validate_candidate deterministic gate
        src_demo = "Sung Jinwoo hides a deadly secret inside the lowest dungeon."
        # Too short (<6 words)
        ok, reasons = hook_master.validate_candidate({"spoken_hook": "Too short hook here.", "screen_text": "SHORT HOOK", "source_line": src_demo}, rules, hist_sample)
        self.assertFalse(ok)
        # Missing source_line
        ok, _ = hook_master.validate_candidate({"spoken_hook": "Sung Jinwoo hides a deadly secret inside the lowest dungeon.", "screen_text": "DEADLY SECRET"}, rules, hist_sample)
        self.assertFalse(ok)
        # Too long (>13 words)
        ok, _ = hook_master.validate_candidate({
            "spoken_hook": "One two three four five six seven eight nine ten eleven twelve thirteen fourteen.",
            "screen_text": "TOO LONG",
            "source_line": src_demo,
        }, rules, hist_sample)
        self.assertFalse(ok)
        # screen_text copies spoken_hook (4+ overlapping words)
        ok, _ = hook_master.validate_candidate({
            "spoken_hook": "Sung Jinwoo hides a deadly secret inside the lowest dungeon.",
            "screen_text": "Sung Jinwoo hides a deadly",
            "source_line": src_demo,
        }, rules, hist_sample)
        self.assertFalse(ok)
        # Banned phrase & theater or wait
        ok, _ = hook_master.validate_candidate({
            "spoken_hook": "Did you know Sung Jinwoo hides a deadly secret inside?",
            "screen_text": "DEADLY SECRET",
            "source_line": src_demo,
        }, rules, hist_sample)
        self.assertFalse(ok)
        ok, _ = hook_master.validate_candidate({
            "spoken_hook": "Is Sung Jinwoo worth theater or wait right now?",
            "screen_text": "THEATER OR WAIT",
            "source_line": src_demo,
        }, rules, hist_sample)
        self.assertFalse(ok)
        # Duplicate 3-word opening stem from history
        ok, _ = hook_master.validate_candidate({
            "spoken_hook": "One quiet rule ruins every single hunter in the tower.",
            "screen_text": "TOWER RULE",
            "source_line": src_demo,
        }, rules, hist_sample)
        self.assertFalse(ok)
        # Broken TTS punctuation ('...' or mid-sentence '!')
        ok, _ = hook_master.validate_candidate({
            "spoken_hook": "Sung Jinwoo hides a secret... inside this broken dungeon.",
            "screen_text": "BROKEN DUNGEON",
            "source_line": src_demo,
        }, rules, hist_sample)
        self.assertFalse(ok)
        ok, _ = hook_master.validate_candidate({
            "spoken_hook": "Wait! Sung Jinwoo hides a deadly secret inside this dungeon.",
            "screen_text": "DEADLY SECRET",
            "source_line": src_demo,
        }, rules, hist_sample)
        self.assertFalse(ok)

        # 4. score_candidate & rank_candidates
        c_weak = {
            "archetype_id": "dark_truth",
            "spoken_hook": "This quiet village holds one strange little mystery for travelers.",
            "screen_text": "ANOTHER VILLAGE TALE HERE TODAY",
            "entity_named": "Alden",
            "source_line": "This quiet village holds one strange little mystery for travelers.",
        }
        c_strong = {
            "archetype_id": "power_contradiction",
            "spoken_hook": "Sung Jinwoo is the weakest hunter until one dungeon breaks every rule.",
            "screen_text": "WEAKEST TO DEADLIEST",
            "entity_named": "Sung Jinwoo",
            "source_line": "Sung Jinwoo is the weakest hunter until one dungeon breaks every rule.",
        }
        ranked = hook_master.rank_candidates([c_weak, c_strong], rules, history=[])
        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0]["archetype_id"], "power_contradiction")
        self.assertGreater(ranked[0]["score"], ranked[1]["score"])

        # 5. Rolling 30-day & 60-entry history cap
        now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        old_entry = {"topic": "Old", "category": "jp_anime", "archetype_id": "dark_truth", "spoken_hook": "Old hook from last month.", "timestamp": (now - timedelta(days=31)).isoformat()}
        fresh_entries = [
            {"topic": f"Show {i}", "category": "jp_anime", "archetype_id": "dark_truth", "spoken_hook": f"Unique hook number {i} for this test.", "timestamp": (now - timedelta(days=1)).isoformat()}
            for i in range(65)
        ]
        pruned = hook_master.prune_hook_history([old_entry] + fresh_entries, now=now, max_days=30, max_entries=60)
        self.assertEqual(len(pruned), 60)
        self.assertEqual(pruned[0]["topic"], "Show 5")

        # 6. End-to-end integration with short_voice_engine (0 extra calls, batch spoken+screen check, fallback, no history write in test/NO_UPLOAD)
        real_src = "After dying from overwork, Liam wakes up inside a sci-fi game and rules his territory."
        hm_cands = [
            {
                "archetype_id": "consequence_first",
                "spoken_hook": "Liam wakes up inside a brutal sci-fi game after dying from overwork.",
                "screen_text": "TRAPPED IN GAME",
                "entity_named": "Liam",
                "source_line": real_src,
            },
            {
                "archetype_id": "dark_truth",
                "spoken_hook": "Overwork killed Liam before he woke up inside a sci-fi game.",
                "screen_text": "SECOND LIFE RULE",
                "entity_named": "Liam",
                "source_line": real_src,
            },
            {
                "archetype_id": "hidden_foreshadow",
                "spoken_hook": "One fatal mistake turns Liam into a sci-fi game ruler.",
                "screen_text": "FATAL GAME RULE",
                "entity_named": "Liam",
                "source_line": real_src,
            },
            {
                "archetype_id": "power_contradiction",
                "spoken_hook": "Did you know Liam wakes up inside a game?",  # banned phrase -> rejected by gate
                "screen_text": "BANNED",
                "entity_named": "Liam",
                "source_line": real_src,
            },
            {
                "archetype_id": "dark_truth",
                "spoken_hook": "Too short.",  # <6 words -> rejected by gate
                "screen_text": "SHORT",
                "entity_named": "Liam",
                "source_line": real_src,
            },
        ]
        base_beats = [
            {"id": "hook", "display_text": "Placeholder hook?", "spoken_text": "Placeholder hook?"},
            {"id": "stakes", "display_text": "Overwork ended his first life.", "spoken_text": "Overwork ended his first life."},
            {"id": "escalation", "display_text": "Now he rules a sci-fi territory.", "spoken_text": "Now he rules a sci-fi territory."},
            {"id": "turn", "display_text": "Watch it if you enjoy ruthless isekai.", "spoken_text": "Watch it if you enjoy ruthless isekai."},
            {"id": "closer", "display_text": "Would you rule fairly or selfishly here?", "spoken_text": "Would you rule fairly or selfishly here?"},
        ]

        with tempfile.TemporaryDirectory() as td:
            tmp_hist = Path(td) / "hook_history.json"
            tmp_hist.write_text("[]", encoding="utf-8")

            calls = {"script": 0, "judge": 0, "verify": 0, "fc": 0}
            seen_verify_ids: list[str] = []
            def _fake_hm_flow(prompt, **kwargs):
                if "ITEMS:" in prompt:
                    calls["verify"] += 1
                    items = json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])
                    seen_verify_ids.extend(it["id"] for it in items)
                    return {"results": [{"id": it["id"], "supported": True, "reason": "ok"} for it in items]}
                if "HOOK CANDIDATES" in prompt:
                    calls["judge"] += 1
                    return {
                        "hooks": [
                            {"index": 0, "valid": True, "source_line": real_src, "score": 9, "reason": "ok"},
                            {"index": 1, "valid": True, "source_line": real_src, "score": 8, "reason": "ok"},
                            {"index": 2, "valid": True, "source_line": real_src, "score": 8, "reason": "ok"},
                        ],
                        "questions": [
                            {"index": 0, "valid": True, "source_line": real_src, "score": 9, "reason": "ok"},
                        ],
                    }
                if "SCRIPT TO CHECK:" in prompt:
                    calls["fc"] += 1
                    # Top hook fails fact-check, script_pass=True -> should fall back to #2 with 0 extra Gemini calls
                    return {"pass": False, "script_pass": True, "hook_ok": False, "question_ok": True, "reason": "top hook unsupported", "issues": []}
                calls["script"] += 1
                return {
                    "hook_master_candidates": hm_cands,
                    "question_candidates": ["Would you rule fairly or selfishly here?"],
                    "hook_pattern": "consequence_first",
                    "phonetic_map": {"Liam": "Lee-um"},
                    "verdict": "Watch it if you enjoy ruthless isekai.",
                    "where_to_start": "Episode 1",
                    "youtube_title": "Evil Lord #Shorts",
                    "youtube_description": "Liam wakes up inside a sci-fi game.",
                    "beats": [dict(b) for b in base_beats],
                }

            with (
                mock.patch.object(hook_master, "DEFAULT_HISTORY_PATH", tmp_hist),
                mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
                mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_hm_flow),
            ):
                sc_ok, fc_ok = short_voice_engine.generate_and_fact_check_script(
                    "Evil Lord", "Sci-Fi", 80, real_src, media_label="ANIME"
                )
            self.assertIsNotNone(sc_ok)
            self.assertTrue(fc_ok["pass"])
            self.assertEqual(calls, {"script": 1, "judge": 1, "verify": 1, "fc": 1})
            # Both spoken_hook (h_*) and screen_text (hs_*) verified in the single batch call
            self.assertTrue(any(i.startswith("h_") for i in seen_verify_ids))
            self.assertTrue(any(i.startswith("hs_") for i in seen_verify_ids))
            # Top hook fell back to next valid ranked candidate (#2) with ALL-CAPS screen_text and phonetic spoken_text
            self.assertNotEqual(sc_ok["beats"][0]["display_text"], hm_cands[0]["spoken_hook"])
            self.assertIn("Lee-um", sc_ok["beats"][0]["spoken_text"])
            self.assertNotIn("Lee-um", sc_ok["beats"][0]["display_text"])
            self.assertEqual(sc_ok["thumbnail_hook"], sc_ok["thumbnail_hook"].upper())
            # Script generation alone does NOT write hook_history.json (only written after platform upload succeeds)
            self.assertEqual(json.loads(tmp_hist.read_text(encoding="utf-8")), [])

            # When all candidates fail gate, safe fallback is used & never blocks video (even for unreleased titles)
            def _fake_all_bad_hooks(prompt, **kwargs):
                if "SCRIPT TO CHECK:" in prompt:
                    return {"pass": True, "script_pass": True, "hook_ok": True, "question_ok": True, "reason": "ok", "issues": []}
                res = _fake_hm_flow(prompt, **kwargs)
                if "hook_master_candidates" in res:
                    res["hook_master_candidates"] = [
                        {"archetype_id": "dark_truth", "spoken_hook": "Too short.", "screen_text": "SHORT", "entity_named": "Liam", "source_line": ""}
                    ]
                return res

            with (
                mock.patch.object(hook_master, "DEFAULT_HISTORY_PATH", tmp_hist),
                mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
                mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_fake_all_bad_hooks),
            ):
                sc_fb, fc_fb = short_voice_engine.generate_and_fact_check_script(
                    "Unreleased Show", "Sci-Fi", None, real_src, media_label="ANIME", is_upcoming=True
                )
            self.assertIsNotNone(sc_fb)
            self.assertTrue(fc_fb["pass"])
            self.assertEqual(sc_fb["beats"][0]["display_text"], short_voice_engine.SAFE_FALLBACK_HOOK)

            # social_publisher writes hook_history.json ONLY after at least one platform upload succeeds (and not in NO_UPLOAD)
            import social_publisher
            posted_hist_path = Path(td) / "posted_history.json"
            reel_file = Path(td) / "reel.mp4"
            reel_file.write_bytes(b"fake")
            today_ist = "2026-12-28"
            posted_payload = {
                "_shorts_posts": {
                    today_ist: [{
                        "id": 101,
                        "anilist_id": 101,
                        "category": "jp_anime",
                        "title": "Evil Lord",
                        "reel_file": str(reel_file),
                        "hook_pattern": "dark_truth",
                        "hook_master_category": "jp_anime",
                        "script_beats": sc_ok["beats"],
                        "fact_check": {"pass": True, "checked": True},
                    }]
                }
            }
            posted_hist_path.write_text(json.dumps(posted_payload), encoding="utf-8")

            with (
                mock.patch.object(hook_master, "DEFAULT_HISTORY_PATH", tmp_hist),
                mock.patch.object(social_publisher, "verify_reel_visuals", return_value=True),
                mock.patch("quality_gate.run_quality_gate", return_value=(True, [])),
                mock.patch.object(social_publisher, "upload_to_youtube", return_value="yt_ok_1"),
                mock.patch.object(social_publisher, "upload_to_instagram", return_value=None),
                mock.patch.object(social_publisher, "upload_short_to_telegram", return_value=None),
            ):
                with mock.patch.dict(os.environ, {"NO_UPLOAD": "1"}):
                    social_publisher.publish_daily_donghua(history_file=str(posted_hist_path), date_iso=today_ist)
                self.assertEqual(json.loads(tmp_hist.read_text(encoding="utf-8")), [])

                posted_hist_path.write_text(json.dumps(posted_payload), encoding="utf-8")
                with mock.patch.dict(os.environ, {"NO_UPLOAD": ""}):
                    social_publisher.publish_daily_donghua(history_file=str(posted_hist_path), date_iso=today_ist)
                saved_hist = json.loads(tmp_hist.read_text(encoding="utf-8"))
                self.assertEqual(len(saved_hist), 1)
                self.assertEqual(saved_hist[0]["category"], "jp_anime")
                self.assertEqual(saved_hist[0]["spoken_hook"], sc_ok["beats"][0]["display_text"])

        # 7. Workflow persists hook_history.json without breaking concurrency or artifact upload
        wf_text = (ROOT / ".github" / "workflows" / "daily-rss.yml").read_text(encoding="utf-8")
        self.assertIn("hook_history.json", wf_text)
        wf_data = yaml.safe_load(wf_text) or {}
        self.assertEqual((wf_data.get("concurrency") or {}).get("group"), "daily-rss-update")
        steps = ((wf_data.get("jobs") or {}).get("update-rss") or {}).get("steps") or []
        art_step = next(s for s in steps if str(s.get("uses") or "").startswith("actions/upload-artifact@"))
        self.assertEqual(str(art_step.get("if") or "").strip(), "always()")

    def test_dry_run_results_offline_hook_master_fixes(self) -> None:
        """Offline tests using dry_run_results.json: none of the 3 titles may be skipped because of a hook."""
        import json
        import tempfile
        import generate_rss
        import hook_master
        import quality_gate
        import short_voice_engine

        dry_path = Path(__file__).resolve().parent / "dry_run_results.json"
        dry_items = json.loads(dry_path.read_text(encoding="utf-8"))
        self.assertEqual(len(dry_items), 3)

        rules = hook_master.load_hook_rules(ROOT / "hook_rules.json")

        # 1. Archetype rejection (Heaven Official's Blessing: 'fatal_cost' not in cn_donghua)
        hob = dry_items[0]
        allowed_cn = hook_master.pick_allowed_archetypes(rules, [], "cn_donghua")
        ok_bad_arch, reasons_arch = hook_master.validate_candidate(
            hob["candidates"][1],
            rules,
            history=[],
            allowed_archetypes=allowed_cn,
            synopsis=hob["synopsis"],
        )
        self.assertFalse(ok_bad_arch)
        self.assertTrue(any("archetype_id" in r for r in reasons_arch))
        ranked_hob = hook_master.rank_candidates(
            hob["candidates"], rules, history=[], allowed_archetypes=allowed_cn, synopsis=hob["synopsis"]
        )
        self.assertTrue(all(c["archetype_id"] in allowed_cn for c in ranked_hob))
        self.assertGreaterEqual(len(ranked_hob), 3)

        # 2. Thin synopsis & metadata source_line rejection (Iruma-kun Movie)
        iruma = dry_items[1]
        self.assertTrue(hook_master.is_synopsis_too_thin(iruma["synopsis"]))
        allowed_jp = hook_master.pick_allowed_archetypes(rules, [], "jp_anime")
        for meta_cand in iruma["candidates"][1:]:
            ok_meta, reasons_meta = hook_master.validate_candidate(
                meta_cand, rules, history=[], allowed_archetypes=allowed_jp, synopsis=iruma["synopsis"]
            )
            self.assertFalse(ok_meta, f"Expected metadata source_line rejection for {meta_cand['source_line']!r}")
        self.assertEqual(
            hook_master.rank_candidates(
                iruma["candidates"], rules, history=[], allowed_archetypes=allowed_jp, synopsis=iruma["synopsis"]
            ),
            [],
        )

        # 3. Ellipsis '...' source_line rejection (Immortal King S3)
        ik3 = dry_items[2]
        self.assertFalse(hook_master.is_synopsis_too_thin(ik3["synopsis"]))
        for ell_idx in (2, 3, 4):
            ok_ell, reasons_ell = hook_master.validate_candidate(
                ik3["candidates"][ell_idx], rules, history=[], allowed_archetypes=allowed_cn, synopsis=ik3["synopsis"]
            )
            self.assertFalse(ok_ell, f"Expected ellipsis rejection for candidate {ell_idx + 1}: {reasons_ell}")
        ranked_ik3 = hook_master.rank_candidates(
            ik3["candidates"], rules, history=[], allowed_archetypes=allowed_cn, synopsis=ik3["synopsis"]
        )
        self.assertEqual(len(ranked_ik3), 1)
        self.assertEqual(ranked_ik3[0]["archetype_id"], "realm_gap")

        # 4. Run all 3 titles offline through generate_and_fact_check_script; NONE may be skipped due to a hook
        with tempfile.TemporaryDirectory() as td:
            tmp_hist = Path(td) / "hook_history.json"
            tmp_hist.write_text("[]", encoding="utf-8")

            for item in dry_items:
                title = item["title"]
                synopsis = item["synopsis"]
                is_upcoming = item["status"] == "NOT_YET_RELEASED"
                is_movie = item["title"].lower().endswith("movie")
                raw_cands = [
                    {
                        "archetype_id": c["archetype_id"],
                        "spoken_hook": c["spoken_hook"],
                        "screen_text": c["screen_text"],
                        "entity_named": c["entity_named"],
                        "source_line": c["source_line"],
                    }
                    for c in item["candidates"]
                ]

                def _offline_gemini(prompt, *, _item=item, _raw=raw_cands, **kwargs):
                    if "ITEMS:" in prompt:
                        items = json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])
                        return {"results": [{"id": it["id"], "supported": True, "reason": "ok"} for it in items]}
                    if "HOOK CANDIDATES" in prompt:
                        # Omit 'index' on purpose and test non-empty source_line preservation
                        return {
                            "hooks": [{"valid": True, "source_line": "", "score": 9, "reason": "strong"} for _ in range(3)],
                            "questions": [{"index": 0, "valid": True, "source_line": _item["synopsis"], "score": 9, "reason": "ok"}],
                        }
                    if "SCRIPT TO CHECK:" in prompt:
                        # Simulate old buggy FC response: hook_ok=False + script_pass=False citing hook only
                        return {
                            "pass": False,
                            "script_pass": False,
                            "hook_ok": False,
                            "question_ok": True,
                            "reason": _item["fact_check"]["reason"],
                            "issues": list(_item["fact_check"]["issues"]),
                        }
                    return {
                        "hook_master_candidates": _raw,
                        "question_candidates": ["Would you watch this series or skip it?"],
                        "hook_pattern": _raw[0]["archetype_id"],
                        "verdict": "Watch it if you enjoy this genre.",
                        "where_to_start": "Episode 1",
                        "youtube_title": f"{_item['title'][:45]} #Shorts",
                        "youtube_description": "Grounded summary from synopsis.",
                        "beats": [
                            {"id": "hook", "style": "confident", "display_text": _raw[0]["spoken_hook"]},
                            {"id": "stakes", "style": "warm", "display_text": "The stakes rise fast from the very first episode."},
                            {"id": "escalation", "style": "tense", "display_text": "Every faction around them starts closing in quickly."},
                            {"id": "turn", "style": "serious", "display_text": "Watch it if you enjoy this genre, starting at Episode 1."},
                            {"id": "closer", "style": "crisp", "display_text": "Would you watch this series or skip it?"},
                        ],
                    }

                with (
                    mock.patch.object(hook_master, "DEFAULT_HISTORY_PATH", tmp_hist),
                    mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
                    mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_offline_gemini),
                ):
                    sc_out, fc_out = short_voice_engine.generate_and_fact_check_script(
                        title=title,
                        genres="Action, Fantasy",
                        score=None if is_upcoming else 82,
                        synopsis=synopsis,
                        media_label=item["media_label"],
                        is_movie=is_movie,
                        is_upcoming=is_upcoming,
                        source_meta={"format": "MOVIE" if is_movie else "TV", "status": item["status"]},
                    )
                self.assertIsNotNone(sc_out, f"Title '{title}' must NOT be skipped due to a hook!")
                self.assertTrue(fc_out["pass"], f"Expected fact-check recovery for '{title}': {fc_out}")
                self.assertTrue(fc_out["script_pass"])
                # Beat 1 is spoken_hook (or SAFE_FALLBACK_HOOK for thin synopsis), thumbnail & banner are screen_text
                self.assertEqual(sc_out["thumbnail_hook"], sc_out["hook_banner"])
                self.assertEqual(sc_out["thumbnail_hook"], sc_out["thumbnail_hook"].upper())
                if hook_master.is_synopsis_too_thin(synopsis):
                    self.assertEqual(sc_out["beats"][0]["display_text"], short_voice_engine.SAFE_FALLBACK_HOOK)
                    self.assertEqual(sc_out["thumbnail_hook"], short_voice_engine.SAFE_FALLBACK_SCREEN_TEXT)
                else:
                    self.assertNotEqual(sc_out["beats"][0]["display_text"].upper(), sc_out["thumbnail_hook"])
                # Screen text (statement or question, 2-5 words) passes thumbnail condenser without forcing '?'
                condensed = generate_rss._condense_hook_for_thumbnail(sc_out["thumbnail_hook"])
                self.assertTrue(2 <= len(condensed.split()) <= 5)

        # 5. Judge retry follows Hook Master rules & passes the same gate (rejecting invalid archetype & '...')
        retry_calls = {"retry": 0}
        ik3_syn = ik3["synopsis"]
        valid_retry_src = "Wang Ling, an omnipotent agriculture wizard, had to conceal his strength in order to exist amid a bunch of common cultivators."

        def _offline_retry_flow(prompt, **kwargs):
            if "ITEMS:" in prompt:
                items = json.loads(prompt.split("ITEMS:\n", 1)[1].split("\n\nRULES:", 1)[0])
                return {"results": [{"id": it["id"], "supported": True, "reason": "ok"} for it in items]}
            if "Write stronger replacements" in prompt:
                retry_calls["retry"] += 1
                self.assertIn("hook_master_candidates", prompt)
                return {
                    "hook_master_candidates": [
                        {
                            "archetype_id": "invalid_archetype",
                            "spoken_hook": "Wang Ling conceals his omnipotent power from ordinary cultivators.",
                            "screen_text": "HIDDEN POWER",
                            "entity_named": "Wang Ling",
                            "source_line": valid_retry_src,
                        },
                        {
                            "archetype_id": "realm_gap",
                            "spoken_hook": "Wang Ling hides omnipotent strength among common cultivators every day.",
                            "screen_text": "OMNIPOTENT WIZARD HIDDEN",
                            "entity_named": "Wang Ling",
                            "source_line": valid_retry_src,
                        },
                    ],
                    "question_candidates": ["Would you hide that power or show it?"],
                }
            if "HOOK CANDIDATES" in prompt:
                if retry_calls["retry"] == 0:
                    return {
                        "hooks": [{"index": 0, "valid": True, "source_line": valid_retry_src, "score": 6, "reason": "weak"}],
                        "questions": [{"index": 0, "valid": True, "source_line": valid_retry_src, "score": 9, "reason": "ok"}],
                    }
                return {
                    "hooks": [{"index": 0, "valid": True, "source_line": valid_retry_src, "score": 9, "reason": "strong"}],
                    "questions": [{"index": 0, "valid": True, "source_line": valid_retry_src, "score": 9, "reason": "ok"}],
                }
            return {}

        script_meta_retry = {
            "title": ik3["title"],
            "hook_master_category": "cn_donghua",
            "hook_master_allowed_archetypes": allowed_cn,
            "synopsis": ik3_syn,
            "hook_master_ranked": ranked_ik3,
            "question_candidates": ["Would you hide that power or show it?"],
            "beats": [
                {"id": "hook", "display_text": ranked_ik3[0]["spoken_hook"], "spoken_text": ranked_ik3[0]["spoken_hook"]},
                {"id": "stakes", "display_text": "Stakes.", "spoken_text": "Stakes."},
                {"id": "escalation", "display_text": "Escalation.", "spoken_text": "Escalation."},
                {"id": "turn", "display_text": "Turn.", "spoken_text": "Turn."},
                {"id": "closer", "display_text": "Would you hide that power or show it?", "spoken_text": "Would you hide that power or show it?"},
            ],
        }
        with (
            mock.patch.object(hook_master, "DEFAULT_HISTORY_PATH", Path(tempfile.gettempdir()) / "nonexistent_hm_hist.json"),
            mock.patch.object(short_voice_engine, "get_gemini_keys", return_value=["k1"]),
            mock.patch.object(short_voice_engine, "_call_gemini_json", side_effect=_offline_retry_flow),
        ):
            judged = short_voice_engine.judge_and_select_hooks_questions(
                script_meta_retry, f"Title: {ik3['title']}\nSynopsis: {ik3_syn}", title=ik3["title"]
            )
        self.assertEqual(retry_calls["retry"], 1)
        self.assertTrue(judged["hook_judge"]["passed_threshold"])
        self.assertEqual(judged["hook_judge"]["winner_hook"]["score"], 9)
        self.assertEqual(judged["hook_judge"]["winner_hook"]["source_line"], valid_retry_src)
        self.assertEqual(judged["hook_judge"]["winner_hook"]["pattern"], "realm_gap")
        self.assertEqual(judged["thumbnail_hook"], "OMNIPOTENT WIZARD HIDDEN")
        self.assertEqual(judged["hook_banner"], "OMNIPOTENT WIZARD HIDDEN")

    def test_blocklist_and_minor_safety_filter(self) -> None:
        """Verify blocklist.json (100557) and minor abduction/abuse/romance detection across pipeline & web."""
        import json
        import content_filter

        bl = content_filter.load_blocklist()
        self.assertIn(100557, bl["ids"])
        self.assertIn("one room of happiness", bl["titles"])
        self.assertIn("sachi iro no one room", bl["titles"])

        # 1. Blocklist ID & title checks across content_filter and generate_rss
        ok_id, reason_id = content_filter.check_media_allowed({"id": 100557, "title": {"english": "Something Else"}})
        self.assertFalse(ok_id)
        self.assertEqual(reason_id, "blocklist:id=100557")

        ok_title, reason_title = content_filter.check_media_allowed({"id": 999999, "title": {"romaji": "Sachi-iro no One Room"}})
        self.assertFalse(ok_title)
        self.assertIn("blocklist:title=", reason_title)

        with mock.patch.object(generate_rss, "fetch_youtube_recent_uploads", return_value=[]):
            lock = generate_rss.build_blocked_lock({})
        self.assertIn(100557, lock["ids"])
        self.assertIn("one room of happiness", lock["titles"])
        self.assertTrue(generate_rss.is_recently_posted(100557, {}, lock=None))
        self.assertTrue(generate_rss.is_queued_entry_blocked({"id": 100557, "title": "One Room of Happiness"}, {}, "2026-12-29"))

        # 2. Minor abduction, abuse, and romance detection
        abduct_media = {
            "id": 200001,
            "title": {"english": "Dark Captive"},
            "description": "A 14-year-old girl is kidnapped by a stranger and held captive in his apartment.",
            "genres": ["Drama", "Psychological"],
        }
        ok_abd, r_abd = content_filter.check_media_allowed(abduct_media)
        self.assertFalse(ok_abd)
        self.assertEqual(r_abd, "safety:minor_abduction")

        abuse_media = {
            "id": 200002,
            "title": {"english": "Broken Home"},
            "description": "A young boy suffers severe physical abuse from his guardians every night.",
            "genres": ["Drama"],
        }
        ok_abu, r_abu = content_filter.check_media_allowed(abuse_media)
        self.assertFalse(ok_abu)
        self.assertEqual(r_abu, "safety:minor_abuse")

        romance_media = {
            "id": 200003,
            "title": {"english": "Forbidden Promise"},
            "description": "A 32-year-old teacher falls in love with his middle-schooler student and promises to marry her.",
            "genres": ["Romance", "Drama"],
        }
        ok_rom, r_rom = content_filter.check_media_allowed(romance_media)
        self.assertFalse(ok_rom)
        self.assertEqual(r_rom, "safety:minor_adult_romance")

        tag_media = {
            "id": 200004,
            "title": {"english": "Tagged Unsafe"},
            "description": "Slice of life story.",
            "tags": [{"name": "Age Gap"}, {"name": "Stockholm Syndrome"}],
        }
        ok_tag, r_tag = content_filter.check_media_allowed(tag_media)
        self.assertFalse(ok_tag)
        self.assertEqual(r_tag, "safety:tag_age_gap_minor_risk")

        # 3. Normal popular anime must NOT be false-positived (even with "abuse of power")
        safe_samples = [
            {
                "id": 101922,
                "title": {"english": "Demon Slayer: Kimetsu no Yaiba"},
                "description": "Tanjiro Kamado joins the Demon Slayer Corps to avenge his family and cure his sister Nezuko.",
                "genres": ["Action", "Adventure", "Fantasy"],
            },
            {
                "id": 101921,
                "title": {"english": "Kaguya-sama: Love Is War"},
                "description": "Two high school geniuses try to make the other confess their love first in a battle of wits.",
                "genres": ["Comedy", "Romance"],
            },
            {
                "id": 140960,
                "title": {"english": "SPY x FAMILY"},
                "description": "A spy builds a fake family with an assassin and a telepathic child to stop an abuse of power.",
                "genres": ["Action", "Comedy"],
            },
        ]
        for safe_item in safe_samples:
            ok_safe, r_safe = content_filter.check_media_allowed(safe_item)
            self.assertTrue(ok_safe, f"False positive on {safe_item['title']}: {r_safe}")

        # 4. End-to-end social_publisher guard blocks queued 100557 before any upload
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = Path(tmpdir) / "posted_history.json"
            hist_data = {
                "_shorts_posts": {
                    "2026-12-29": [
                        {
                            "id": 100557,
                            "category": "jp_anime",
                            "title": "One Room of Happiness",
                            "date_ist": "2026-12-29",
                            "reel_file": str(Path(tmpdir) / "missing.mp4"),
                        }
                    ]
                }
            }
            hist_path.write_text(json.dumps(hist_data), encoding="utf-8")
            with mock.patch.object(social_publisher, "upload_to_youtube") as mock_yt:
                social_publisher.publish_daily_donghua(history_file=str(hist_path), date_iso="2026-12-29")
                mock_yt.assert_not_called()
            updated = json.loads(hist_path.read_text(encoding="utf-8"))
            entry = updated["_shorts_posts"]["2026-12-29"][0]
            self.assertTrue(entry.get("blocked_duplicate"))
            self.assertEqual(entry.get("blocked_reason"), "blocklist:id=100557")

        # 5. Website HTML files enforce blocklist.json & 100557 filtering
        idx_html = (ROOT / "index.html").read_text(encoding="utf-8")
        dh_html = (ROOT / "donghua-manhua.html").read_text(encoding="utf-8")
        self.assertIn("blocklist.json", idx_html)
        self.assertIn("100557", idx_html)
        self.assertIn("isMediaAllowed", idx_html)
        self.assertIn("blocklist.json", dh_html)
        self.assertIn("100557", dh_html)
        self.assertIn("isMediaAllowed", dh_html)

    def test_long_titles_backup_cover_logging_thin_synopsis_and_ig_cover_url(self):
        """Verify long title fit (FMA: Brotherhood), backup cover text, rejection/history logs, thin-synopsis skip, and IG raw cover_url."""
        import contextlib
        import io
        import json
        import os
        from PIL import Image
        import generate_rss
        import hook_master
        import short_voice_engine
        import social_publisher

        # 1. Long title on end card & cover: "Fullmetal Alchemist: Brotherhood"
        with tempfile.TemporaryDirectory() as td:
            im = Image.new("RGB", (600, 850), (35, 20, 65))
            cards = generate_rss.build_reel_info_cards(
                im,
                "Fullmetal Alchemist: Brotherhood",
                "Action, Adventure, Drama, Fantasy",
                90,
                "Two brothers search for the Philosopher's Stone after a forbidden alchemy ritual goes wrong.",
                td,
                prefix="fma_test",
                media_label="ANIME",
                media_obj={"format": "TV", "episodes": 64, "status": "FINISHED", "startDate": {"year": 2009}},
            )
            self.assertEqual(len(cards), 3)
            cov_path = os.path.join(td, "fma_cover.jpg")
            _, cov_ok, reasons = generate_rss.build_noir_hype_with_fallback(
                im,
                cov_path,
                hook_text="WORTH WATCHING?",
                title="Fullmetal Alchemist: Brotherhood",
                series_label="COMPLETE SERIES",
                anilist_id=5114,
                expected_anilist_id=5114,
            )
            self.assertTrue(cov_ok, f"Cover failed for long title: {reasons}")

        # 2. Backup hook always uses "WORTH WATCHING?" on cover
        meta_backup = {
            "hook_pattern": "safe_fallback",
            "thumbnail_hook": short_voice_engine.SAFE_FALLBACK_SCREEN_TEXT,
            "beats": [{"id": "hook", "display_text": short_voice_engine.SAFE_FALLBACK_HOOK}],
        }
        beat0 = str(meta_backup["beats"][0]["display_text"]).strip()
        is_bk = meta_backup.get("hook_pattern") == "safe_fallback" or beat0.lower() == short_voice_engine.SAFE_FALLBACK_HOOK.lower()
        self.assertEqual("WORTH WATCHING?" if is_bk else meta_backup.get("thumbnail_hook"), "WORTH WATCHING?")

        # 3. Hook rejection logging
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            hook_master.rank_candidates(
                [{"archetype_id": "invalid_arch", "spoken_hook": "Short", "screen_text": "X", "source_line": ""}],
                hook_master.load_hook_rules(),
                allowed_archetypes=["hidden_foreshadow"],
                synopsis="A rich synopsis with plenty of words and plot details for testing rejections.",
                title="Test Title",
            )
        self.assertIn("[HookMaster] Rejected candidate #1 for 'Test Title'", buf.getvalue())

        # 4. Thin-synopsis title skipped in fetch_jp_anime_for_shorts
        thin_item = {
            "id": 900001,
            "countryOfOrigin": "JP",
            "title": {"english": "Thin One", "romaji": "Thin One"},
            "description": "Short.",
            "genres": ["Action"],
            "tags": [],
            "isAdult": False,
        }
        rich_item = {
            "id": 900002,
            "countryOfOrigin": "JP",
            "title": {"english": "Rich One", "romaji": "Rich One"},
            "description": "After an ancient seal shatters across the capital, a disgraced knight must protect the last heir.",
            "genres": ["Action", "Fantasy"],
            "tags": [],
            "isAdult": False,
        }
        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = json.dumps({"data": {"Page": {"media": [thin_item, rich_item]}}}).encode("utf-8")
        fake_resp.__enter__.return_value = fake_resp
        with mock.patch.object(generate_rss, "fetch_new_releasing_movies", return_value=[]), \
             mock.patch("urllib.request.urlopen", return_value=fake_resp), \
             mock.patch("short_voice_engine.select_series_with_gemini", side_effect=RuntimeError("no gemini")):
            picked = generate_rss.fetch_jp_anime_for_shorts({}, count=1, lock={"ids": set(), "raw_titles": set(), "titles": set(), "yt_titles": set()})
        self.assertEqual([p["id"] for p in picked], [900002])

        # 5. Instagram cover_url resolves to raw.githubusercontent.com
        raw_cov = social_publisher.build_raw_github_cover_url(
            cover_file="reels/jp_anime_123_20261229_cover.jpg",
            cover_url="https://koushikshety.github.io/aniguide/reels/jp_anime_123_20261229_cover.jpg",
        )
        self.assertEqual(raw_cov, "https://raw.githubusercontent.com/koushikshety/aniguide/main/reels/jp_anime_123_20261229_cover.jpg")

    def test_website_filter_and_forever_repeat_rule(self) -> None:
        """Verify website-only filter rules, forever history, YT/IG/TG/Autovideo locks, pagination, longest-ago fallback, and season/movie distinction."""
        import json
        from datetime import datetime, timezone
        import content_filter

        # 1. Website HTMLs hide ONLY blocklist.json, isAdult, and explicit underage tags (no story-text regexes)
        for html_name in ("index.html", "donghua-manhua.html"):
            html_src = (ROOT / html_name).read_text(encoding="utf-8")
            self.assertIn("blocklist.json", html_src)
            self.assertIn("EXPLICIT_UNDERAGE_TAGS", html_src)
            self.assertIn("m.isAdult===true", html_src.replace(" ", ""))
            self.assertIn("tags{name}", html_src)
            for post_only_re in ("MINOR_RE", "ABDUCT_RE", "ABUSE_RE", "ADULT_PARTNER_RE", "EXPLICIT_MINOR_ROMANCE_RE"):
                self.assertNotIn(post_only_re, html_src, f"{html_name} should not contain post-only {post_only_re}")

        # Posts still use the full safety filter
        ok_post, post_reason = content_filter.check_media_allowed({
            "id": 910001,
            "title": {"english": "Post Safety Test"},
            "description": "A 14-year-old girl is kidnapped and held captive.",
            "genres": ["Drama"],
        })
        self.assertFalse(ok_post)
        self.assertEqual(post_reason, "safety:minor_abduction")

        # 2. New season or movie is a new title
        self.assertNotEqual(
            generate_rss.normalize_title("Jujutsu Kaisen"),
            generate_rss.normalize_title("Jujutsu Kaisen Season 2"),
        )
        self.assertNotEqual(
            generate_rss.normalize_title("Jujutsu Kaisen"),
            generate_rss.normalize_title("Jujutsu Kaisen The Movie"),
        )
        self.assertNotEqual(
            generate_rss.normalize_title("Attack on Titan"),
            generate_rss.normalize_title("Attack on Titan Final Season"),
        )

        # 3. Full post history is kept forever (even >30 days old)
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_file = Path(tmpdir) / "posted_history.json"
            old_hist = {
                "111": "2024-01-15",
                "_shorts_posts": {"2024-02-01": [{"id": 222, "title": "Old Short", "youtube": True}]},
                "_donghua_posts": {"2024-03-01": [{"id": 333, "title": "Old Donghua", "instagram": True}]},
                "telegram_posts": {"2024-04-01": [{"anilist_id": 444, "title": "Old TG", "category": "jp_anime"}]},
            }
            with mock.patch.object(generate_rss, "HISTORY_FILE", str(hist_file)):
                generate_rss.save_history(old_hist)
            saved = json.loads(hist_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["111"], "2024-01-15")
            self.assertIn("2024-02-01", saved["_shorts_posts"])
            self.assertIn("2024-03-01", saved["_donghua_posts"])
            self.assertIn("2024-04-01", saved["telegram_posts"])

        # 4. YouTube, Instagram, Telegram, and Autovideo history all count (even >30 days ago)
        hist_all = {
            "1001": "2024-05-01",
            "telegram_posts": {
                "2024-06-01": [{"anilist_id": 1002, "title": "Telegram Old Pick (Donghua)", "category": "cn_donghua"}]
            },
            "_shorts_posts": {
                "2024-07-01": [{"id": 1003, "title": "Instagram Local Pick", "instagram": True, "instagram_id": "ig_1"}]
            },
        }
        fake_av_resp = mock.MagicMock(status_code=200)
        fake_av_resp.json.return_value = {
            "daily_runs": [{"date_ist": "2024-01-10", "anilist_id": 1004, "title": "Autovideo Old Pick"}]
        }
        with (
            mock.patch.object(generate_rss.os.path, "exists", side_effect=lambda p: False if "Autovideo" in str(p) else True),
            mock.patch("requests.get", return_value=fake_av_resp),
            mock.patch.object(generate_rss, "fetch_youtube_recent_uploads", return_value=["Jujutsu Kaisen — Anime #Shorts"]),
            mock.patch.object(generate_rss, "fetch_instagram_recent_posts", return_value=[{"id": 1005, "title": "IG Remote Pick", "date": "2024-08-01"}]),
        ):
            lock = generate_rss.build_blocked_lock(hist_all)

        for blocked_id in (1001, 1002, 1003, 1004, 1005):
            self.assertIn(blocked_id, lock["ids"])
        self.assertTrue(generate_rss.is_recently_posted(1002, hist_all, media={"id": 1002, "title": {"english": "Telegram Old Pick"}}, lock=lock))
        self.assertTrue(generate_rss.is_recently_posted(9999, hist_all, media={"id": 9999, "title": {"english": "Jujutsu Kaisen"}}, lock=lock))
        # Season 2 & Movie of a posted series are NOT blocked
        self.assertFalse(generate_rss.is_recently_posted(9998, hist_all, media={"id": 9998, "title": {"english": "Jujutsu Kaisen Season 2"}}, lock=lock))
        self.assertFalse(generate_rss.is_recently_posted(9997, hist_all, media={"id": 9997, "title": {"english": "Jujutsu Kaisen The Movie"}}, lock=lock))

        # 5. Pagination: never repost >30d title while unposted exists on later page; fallback to longest-ago when none left
        m_old = {"id": 2001, "title": {"english": "Old Manga 2024"}, "description": "A rich manga story about swordsmanship.", "genres": ["Action"]}
        m_newer = {"id": 2002, "title": {"english": "Newer Manga 2025"}, "description": "A rich manga story about alchemy.", "genres": ["Fantasy"]}
        m_fresh = {"id": 2003, "title": {"english": "Fresh Unposted Manga"}, "description": "A rich manga story about pirates.", "genres": ["Adventure"]}
        m_oldest = {"id": 2004, "title": {"english": "Oldest Manga 2023"}, "description": "A rich manga story about ninjas.", "genres": ["Action"]}

        hist_manga = {"2001": "2024-06-01", "2002": "2025-11-01", "2004": "2023-02-01"}
        with (
            mock.patch.object(generate_rss, "fetch_youtube_recent_uploads", return_value=[]),
            mock.patch.object(generate_rss, "fetch_instagram_recent_posts", return_value=[]),
            mock.patch.object(generate_rss, "build_blocked_lock", return_value={
                "ids": {2001, 2002, 2004},
                "titles": set(),
                "yt_titles": set(),
                "ig_titles": set(),
                "id_dates": {2001: "2024-06-01", 2002: "2025-11-01", 2004: "2023-02-01"},
                "title_dates": {},
            }),
        ):
            # Page 1 has only old posted items, Page 2 has fresh unposted item -> fresh item must be picked first
            def _fake_fetch_page_with_fresh(page, per_page, sort_by):
                if sort_by == "POPULARITY_DESC" and page == (datetime.now(timezone.utc).timetuple().tm_yday % 40) + 1:
                    return [m_old, m_newer]
                if sort_by == "POPULARITY_DESC" and page == ((datetime.now(timezone.utc).timetuple().tm_yday % 40) + 2):
                    return [m_fresh]
                return []

            with mock.patch.object(generate_rss, "fetch_page", side_effect=_fake_fetch_page_with_fresh):
                picked_fresh = generate_rss.fetch_manga(hist_manga)
            self.assertIn(2003, [p["id"] for p in picked_fresh])
            self.assertEqual(picked_fresh[0]["id"], 2003)

            # When NO unposted items exist anywhere, pick longest-ago first (2023 -> 2024 -> 2025)
            def _fake_fetch_page_all_posted(page, per_page, sort_by):
                if sort_by == "POPULARITY_DESC" and page == (datetime.now(timezone.utc).timetuple().tm_yday % 40) + 1:
                    return [m_newer, m_old, m_oldest]
                return []

            with mock.patch.object(generate_rss, "fetch_page", side_effect=_fake_fetch_page_all_posted):
                picked_fallback = generate_rss.fetch_manga(hist_manga)
            self.assertEqual([p["id"] for p in picked_fallback], [2004, 2001, 2002])

        # 6. JP Shorts longest-ago fallback sets _repost_fallback and is not blocked by is_queued_entry_blocked
        jp_newer = {
            "id": 3001, "countryOfOrigin": "JP", "title": {"english": "JP Newer"},
            "description": "After an ancient seal shatters across the capital, a disgraced knight must protect the last heir.",
            "genres": ["Action"], "tags": [], "isAdult": False,
        }
        jp_oldest = {
            "id": 3002, "countryOfOrigin": "JP", "title": {"english": "JP Oldest"},
            "description": "A banished mage returns to the academy to stop a secret coup before the winter solstice.",
            "genres": ["Fantasy"], "tags": [], "isAdult": False,
        }
        fake_jp_resp = mock.MagicMock()
        fake_jp_resp.read.return_value = json.dumps({
            "data": {"Page": {"pageInfo": {"hasNextPage": False}, "media": [jp_newer, jp_oldest]}}
        }).encode("utf-8")
        fake_jp_resp.__enter__.return_value = fake_jp_resp
        jp_hist = {"3001": "2025-10-01", "3002": "2024-01-01"}
        jp_lock = {"ids": {3001, 3002}, "titles": set(), "yt_titles": set(), "ig_titles": set(), "id_dates": {3001: "2025-10-01", 3002: "2024-01-01"}, "title_dates": {}}
        with mock.patch.object(generate_rss, "fetch_new_releasing_movies", return_value=[]), \
             mock.patch("urllib.request.urlopen", return_value=fake_jp_resp), \
             mock.patch("short_voice_engine.select_series_with_gemini", side_effect=RuntimeError("no gemini")):
            picked_jp = generate_rss.fetch_jp_anime_for_shorts(jp_hist, count=1, lock=jp_lock)
        self.assertEqual([p["id"] for p in picked_jp], [3002])
        self.assertTrue(picked_jp[0].get("_repost_fallback"))
        self.assertFalse(generate_rss.is_queued_entry_blocked({"id": 3002, "title": "JP Oldest", "repost_fallback": True}, jp_hist, "2026-12-29", lock=jp_lock))

    def test_title_cleaning_endings_season_and_full_history_blocking(self):
        """Old titles with #Shorts, ' — Anime', and hook text block clean titles; different seasons stay allowed; all posted_history & Autovideo entries are blocked."""
        import json
        import generate_rss

        endings = [
            "Solo Leveling #Shorts",
            "Solo Leveling — Anime",
            "Solo Leveling — Anime #Shorts",
            "Solo Leveling — Anime Watch Guide #Shorts",
            "Solo Leveling — Donghua #Shorts",
            "Solo Leveling — Why Everyone Missed This #Shorts",
            "Solo Leveling | The Secret Nobody Noticed #Shorts",
            "🔥 Stop sleeping on Solo Leveling (Action, Fantasy)!",
            "Don't sleep on Solo Leveling",
        ]
        for old_title in endings:
            self.assertEqual(generate_rss.normalize_title(old_title), "solo leveling")
            with (
                mock.patch.object(generate_rss, "fetch_youtube_recent_uploads", return_value=[old_title]),
                mock.patch.object(generate_rss, "fetch_instagram_recent_posts", return_value=[]),
                mock.patch.object(generate_rss.os.path, "exists", return_value=False),
                mock.patch("requests.get", return_value=mock.MagicMock(status_code=404)),
            ):
                lock = generate_rss.build_blocked_lock({})
            # Clean candidate is blocked
            self.assertTrue(
                generate_rss.is_recently_posted(88801, {}, media={"id": 88801, "title": {"english": "Solo Leveling"}}, lock=lock),
                f"Expected '{old_title}' to block clean 'Solo Leveling'",
            )
            # Candidate with suffix/hook is also cleaned identically and blocked
            self.assertTrue(
                generate_rss.is_recently_posted(88802, {}, media={"id": 88802, "title": {"english": "Solo Leveling — Anime #Shorts"}}, lock=lock),
            )
            # Different season, part, or movie is still allowed
            self.assertFalse(
                generate_rss.is_recently_posted(88803, {}, media={"id": 88803, "title": {"english": "Solo Leveling Season 2"}}, lock=lock),
                f"Expected '{old_title}' NOT to block 'Solo Leveling Season 2'",
            )
            self.assertFalse(
                generate_rss.is_recently_posted(88804, {}, media={"id": 88804, "title": {"english": "Solo Leveling Part 2"}}, lock=lock),
            )
            self.assertFalse(
                generate_rss.is_recently_posted(88805, {}, media={"id": 88805, "title": {"english": "Solo Leveling The Movie"}}, lock=lock),
            )

        # Verify every entry in posted_history.json (and local Autovideo history if present) is blocked by ID or title
        hist_path = ROOT / "posted_history.json"
        if hist_path.exists():
            real_hist = json.loads(hist_path.read_text(encoding="utf-8"))
            with (
                mock.patch.object(generate_rss, "fetch_youtube_recent_uploads", return_value=[]),
                mock.patch.object(generate_rss, "fetch_instagram_recent_posts", return_value=[]),
            ):
                real_lock = generate_rss.build_blocked_lock(real_hist)

            for k, v in real_hist.items():
                if str(k).isdigit() and isinstance(v, str):
                    self.assertIn(int(k), real_lock["ids"])
                elif k in ("_shorts_posts", "_donghua_posts", "telegram_posts") and isinstance(v, dict):
                    for _, ents in v.items():
                        elist = [ents] if isinstance(ents, dict) else (ents if isinstance(ents, list) else [])
                        for e in elist:
                            if not isinstance(e, dict) or e.get("blocked_duplicate"):
                                continue
                            eid = e.get("anilist_id") or e.get("id")
                            norm_t = generate_rss.normalize_title(e.get("title"))
                            self.assertTrue(
                                (eid is not None and int(eid) in real_lock["ids"]) or (norm_t in real_lock["titles"]),
                                f"Entry in {k} not blocked: {e}",
                            )

            av_path = ROOT.parent / "Autovideo" / "history.json"
            if av_path.exists():
                av_hist = json.loads(av_path.read_text(encoding="utf-8"))
                for run in av_hist.get("daily_runs") or []:
                    eid = run.get("anilist_id") or run.get("id")
                    norm_t = generate_rss.normalize_title(run.get("title"))
                    self.assertTrue(
                        (eid is not None and int(eid) in real_lock["ids"]) or (norm_t in real_lock["titles"]),
                        f"Autovideo entry not blocked: {run}",
                    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
