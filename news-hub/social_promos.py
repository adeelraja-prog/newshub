"""Monitor Adeel Raja's own public social posts and queue Facebook link promotions.

Requires official API credentials for X, Instagram Graph API and TikTok Display API.
No scraping, password login, or third-party feed bridge is used.
"""
import os
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import requests

UA = {"User-Agent": "AdeelRajaNewsHub/1.0"}
BASE = "https://graph.facebook.com/v27.0"


def _env(name):
    return os.getenv(name, "").strip()


def _get(url, headers=None, params=None):
    r = requests.get(url, headers=headers or UA, params=params, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:240]}")
    return r.json()


def _stamp(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    return str(value or "")


def _x_posts():
    token = _env("X_BEARER_TOKEN")
    if not token:
        return None, "X_BEARER_TOKEN is not configured"
    user_id = _env("X_USER_ID")
    username = _env("X_USERNAME") or "adeelraja"
    headers = {"Authorization": f"Bearer {token}", **UA}
    if not user_id:
        user = _get(f"https://api.x.com/2/users/by/username/{quote(username)}", headers=headers).get("data", {})
        user_id = user.get("id")
    if not user_id:
        raise RuntimeError("Could not resolve the configured X username")
    data = _get(f"https://api.x.com/2/users/{user_id}/tweets", headers=headers,
                params={"max_results": 20, "exclude": "replies,retweets",
                        "tweet.fields": "created_at"})
    rows = []
    for p in data.get("data", []):
        pid = str(p.get("id") or "")
        if pid:
            rows.append({"platform": "x", "id": pid, "title": (p.get("text") or "")[:180],
                         "text": (p.get("text") or "")[:700],
                         "url": f"https://x.com/{username}/status/{pid}",
                         "created_at": p.get("created_at", "")})
    return rows, None


def _instagram_posts():
    token, user_id = _env("IG_ACCESS_TOKEN"), _env("IG_USER_ID")
    if not token or not user_id:
        return None, "IG_ACCESS_TOKEN or IG_USER_ID is not configured"
    data = _get(f"{BASE}/{user_id}/media", params={
        "fields": "id,caption,media_type,permalink,timestamp",
        "limit": 20, "access_token": token})
    rows = []
    for p in data.get("data", []):
        pid, url = str(p.get("id") or ""), p.get("permalink") or ""
        if pid and url:
            rows.append({"platform": "instagram", "id": pid,
                         "title": (p.get("caption") or "New Instagram post")[:180],
                         "text": (p.get("caption") or "")[:700], "url": url,
                         "created_at": p.get("timestamp", "")})
    return rows, None


def _tiktok_posts():
    token = _env("TIKTOK_ACCESS_TOKEN")
    if not token:
        return None, "TIKTOK_ACCESS_TOKEN is not configured"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **UA}
    r = requests.post("https://open.tiktokapis.com/v2/video/list/?fields=id,title,video_description,share_url,create_time",
                      headers=headers, json={"max_count": 20}, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"TikTok HTTP {r.status_code}: {r.text[:240]}")
    payload = r.json()
    if payload.get("error", {}).get("code") not in (None, "ok"):
        raise RuntimeError(f"TikTok API: {payload['error']}")
    rows = []
    for p in payload.get("data", {}).get("videos", []):
        pid, url = str(p.get("id") or ""), p.get("share_url") or ""
        if pid and url:
            title = p.get("title") or p.get("video_description") or "New TikTok video"
            rows.append({"platform": "tiktok", "id": pid, "title": title[:180],
                         "text": (p.get("video_description") or title)[:700], "url": url,
                         "created_at": _stamp(p.get("create_time"))})
    return rows, None


# Only X is in scope for this monitor alongside the YouTube channels.
# Facebook is the publishing destination; Instagram and TikTok are not polled.
POLLERS = {
    "x": (_x_posts, 2),
}


def poll_social(state, now):
    """Poll each configured source on its own interval; seed first run without backfill."""
    result = {"checked": {}, "new": [], "seeded": {}, "skipped": [], "errors": []}
    seen = state.setdefault("social_seen", {})
    checks = state.setdefault("social_last_checked", {})
    for platform, (poller, interval_h) in POLLERS.items():
        configured, warning = poller, None
        try:
            # Avoid hitting APIs on every newsroom cycle.
            last = checks.get(platform)
            if last:
                try:
                    from datetime import datetime
                    dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
                    if now - dt < timedelta(hours=interval_h):
                        result["skipped"].append(platform)
                        continue
                except Exception:
                    pass
            rows, warning = poller()
            if rows is None:
                result["skipped"].append(platform)
                result["errors"].append(f"{platform}: {warning}")
                continue
            result["checked"][platform] = len(rows)
            if platform not in seen:
                seen[platform] = [str(p["id"]) for p in rows]
                result["seeded"][platform] = len(rows)
            else:
                known = set(str(x) for x in seen.get(platform, []))
                fresh = [p for p in rows if str(p["id"]) not in known]
                result["new"].extend(fresh)
                seen[platform] = list(dict.fromkeys(
                    [str(p["id"]) for p in rows] + list(known)))[:500]
            checks[platform] = now.isoformat()
        except Exception as exc:
            result["errors"].append(f"{platform}: {str(exc)[:240]}")
    return result


def promo_caption(post):
    text = " ".join((post.get("text") or post.get("title") or "").split()).strip()
    if len(text) > 500:
        text = text[:497].rsplit(" ", 1)[0] + "..."
    label = {"x": "X", "instagram": "Instagram", "tiktok": "TikTok"}.get(post["platform"], post["platform"])
    return f"New from Adeel Raja on {label}:\n\n{text}\n\nOriginal post: {post['url']}\n\nFollow Adeel Raja – The Story Behind The Story."
