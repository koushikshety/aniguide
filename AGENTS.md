# AGENTS.md — Mandatory Engineering Rules for Coding Agents

1. Read `PIPELINE_RULES.md` before editing any file. Every rule **R1–R10** is a hard invariant.
2. **Never hardcode fixes for a single anime/donghua title.** All logic (caption cleaning, cover-crop, card pacing, release-date CTA) must be 100% dynamic for all future Shorts.
3. **Never weaken existing protections:** keep 30-day cross-repo locks, daily quotas (`3/day` IST total: `aniguide` 9 AM = `1 JP + 1 CN`, `Autovideo` 6 PM = `1`), per-platform YT/IG/Telegram idempotency, `22s` per-key RPM pacer, `429` circuit breaker, and `@KomaVeltMangaHub` / `Komavelt.png` branding intact.
4. **Never add `on.schedule:` to `.github/workflows/*.yml`** (`cron-job.org` is the sole scheduler).
5. **Pre-upload gate:** `quality_gate.py` MUST pass before any YouTube, Instagram, or Telegram upload.
6. **Zero-regression gate:** Always run `python3 tests/test_regression_all.py` and confirm 100% pass (0 failures, 0 skipped checks) before committing or pushing.
