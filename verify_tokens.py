#!/usr/bin/env python3
"""Read-only token verification script for KomaVelt aniguide repository secrets."""
import os
import sys
import time
import urllib.parse

import requests

GRAPH_VERSION = "v21.0"
EXPIRY_WARN_DAYS = 7
SECRET_ENV_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "IG_ACCESS_TOKEN",
    "IG_USER_ID",
    "YT_CLIENT_ID",
    "YT_CLIENT_SECRET",
    "YT_REFRESH_TOKEN",
)


def send_optional_telegram_alert(message):
    """Send an alert via TELEGRAM_BOT_TOKEN only if an admin/alert chat ID is configured in env."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = (
        os.getenv("TELEGRAM_ALERT_CHAT_ID", "").strip()
        or os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()
        or os.getenv("TELEGRAM_CHAT_ID", "").strip()
    )
    if not token or not chat_id:
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": _mask_secrets(message)[:3900]},
            timeout=15,
        )
        if resp.ok:
            print("[Alert] Sent token alert to configured Telegram chat.")
            return True
        print(f"[Alert] Warning: Telegram alert failed: {_extract_error(resp)}")
    except Exception as err:
        print(f"[Alert] Warning: Telegram alert error: {_mask_secrets(err)}")
    return False


def _mask_secrets(text, mask_values=None):
    """Scrub all secret values (raw and URL-encoded) from log/error strings."""
    out = str(text or "")
    candidates = set(mask_values or [])
    for key in SECRET_ENV_KEYS:
        val = os.getenv(key, "").strip()
        if val:
            candidates.add(val)
    for secret in sorted(candidates, key=len, reverse=True):
        if len(secret) >= 4:
            out = out.replace(secret, "***")
            encoded = urllib.parse.quote(secret, safe="")
            if encoded and encoded != secret:
                out = out.replace(encoded, "***")
    return out


def _extract_error(resp):
    """Extract clean, readable API error details without leaking secrets."""
    try:
        data = resp.json()
    except Exception:
        return f"HTTP {resp.status_code}: {_mask_secrets(resp.text[:400])}"
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or str(err)
            code = err.get("code")
            subcode = err.get("error_subcode")
            parts = [f"HTTP {resp.status_code}", _mask_secrets(msg)]
            if code is not None:
                parts.append(f"code={code}")
            if subcode is not None:
                parts.append(f"subcode={subcode}")
            return " | ".join(parts)
        if data.get("error_description") or err:
            desc = data.get("error_description") or ""
            return f"HTTP {resp.status_code}: {_mask_secrets(f'{err} {desc}'.strip())}"
        if data.get("description"):
            return f"HTTP {resp.status_code}: {_mask_secrets(data['description'])}"
    return f"HTTP {resp.status_code}: {_mask_secrets(str(data)[:400])}"


def check_telegram():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("[Telegram] FAIL: Missing TELEGRAM_BOT_TOKEN.")
        return False
    try:
        resp = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=20)
        if resp.status_code != 200:
            print(f"[Telegram] FAIL: {_extract_error(resp)}")
            return False
        data = resp.json()
        if not data.get("ok") or not isinstance(data.get("result"), dict):
            print(f"[Telegram] FAIL: Unexpected response: {_mask_secrets(data)}")
            return False
        username = data["result"].get("username") or data["result"].get("first_name") or "unknown"
        print(f"[Telegram] OK: Connected as @{username}")
        return True
    except Exception as err:
        print(f"[Telegram] FAIL: {_mask_secrets(err)}")
        return False


def _check_instagram_expiry(token, warnings):
    """Best-effort Meta debug_token expiry check; returns False only if token is explicitly invalid/expired."""
    try:
        resp = requests.get(
            f"https://graph.facebook.com/{GRAPH_VERSION}/debug_token",
            params={"input_token": token, "access_token": token},
            timeout=15,
        )
        if resp.status_code != 200:
            return True
        data = (resp.json() or {}).get("data") or {}
        if not isinstance(data, dict) or not data:
            return True
        if data.get("is_valid") is False:
            print("[Instagram] FAIL: IG_ACCESS_TOKEN is marked invalid by Meta debug_token. Refresh IG_ACCESS_TOKEN in GitHub Secrets.")
            return False
        now_ts = int(time.time())
        for field in ("expires_at", "data_access_expires_at"):
            exp = int(data.get(field) or 0)
            if exp <= 0:
                continue
            rem_sec = exp - now_ts
            if rem_sec <= 0:
                print(f"[Instagram] FAIL: IG_ACCESS_TOKEN {field} has expired. Refresh IG_ACCESS_TOKEN in GitHub Secrets.")
                return False
            rem_days = rem_sec / 86400.0
            if rem_days <= EXPIRY_WARN_DAYS:
                msg = (
                    f"[Instagram] WARNING: IG_ACCESS_TOKEN ({field}) expires in {rem_days:.1f} day(s). "
                    "Renew and update IG_ACCESS_TOKEN in GitHub Secrets before it breaks publishing."
                )
                print(msg)
                warnings.append(msg)
    except Exception:
        pass
    return True


def check_instagram(warnings=None):
    if warnings is None:
        warnings = []
    token = os.getenv("IG_ACCESS_TOKEN", "").strip()
    ig_user_id = os.getenv("IG_USER_ID", "").strip()
    if not token or not ig_user_id:
        print("[Instagram] FAIL: Missing IG_ACCESS_TOKEN or IG_USER_ID.")
        return False

    if not _check_instagram_expiry(token, warnings):
        return False

    endpoints = [
        (
            "graph.facebook.com",
            f"https://graph.facebook.com/{GRAPH_VERSION}/{ig_user_id}",
            {"fields": "id,username", "access_token": token},
        ),
        (
            "graph.instagram.com",
            f"https://graph.instagram.com/{GRAPH_VERSION}/me",
            {"fields": "user_id,username", "access_token": token},
        ),
    ]

    errors = []
    for label, url, params in endpoints:
        try:
            resp = requests.get(url, params=params, timeout=20)
            if resp.status_code != 200:
                errors.append(f"{label}: {_extract_error(resp)}")
                continue
            data = resp.json()
            returned_id = str(data.get("id") or data.get("user_id") or "").strip()
            username = str(data.get("username") or "").strip()
            if not returned_id:
                errors.append(f"{label}: Missing id/user_id in response: {_mask_secrets(data)}")
                continue
            if returned_id != ig_user_id:
                errors.append(
                    f"{label}: Returned account ID does not match IG_USER_ID "
                    f"(username=@{username or 'unknown'})."
                )
                continue
            print(f"[Instagram] OK ({label}): Connected as @{username or 'unknown'} (IG_USER_ID verified)")
            return True
        except Exception as err:
            errors.append(f"{label}: {_mask_secrets(err)}")

    print(f"[Instagram] FAIL: {' ; '.join(errors)}")
    return False


def check_youtube():
    client_id = os.getenv("YT_CLIENT_ID", "").strip()
    client_secret = os.getenv("YT_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("YT_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        print("[YouTube] FAIL: Missing YT_CLIENT_ID, YT_CLIENT_SECRET, or YT_REFRESH_TOKEN.")
        return False

    access_token = ""
    try:
        tok_resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=20,
        )
        if tok_resp.status_code != 200:
            print(f"[YouTube] FAIL (OAuth refresh): {_extract_error(tok_resp)}")
            return False
        tok_data = tok_resp.json()
        access_token = str(tok_data.get("access_token") or "").strip()
        if not access_token:
            print(f"[YouTube] FAIL (OAuth refresh): Missing access_token in response.")
            return False

        ch_resp = requests.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet,status", "mine": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=20,
        )
        if ch_resp.status_code != 200:
            print(f"[YouTube] FAIL (Channels API): {_extract_error(ch_resp)}")
            return False
        ch_data = ch_resp.json()
        items = ch_data.get("items") or []
        if not items:
            print("[YouTube] FAIL (Channels API): Token valid but no YouTube channel found for this account.")
            return False
        title = (items[0].get("snippet") or {}).get("title") or "unknown"

        # Verify OAuth scopes include upload/thumbnail/status permissions (without printing token)
        ti_resp = requests.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"access_token": access_token},
            timeout=15,
        )
        if ti_resp.status_code == 200:
            scopes = set(str((ti_resp.json() or {}).get("scope") or "").split())
            upload_scopes = {
                "https://www.googleapis.com/auth/youtube",
                "https://www.googleapis.com/auth/youtube.upload",
                "https://www.googleapis.com/auth/youtube.force-ssl",
            }
            if scopes and not (scopes & upload_scopes):
                print(f"[YouTube] FAIL: Token missing upload/thumbnail scope (granted: {sorted(scopes)})")
                return False
        print(f"[YouTube] OK: Connected channel '{title}' (status + upload/thumbnail scopes verified)")
        return True
    except Exception as err:
        print(f"[YouTube] FAIL: {_mask_secrets(err, [access_token])}")
        return False


def main():
    warnings = []
    results = [
        ("Telegram", check_telegram()),
        ("Instagram", check_instagram(warnings=warnings)),
        ("YouTube", check_youtube()),
    ]
    failed = [name for name, ok in results if not ok]
    if failed:
        msg = f"Token verification failed for: {', '.join(failed)}. Check GitHub Actions logs and refresh expired secrets."
        print(msg)
        send_optional_telegram_alert(f"⚠️ KomaVelt aniguide {msg}")
        sys.exit(1)
    if warnings:
        send_optional_telegram_alert("⚠️ KomaVelt aniguide token warning:\n" + "\n".join(warnings))
    print("All 6 secrets verified successfully (Telegram, Instagram, YouTube).")


if __name__ == "__main__":
    main()
