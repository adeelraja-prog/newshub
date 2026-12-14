#!/usr/bin/env python3
"""Adeel Raja News Hub: ten-minute Facebook newsroom pipeline.

Collect -> cluster -> trusted publisher fast lane / ordinary AI desk -> write -> queue
-> durably checkpoint -> publish at most one due Facebook Page post per run.
"""
import calendar
import glob
import html
import json
import os
import re
import sys
import time
import subprocess
from urllib.parse import parse_qs, unquote, urlparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import requests

import editorial as ed
import poster
import news_memory as nm
import controversy as controversy_desk
import editorial_quality as eq
import editorial_policy as ep
import youtube_promo as yt
import social_promos as sp
from sources import SOURCES, TRUSTED_PUBLISHERS

try:
    from sources import BLOCKED_NAMES, BLOCKED_EXACT, BLOCKED_HOST_ENDINGS
except ImportError:
    BLOCKED_NAMES, BLOCKED_EXACT, BLOCKED_HOST_ENDINGS = [], [], ()

try:
    from sources import TRENDS_URLS
except ImportError:  # an older sources.py without the trends list must not stop the bot
    TRENDS_URLS = ["https://trends.google.com/trending/rss?geo=PK"]

try:
    import trafilatura
except ImportError:
    trafilatura = None

PKT = timezone(timedelta(hours=5))
UA = {"User-Agent": "Mozilla/5.0 (compatible; NewsHubBot/2.0)"}
STATE_DIR = env_dir = os.getenv("STATE_DIR", ".").strip() or "."   # the workflow keeps saved memory on its own branch
STATE_FILE, QUEUE_FILE = os.path.join(STATE_DIR, "state.json"), os.path.join(STATE_DIR, "queue.json")
REVIEW_ARCHIVE_FILE = os.path.join(STATE_DIR, "review_archive.json")
POSTER_DIR = "posters"
CATEGORIES = ["politics", "economy", "security", "sports", "world", "courts", "disaster", "health",
              "tech", "tech_ai", "tech_gadgets", "tech_mobile", "tech_laptop", "tech_apps",
              "science", "weather", "fashion", "lifestyle", "crime", "war", "us_politics", "other"]


def env(name, default=""):
    return os.getenv(name, default).strip()


def fnum(name, default):
    return int(env(name, str(default)))


MODEL = env("GEMINI_MODEL", "gemini-3.8-flash")
DRY_RUN = env("DRY_RUN") == "1"
HANDLE = env("HANDLE", "@adeelrajaviews")
# --- schedule (all configurable) ---
MAX_PER_DAY = fnum("MAX_PER_DAY", 144)           # ten-minute cadence, 24 hours a day
DAILY_TARGET = MAX_PER_DAY  # operational capacity: one Facebook poster every 10 minutes, 24/7 PKT
BREAKING_EXTRA = fnum("BREAKING_EXTRA", 20)      # breaking news is effectively never blocked by the daily limit
BREAKING_GAP_MIN = fnum("BREAKING_GAP_MIN", 10)  # minimum gap after any post (breaking and YouTube promos)
ANALYSIS_EVERY_MIN = fnum("ANALYSIS_EVERY_MIN", 10)  # Gemini analysis cadence (collecting happens every run)
FORCE_PRE = fnum("FORCE_ANALYSIS_SCORE", 70)     # a very strong story triggers analysis immediately
DEPTH_SKIP = fnum("QUEUE_DEPTH_SKIP", 24)        # replenish only below the 24-story buffer threshold
QUEUE_CAP = fnum("QUEUE_CAP", 28)                 # hard cap for normal approved stories
WINDOW_START, WINDOW_END = fnum("WINDOW_START", 0), fnum("WINDOW_END", 24)   # PKT hours; 24/7 publishing
SELECT_N = fnum("SELECT_N", 6)                   # add up to six approved stories per analysis cycle
QUEUE_TTL_H = fnum("QUEUE_TTL_HOURS", 6)           # hours after its slot before a queued story is dropped
MAX_AHEAD_H = fnum("MAX_AHEAD_HOURS", 6)          # do not queue stories that would post later than this
# --- editorial thresholds ---
MIN_CONFIDENCE, MIN_COMPOSITE = fnum("MIN_CONFIDENCE", 65), fnum("MIN_COMPOSITE", 55)
FILL_COMPOSITE = fnum("FILL_COMPOSITE", 52)       # verified current stories can fill normal slots
BREAK_URGENCY, BREAK_CONFIDENCE = fnum("BREAK_URGENCY", 90), fnum("BREAK_CONFIDENCE", 80)
ANALYSE_TOP = fnum("ANALYSE_TOP", 30)
POOL_HOURS = fnum("POOL_HOURS", 8)
YT_MAX_AGE_H = fnum("YT_MAX_AGE_HOURS", 24)

USAGE = {"calls": 0, "prompt_tokens": 0, "output_tokens": 0, "errors": [], "providers_used": None, "ai_unavailable": False}


# ---------- helpers ----------
def now():
    f = env("FAKE_NOW")  # testing only
    return datetime.fromisoformat(f) if f else datetime.now(timezone.utc)


def clean(text):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def entry_time(e):
    for key in ("published_parsed", "updated_parsed"):
        t = e.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), timezone.utc)
    return None


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, type(default)):
            raise ValueError(f"unexpected JSON root type in {path}")
        return data
    except FileNotFoundError:
        return default
    except Exception as ex:
        # Preserve a damaged state file for diagnosis instead of silently overwriting it.
        backup = f"{path}.corrupt-{int(time.time())}"
        try:
            os.replace(path, backup)
            print(f"[state] invalid {path} preserved as {backup}: {ex}")
        except OSError:
            print(f"[state] invalid {path}; could not preserve original: {ex}")
        return default


def save_json(path, data):
    # Atomic replace: an interrupted write must not leave half a JSON document.
    import tempfile
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".newshub-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def parse(s):
    return datetime.fromisoformat(s)


def valid_timestamp(value):
    try:
        return bool(value) and isinstance(value, str) and parse(value).tzinfo is not None
    except (TypeError, ValueError, OverflowError):
        return False


def pkt(dt):
    return dt.astimezone(PKT).strftime("%a %d %b, %I:%M %p PKT")


# Audience prime-time windows are evaluated in each audience's own timezone.
# Pakistan remains the primary desk; UK, Gulf and North American windows guide diaspora/global selection.
AUDIENCE_MARKETS = {
    "Pakistan": ("Asia/Karachi", 19, 23),
    "Gulf": ("Asia/Dubai", 19, 22),
    "Saudi Arabia": ("Asia/Riyadh", 19, 22),
    "UK": ("Europe/London", 18, 22),
    "North America East": ("America/Toronto", 18, 22),
    "North America West": ("America/Vancouver", 18, 22),
    "Australia": ("Australia/Sydney", 18, 22),
}


def active_prime_markets(instant):
    active = []
    for market, (zone, start, end) in AUDIENCE_MARKETS.items():
        local = instant.astimezone(ZoneInfo(zone))
        if start <= local.hour < end:
            active.append(market)
    return active


def audience_clock_context(instant):
    rows = []
    for market, (zone, start, end) in AUDIENCE_MARKETS.items():
        local = instant.astimezone(ZoneInfo(zone))
        peak = "PRIME TIME" if start <= local.hour < end else "outside prime time"
        rows.append(f"{market}: {local.strftime('%a %I:%M %p')} local ({peak}; target {start:02d}:00-{end:02d}:00)")
    active = active_prime_markets(instant)
    return "Active prime-time markets: " + (", ".join(active) if active else "none") + ". Local clocks: " + "; ".join(rows)


def choose_poster_language(story, slot):
    """Urdu remains default; English is targeted to global stories and diaspora prime-time slots."""
    market = str(story.get("target_market") or "").strip().lower()
    scope = str(story.get("scope") or "").lower()
    global_impact = int(story.get("global_impact") or 0)
    active = set(active_prime_markets(slot))
    # A major international story gets an English-first creative when its audience market is active.
    if scope == "international" and (global_impact >= 80 or market in {
        "uk", "gulf", "north america", "global", "united states", "canada", "united kingdom"
    }):
        if market in ("uk", "united kingdom") and "UK" in active:
            return "en"
        if market in ("gulf", "uae") and "Gulf" in active:
            return "en"
        if market in ("saudi arabia", "saudi") and "Saudi Arabia" in active:
            return "en"
        if market in ("north america", "united states", "canada", "usa") and (
            "North America East" in active or "North America West" in active
        ):
            return "en"
        if market in ("global", "world") and active:
            return "en"
    # Pakistan remains the core audience. During overseas-diaspora evening peaks,
    # deliberately allocate one in four eligible Pakistan stories to English.
    # Gulf/Saudi evening gets a lighter one-in-five English mix; Australia is included too.
    diaspora_prime = bool(active.intersection({
        "UK", "Gulf", "Saudi Arabia", "North America East", "North America West", "Australia"
    }))
    if diaspora_prime and scope in ("national", "provincial"):
        import hashlib
        key = str(story.get("id") or story.get("cluster", {}).get("id") or story.get("event") or "")
        digest = int(hashlib.sha1(key.encode("utf-8")).hexdigest()[:8], 16)
        divisor = 5 if active.intersection({"Gulf", "Saudi Arabia"}) and not active.intersection(
            {"UK", "North America East", "North America West", "Australia"}) else 4
        if digest % divisor == 0:
            return "en"
    return "ur"


def is_trusted_publisher_story(story):
    """Trusted fast-lane status requires the original article URL to match an approved domain."""
    original = story.get("original_source") or {}
    original_record = {
        "source": original.get("name", ""),
        "link": original.get("url", ""),
        "publisher_url": original.get("publisher_url") or original.get("url", ""),
    }
    if is_fast_lane_member(original_record):
        return True
    cluster = story.get("cluster") or {}
    records = [cluster.get("lead") or {}]
    records.extend(m for m in (cluster.get("members") or []) if isinstance(m, dict))
    return any(is_fast_lane_member(record) for record in records)


# ---------- 1. collect ----------
def collect_new(state):
    t0 = now()
    # Strict freshness: a 10-minute poll must not make undated/old stories look new.
    since = t0 - timedelta(hours=fnum("INGEST_LOOKBACK_HOURS", 3))
    if valid_timestamp(state.get("last_run")):
        since = max(since, parse(state["last_run"]))
    since -= timedelta(minutes=12)
    if not isinstance(state.get("seen"), dict):
        state["seen"] = {}
    seen = state["seen"]
    items, ids = [], set()
    stats = {}
    source_health = []

    def fetch_source(src):
        try:
            response = requests.get(src["url"], headers=UA, timeout=8)
            response.raise_for_status()
            parsed = feedparser.parse(response.content)
            return src, response.status_code, parsed, None
        except Exception as ex:
            return src, "ERROR", None, str(ex)

    # Fetch sources concurrently: expanding coverage must not make each newsroom
    # cycle wait serially for every slow or unavailable publisher.
    with ThreadPoolExecutor(max_workers=16) as pool:
        fetched_sources = list(pool.map(fetch_source, SOURCES))

    for src, status, feed, error in fetched_sources:
        if error:
            print(f"[warn] {src['name']} failed: {error}")
            source_health.append((src["name"], "ERROR", 0, True))
            stats[src["name"]] = stats.get(src["name"], 0)
            continue
        source_health.append((src["name"], status, len(feed.entries), bool(getattr(feed, "bozo", False))))
        if not feed.entries:
            print(f"[warn] {src['name']} returned an empty/unreadable feed (HTTP {status})")
        for e in feed.entries:
            # A single malformed entry must not abort the remaining feeds or newsroom run.
            try:
                name = src["name"]
                link, title = e.get("link", ""), clean(e.get("title", ""))
                publisher_url = link
                if not link or not title:
                    continue
                iid = ed.hashlib.sha1(ed.canonical_url(link).encode()).hexdigest()[:12]
                if iid in seen or iid in ids:
                    continue
                ts = entry_time(e)
                # Missing timestamps are not proof of freshness: reject instead of stamping now.
                if ts is None:
                    stats[src["name"] + " · missing timestamp"] = stats.get(src["name"] + " · missing timestamp", 0) + 1
                    continue
                if ts > t0 + timedelta(minutes=5) or ts < since:
                    continue
                snippet = clean(e.get("summary", ""))[:300]
                source_verified = src["kind"] != "gnews"
                tags = e.get("tags") or []
                if isinstance(tags, dict):
                    tags = [tags]
                tag_text = " ".join(
                    str(tag.get("term") or tag.get("label") or "")
                    for tag in tags if isinstance(tag, dict)
                )
                explicit_breaking = bool(re.match(
                    r"^\s*(?:\[?breaking\]?|just in|developing|live\s*[:—-])(?:\b|\s)",
                    title, re.I
                )) or bool(re.search(r"\bbreaking news\b", tag_text, re.I))
                if src["kind"] == "gnews":
                    source_obj = e.get("source")
                    st = source_obj.get("title") if isinstance(source_obj, dict) else ""
                    source_href = (source_obj.get("href") or source_obj.get("url")) if isinstance(source_obj, dict) else ""
                    if source_href:
                        publisher_url = str(source_href)
                    if st:
                        name = clean(st)
                        source_verified = True
                    else:
                        query = parse_qs(urlparse(src["url"]).query).get("q", [""])[0]
                        source_verified = bool(re.search(r"\bsite:[a-z0-9.-]+", unquote(query), re.I))
                    title = re.sub(r"\s+-\s+[^-]+$", "", title)
                # Indian publishers and Pakistan-related international-desk items are excluded here.
                if is_blocked(name, publisher_url, title + " " + snippet) or has_devanagari(title + " " + snippet):
                    BLOCKED_COUNT[0] += 1
                    continue
                media = e.get("media_thumbnail") or e.get("media_content") or []
                if isinstance(media, dict):
                    media = [media]
                image_url = next((x.get("url") for x in media if isinstance(x, dict) and x.get("url")), "")
                links = e.get("links") or []
                if isinstance(links, dict):
                    links = [links]
                if not image_url:
                    image_url = next((x.get("href") for x in links
                                      if isinstance(x, dict) and x.get("rel") == "enclosure"
                                      and str(x.get("type", "")).startswith("image/")), "")
                ids.add(iid)
                stats[name] = stats.get(name, 0) + 1
                items.append({"id": iid, "source": name, "kind": src["kind"], "title": title,
                              "snippet": snippet, "link": link, "image_url": image_url,
                              "breaking_label": explicit_breaking, "source_verified": source_verified,
                              "publisher_url": publisher_url, "ts": iso(ts)})
            except Exception as entry_error:
                key = src.get("name", "unknown") + " · malformed entry"
                stats[key] = stats.get(key, 0) + 1
                print(f"[source-health] skipped malformed entry from {src.get('name','unknown')}: {entry_error}")
                continue
    ok_sources = sum(1 for _, status, count, bozo in source_health if status == 200 and count > 0 and not bozo)
    empty_sources = sum(1 for _, status, count, _ in source_health if status != "ERROR" and count == 0)
    failed_sources = sum(1 for _, status, count, _ in source_health if status == "ERROR")
    malformed_sources = sum(1 for _, status, count, bozo in source_health if bozo)
    active_names = [name for name, status, count, bozo in source_health if status == 200 and count > 0 and not bozo]
    SOURCE_HEALTH[:] = source_health
    fast_lane_groups = {
        "Geo News": ("Geo News Fast Lane", "Geo News"),
        "ARY News": ("ARY News Fast Lane", "ARY News"),
        "Samaa": ("Samaa Fast Lane", "Samaa TV Search", "Samaa TV"),
        "Express News": ("Express News Fast Lane", "Express News TV Search", "Express News TV"),
        "Dawn": ("Dawn Fast Lane", "Dawn Pakistan", "Dawn Latest", "Dawn Search"),
        "Jang": ("Jang Fast Lane", "Jang Urdu"),
        "The News International": ("The News Fast Lane", "The News International"),
        "Express Tribune": ("Express Tribune Fast Lane", "Express Tribune"),
        "Dunya News": ("Dunya News Fast Lane", "Dunya News"),
        "Dunya News TV": ("Dunya News TV Fast Lane", "Dunya News"),
    }
    healthy_names = set(active_names)
    fast_active = sum(1 for names in fast_lane_groups.values() if healthy_names.intersection(names))
    unavailable = [publisher for publisher, names in fast_lane_groups.items()
                   if not healthy_names.intersection(names)]
    SOURCE_HEALTH_SUMMARY.clear()
    SOURCE_HEALTH_SUMMARY.update({"total": len(fast_lane_groups), "active": fast_active,
                                  "unavailable": unavailable})
    print(f"[sources] configured={len(SOURCES)} active={ok_sources} empty={empty_sources} malformed={malformed_sources} failed={failed_sources}")
    print(f"[sources-fast-lane] active={fast_active}/{len(fast_lane_groups)} "
          f"unavailable={', '.join(unavailable) or 'none'}")
    print("[sources-active] " + ", ".join(active_names))
    for name, status, count, bozo in source_health:
        if status == "ERROR" or count == 0 or bozo:
            print(f"[source-health] {name}: status={status} entries={count} malformed={bozo}")
    print(f"[info] collected {len(items)} new items from {len(SOURCES)} configured feeds/searches")
    return items, stats


BLOCKED_COUNT = [0]
SOURCE_HEALTH = []
SOURCE_HEALTH_SUMMARY = {}


def has_devanagari(text):
    """Reject Hindi/Devanagari anywhere in generated poster or caption data."""
    if isinstance(text, dict):
        return any(has_devanagari(value) for value in text.values())
    if isinstance(text, (list, tuple, set)):
        return any(has_devanagari(value) for value in text)
    return bool(re.search(r"[\u0900-\u097F]", str(text or "")))


def has_urdu_script(text):
    """Require Urdu-script content in fields explicitly designated as Urdu."""
    value=str(text or "")
    urdu_letters=len(re.findall(r"[\u0620-\u064A\u066E-\u06D3]",value))
    latin_letters=len(re.findall(r"[A-Za-z]",value))
    total=urdu_letters+latin_letters
    return urdu_letters>=4 and (total==0 or urdu_letters/total>=0.55)


def has_roman_urdu_output(w):
    """Reject Roman Urdu in supplied Urdu fields; an empty poster Urdu line permits English fallback."""
    fields=[w.get("summary_ur")]
    poster_ur = str(w.get("poster_headline_ur") or "").strip()
    if poster_ur:
        fields.append(poster_ur)
    if any(not has_urdu_script(x) for x in fields):
        return True
    visual=w.get("value_addition") or {}
    if isinstance(visual,dict) and visual.get("type") not in (None,"none"):
        title_ur=visual.get("title_ur")
        if not has_urdu_script(title_ur):
            return True
        for key in ("points","timeline","evidence_points","data_points"):
            for row in visual.get(key) or []:
                if not isinstance(row,dict): continue
                if key=="data_points":
                    required=(row.get("label_ur"),)
                elif key=="timeline":
                    required=(row.get("text_ur"),)
                else:
                    required=(row.get("label_ur"),row.get("text_ur"))
                if any(not has_urdu_script(value) for value in required):
                    return True
    return False


INTERNATIONAL_DESKS = {
    "bbc.com", "bbc.co.uk", "cnn.com", "aljazeera.com",
}
PAKISTAN_TOPIC = re.compile(
    r"\b(pakistan|pakistani|islamabad|rawalpindi|lahore|karachi|peshawar|quetta|"
    r"sindh|balochistan|khyber pakhtunkhwa|pti|imran khan|shahbaz sharif|"
    r"shehbaz sharif|asif zardari|maryam nawaz|nawaz sharif|pakistan punjab|punjab assembly|"
    r"punjab government|punjab cm|azad kashmir|pakistan-administered kashmir|muzaffarabad|gilgit-baltistan)\b|پاکستان|اسلام آباد|راولپنڈی|لاہور|کراچی|پشاور|کوئٹہ",
    re.I,
)


def is_international_pakistan_item(name, link, text=""):
    """The user excludes Pakistan-related reports from BBC, CNN and Al Jazeera."""
    n = (name or "").lower().strip()
    host = urlparse(link or "").hostname or ""
    host = host.removeprefix("www.")
    international = any(host == d or host.endswith("." + d) for d in INTERNATIONAL_DESKS)
    international = international or n in {
        "bbc", "bbc news", "bbc world", "bbc india", "bbc india politics",
        "bbc india entertainment", "bbc india sports and culture", "bbc india general desk", "bbc india economy",
        "cnn", "cnn news", "cnn international", "cnn india politics",
        "cnn india entertainment", "cnn india sports and culture", "cnn india general desk",
        "al jazeera", "al jazeera english", "al jazeera india politics",
        "al jazeera india entertainment", "al jazeera india sports and culture",
        "al jazeera india general desk", "al jazeera india public affairs",
        "bbc india general desk", "cnn india general desk", "al jazeera india general desk",
        "bbc india economy", "al jazeera india public affairs",
    }
    return international and bool(PAKISTAN_TOPIC.search((text or "") + " " + n))


INDIA_TOPIC = re.compile(
    r"\b(india|indian|new delhi|delhi|mumbai|kolkata|chennai|bengaluru|bangalore|"
    r"hyderabad|modi|bjp|lok sabha|rajya sabha|bollywood|ipl|indian premier league)\b",
    re.I,
)


def is_approved_india_source(name, link):
    # India stories require original-publisher domain provenance; a Google News
    # display label or search-lane label alone is not sufficient.
    host = (urlparse(link or "").hostname or "").removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in INTERNATIONAL_DESKS)

def is_blocked(name, link, text=""):
    """Reject Indian outlets and India stories from any publisher except BBC, CNN and Al Jazeera."""
    n = (name or "").lower().strip()
    # An approved original international publisher is allowed, except for Pakistan-related reports.
    if is_approved_india_source(name, link):
        return is_international_pakistan_item(name, link, text)
    if n in BLOCKED_EXACT or any(b in n for b in BLOCKED_NAMES):
        return True
    host = urlparse(link or "").hostname or ""
    host = host.removeprefix("www.")
    indian_host = bool(BLOCKED_HOST_ENDINGS) and (
        host.endswith(tuple(BLOCKED_HOST_ENDINGS))
        or any(host == d or host.endswith("." + d) for d in BLOCKED_HOST_ENDINGS if not d.startswith("."))
    )
    # Include the search-lane label as well as the headline/snippet: a Reuters India
    # search result may have a headline that never repeats the country name.
    india_from_unapproved_source = bool(INDIA_TOPIC.search((text or "") + " " + n)) and not is_approved_india_source(name, link)
    return indian_host or india_from_unapproved_source or is_international_pakistan_item(name, link, text)


def fetch_trends():
    """Combine Google Trends with a timestamp-checked public Pakistan X trend snapshot.
    X trends are discovery signals only; they never verify the underlying claim.
    """
    out=[]; basis=[]
    for url in TRENDS_URLS:
        try:
            r = requests.get(url, headers=UA, timeout=8)
            r.raise_for_status()
            feed = feedparser.parse(r.content)
            for rank, e in enumerate(feed.entries):
                q = clean(e.get("title", ""))
                if q:
                    out.append({"query": q, "traffic": e.get("ht_approx_traffic", ""), "rank": rank,
                                "source": "Google Trends", "tokens": ed.toks(q)})
            if feed.entries:
                basis.append("Google Trends Pakistan")
                break
        except Exception as ex:
            print(f"[warn] Google Trends feed failed: {ex}")
    # Accept only ranked topics from a fresh snapshot; never treat a trend as evidence.
    try:
        xurl="https://twitter-trends.snaplytics.io/pakistan/"
        xr=requests.get(xurl,headers=UA,timeout=8); xr.raise_for_status()
        page=(trafilatura.extract(xr.text) if trafilatura else "") or re.sub(r"<[^>]+>","\n",xr.text)
        page=html.unescape(page)
        stamp=re.search(r"Trending now\s*[—-]\s*([A-Za-z]{3} \d{1,2}, \d{4} \d{2}:\d{2} UTC)",page)
        if not stamp:
            # Some page layouts are not retained by article extraction; retry against server-rendered HTML text.
            page=html.unescape(re.sub(r"<[^>]+>","\n",xr.text))
            stamp=re.search(r"Trending now\s*[—-]\s*([A-Za-z]{3} \d{1,2}, \d{4} \d{2}:\d{2} UTC)",page)
        if not stamp:
            raise ValueError("X trend snapshot has no verifiable update timestamp")
        observed=datetime.strptime(stamp.group(1),"%b %d, %Y %H:%M UTC").replace(tzinfo=timezone.utc)
        age=(datetime.now(timezone.utc)-observed).total_seconds()/3600
        if age < -0.25 or age > 3:
            raise ValueError(f"X trend snapshot is stale ({age:.1f} hours old)")
        section=re.search(r"Trending now[^\n]*\n(.*?)(?:\n(?:1 hour ago|1 hours ago|Trending 1 hour ago|###))",page,re.S|re.I)
        if not section:
            raise ValueError("could not isolate current X trend list")
        count=0
        for line in section.group(1).splitlines():
            hit=re.match(r"\s*(\d{1,2})[.)]\s+(.*)",line)
            if not hit: continue
            rank=int(hit.group(1))-1
            topic=re.sub(r"^#\d+\s*","",hit.group(2)).strip()
            topic=re.sub(r"\s+(?:Politics|Sports|Football|Entertainment|Business & finance)\s*·?.*$","",topic,flags=re.I)
            topic=clean(topic)
            if not topic or rank<0 or rank>=50: continue
            out.append({"query":topic,"traffic":"","rank":rank,"source":"X Pakistan Trends",
                        "observed_at":observed.isoformat(),"tokens":ed.toks(topic)})
            count+=1
        if count:
            basis.append(f"public X Pakistan trend snapshot ({count} topics; {age:.1f}h old)")
            print(f"[trends] loaded {count} timestamp-checked Pakistan X trends")
        else:
            print("[warn] X trend page loaded but no ranked topics could be parsed")
    except Exception as ex:
        print(f"[warn] X trend snapshot unavailable: {str(ex)[:240]}")
    return out, (" + ".join(basis) if basis else "unavailable")


def fetch_article(item):
    """Fetch article text, candidate sources and its publisher-supplied lead image."""
    if item["kind"] not in ("local", "topic"):
        return "", [], item.get("image_url", "")
    try:
        r = requests.get(item["link"], headers=UA, timeout=10)
        text = (trafilatura.extract(r.text) if trafilatura else "") or ""
        image_url = item.get("image_url", "")
        if not image_url:
            from urllib.parse import urljoin
            for tag in re.findall(r"<meta[^>]+>", r.text, re.I):
                if "og:image" not in tag.lower():
                    continue
                hit = re.search(r'content=["]([^"]+)["]', tag, re.I)
                if not hit:
                    hit = re.search(r"content=[']([^']+)[']", tag, re.I)
                if hit:
                    image_url = urljoin(item["link"], html.unescape(hit.group(1)))
                    break
        return text[:1800], ed.extract_candidate_links(r.text), image_url
    except Exception:
        return "", [], item.get("image_url", "")


# ---------- Gemini ----------
MODELS = [m for m in (MODEL, env("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")) if m]
BUDGET = fnum("GEMINI_BUDGET_SECONDS", 90)
THINKING = env("GEMINI_THINKING", "low")
RETRY_CODES = {500, 502, 503, 504}


def _openai_compatible_json(provider, url, key, model, prompt, deadline, extra_headers=None):
    """Call a configured OpenAI-compatible free-tier provider; never silently use a paid model."""
    left = deadline - time.time()
    if left <= 5:
        raise RuntimeError(f"{provider}: shared AI time budget exhausted")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    headers.update(extra_headers or {})
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Return only valid JSON. Follow the user's requested JSON schema exactly. Do not invent facts, sources, quotes, or URLs."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "stream": False,
    }
    USAGE["calls"] += 1
    response = requests.post(url, headers=headers, json=body, timeout=min(55, left))
    if response.status_code != 200:
        raise RuntimeError(f"{provider}: HTTP {response.status_code} {response.text[:180]}")
    payload = response.json()
    content = payload["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(x.get("text", "") for x in content if isinstance(x, dict))
    result = json.loads(content)
    USAGE["providers_used"] = provider
    usage = payload.get("usage") or {}
    USAGE["prompt_tokens"] += usage.get("prompt_tokens", 0) or 0
    USAGE["output_tokens"] += usage.get("completion_tokens", 0) or 0
    print(f"[ai] successful provider: {provider} ({model})")
    return result


def gemini_json(prompt):
    """AI failover chain: Gemini models -> Groq -> OpenRouter free router -> Cloudflare Workers AI.
    Providers are skipped unless their credentials exist. No paid model is selected by this code.
    If all providers fail, callers retain stories for a later run; fact-check remains fail-closed.
    """
    cfg = {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": 16384}
    if THINKING:
        cfg["thinkingConfig"] = {"thinkingLevel": THINKING}
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}
    gemini_key = env("GEMINI_API_KEY")
    deadline = time.time() + BUDGET
    last = "no configured provider succeeded"
    if gemini_key:
        for model in dict.fromkeys(MODELS):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            attempt = 0
            while attempt < 2:
                left = deadline - time.time()
                if left <= 5:
                    break
                try:
                    USAGE["calls"] += 1
                    r = requests.post(url, headers={"x-goog-api-key": gemini_key}, json=body,
                                      timeout=min(35, left))
                    if r.status_code == 200:
                        data = r.json()
                        um = data.get("usageMetadata", {})
                        USAGE["prompt_tokens"] += um.get("promptTokenCount", 0)
                        USAGE["output_tokens"] += um.get("candidatesTokenCount", 0)
                        result = json.loads(data["candidates"][0]["content"]["parts"][0]["text"])
                        USAGE["providers_used"] = "Gemini"
                        print(f"[ai] successful provider: Gemini ({model})")
                        return result
                    last = f"Gemini {model}: HTTP {r.status_code} {r.text[:160]}"
                    USAGE["errors"].append(last)
                    if r.status_code == 400 and "thinking" in r.text.lower() and "thinkingConfig" in cfg:
                        del cfg["thinkingConfig"]
                        continue
                    if r.status_code == 429:
                        retry_after = r.headers.get("Retry-After", "")
                        if retry_after.isdigit() and int(retry_after) <= 8 and attempt == 0:
                            time.sleep(int(retry_after))
                            attempt += 1
                            continue
                        break
                    if r.status_code not in RETRY_CODES:
                        break
                except Exception as ex:
                    last = f"Gemini {model}: {ex}"
                    USAGE["errors"].append(last)
                attempt += 1
                if attempt < 3:
                    time.sleep(min(3 * 2 ** (attempt - 1), max(deadline - time.time() - 5, 0)))
            print(f"[warn] {last}")
    else:
        print("[ai] Gemini key not configured; trying configured backups")

    # Free-tier providers are optional. The workflow reads credentials from repository
    # secrets; absent credentials are skipped without stopping RSS collection or queue work.
    providers = [
        ("Groq-Free", env("GROQ_API_KEY"), "https://api.groq.com/openai/v1/chat/completions",
         (env("GROQ_MODEL") or "openai/gpt-oss-20b"), {}),
        ("Cloudflare-Gemma4-Free", env("CLOUDFLARE_API_TOKEN"),
         f"https://api.cloudflare.com/client/v4/accounts/{env('CLOUDFLARE_ACCOUNT_ID')}/ai/v1/chat/completions"
         if env("CLOUDFLARE_ACCOUNT_ID") else "",
         (env("CLOUDFLARE_MODEL") or "@cf/google/gemma-4-26b-a4b-it"), {}),
        ("Cloudflare-GLM47-Free", env("CLOUDFLARE_API_TOKEN"),
         f"https://api.cloudflare.com/client/v4/accounts/{env('CLOUDFLARE_ACCOUNT_ID')}/ai/v1/chat/completions"
         if env("CLOUDFLARE_ACCOUNT_ID") else "",
         "@cf/zai-org/glm-4.7-flash", {}),
        ("OpenRouter-Free", env("OPENROUTER_API_KEY"), "https://openrouter.ai/api/v1/chat/completions",
         (env("OPENROUTER_MODEL") or "openrouter/free"), {"HTTP-Referer": "https://github.com/adeelraja-prog/newshub",
                                                       "X-Title": "Adeel Raja News Hub"}),
    ]
    for provider, key, url, model, headers in providers:
        if not key or not url:
            print(f"[ai] {provider} backup not configured; skipped")
            continue
        try:
            return _openai_compatible_json(provider, url, key, model, prompt, deadline, headers)
        except Exception as ex:
            last = str(ex)
            USAGE["errors"].append(last[:200])
            print(f"[warn] {provider} backup failed: {last[:180]}")
    USAGE["ai_unavailable"] = True
    raise RuntimeError(f"All configured AI providers failed or were unavailable: {last}")


def clamp(v, default=0):
    try:
        return max(0, min(100, int(v)))
    except Exception:
        return default


# ---------- 2. stage 2: analysis ----------
def analysis_prompt(blocks):
    return f"""You are the chief editor of a Pakistan-focused news desk. Each CLUSTER below is ONE real-world
event reported by one or more outlets. Assess every cluster using ONLY the information given.
For each cluster return:
- "n": cluster number
- "target_market": Pakistan | UK | Gulf | North America | Global. Choose the principal country/market where the event is happening or whose audience is most directly affected; use Pakistan for Pakistani domestic stories.
- "event": one neutral sentence describing the actual event
- "category": one of {CATEGORIES}
- "importance": 0-100 (national/political/economic/judicial/security/international significance, public impact,
   institutional decisions; NOT how many outlets covered it)
- "pakistan_relevance": 0-100 (for tech, science, health, sports, fashion, lifestyle and weather news rate general
   Pakistani audience interest; major worldwide tech news is of high interest)
- category hints: politics = Pakistani and international politics outside the United States, including governments,
   parties, parliament, elections, opposition, leadership, diplomacy and constitutional developments;
   us_politics = United States government, Congress, parties and elections. Do not classify a political story as "other".
   tech_ai = AI news, tech_gadgets = devices and hardware, tech_mobile = phones, tech_laptop = laptops
   and PCs, tech_apps = apps and software, tech = other technology, science, weather, fashion, lifestyle, crime = crimes and
   court-reported offences, war = wars and armed conflicts (Iran, Gaza, Ukraine...).
- "viral_potential": 0-100 (editorial ESTIMATE of shareability: human interest, controversy, major personalities,
   surprise). This is an estimate, not measured data.
- "public_interest": 0-100 (how strongly ordinary Pakistanis care about or are affected by this event. Include political
   decisions, governance, elections, PTI/PML-N and other major parties, parliament, courts, accountability,
   security, jobs, education, health, weather/disasters, sports and culture, as well as household costs.
   Do NOT automatically score only economic stories highest; score political/public-affairs interest realistically.)
- "urgency": 0-100 (is it worth posting right now?)
- "confidence": 0-100 (strength of sourcing; one outlet citing anonymous sources = low; official statement,
   court order, or several independent outlets = high)
- "lifecycle": first_signal | emerging | confirmed | trending | saturated
- "claim_status": confirmed | allegation | developing | unverified
- "is_global": true if the event happened outside Pakistan
- "scope": national | provincial | international | local
- "importance_class": major | routine | minor
- "national_impact": 0-100
- "regional_impact": 0-100 (impact within the relevant province/territory and its population)
- "global_impact": 0-100
- "region": Azad Jammu and Kashmir | Gilgit-Baltistan | Punjab | Sindh | Khyber Pakhtunkhwa | Balochistan | null
- "why_pakistani_audience_cares": explain Pakistan impact OR why it is a major world event
- Audience clock right now (calculated from live local clocks): {audience_clock_context(now())}
- When UK or North American prime time is active, give additional consideration to major stories from those markets and Pakistan stories important to overseas Pakistanis. When Pakistan or Gulf prime time is active, keep Pakistan national news dominant. Never invent a market connection or lower verification standards.
- "original_source": {{"type": official_document | official_statement | court_order | social_post |
   exclusive_report | wire | unknown, "name": who originally said/reported it, "url_ref": the L-number of a link
   from that cluster's CANDIDATE LINKS if one is the original source, else "", "basis": short explanation}}
- "corroborating": names of OTHER independent outlets (not mere repeaters) that confirm it, if clear
- "explanation": why you ranked it this way (max 25 words)
REAL-TIME DESK RULES:
- The supplied timestamps are Pakistan local time. Treat the newest verified publication time as the story's freshness clock.
- Prefer a genuinely new development published within the last 60 minutes; next prefer 1-3 hour developments.
- A story older than 6 hours is NOT a breaking/latest item. Keep it only if there is a clearly new material development, a major continuing crisis, or exceptional public importance; explain what changed now.
- Never recycle an old article simply because it appeared in a new feed scan. Distinguish original publication time from feed update time.
- If the supplied headlines are stale, duplicated, weakly sourced or lack a material update, return fewer stories. Do not fill a quota.
- Breaking claims require a credible source and clear attribution. Label allegations as allegations; do not convert claims into established facts.
- Prioritise Pakistan's live political, judicial, security, economic and public-service developments alongside major global events. Do not let generic international wires crowd out important Pakistan developments.
- Headline and Urdu copy must be specific, natural Pakistani Urdu. Avoid literal machine translation, Hindi vocabulary/script, exaggerated clickbait and unsupported certainty.
STRICT EDITORIAL SCOPE:
- Publish only NATIONAL, PROVINCIAL/REGIONAL-OF-NATIONAL-IMPORTANCE, or INTERNATIONAL stories.
- Pakistan national desk: federal institutions, national policy, major national politics, courts, economy,
  security and public services with broad impact.
- Provincial/regional desk MUST cover major developments from Azad Jammu & Kashmir, Gilgit-Baltistan,
  Punjab, Sindh, Khyber Pakhtunkhwa and Balochistan. Do NOT reject a story merely because it is provincial
  or geographically limited to one of these regions.
- Give a provincial story high priority when it has major consequences for public safety, governance,
  constitutional/federal relations, rights, major infrastructure, natural disasters, public health, education,
  water/energy, economy, security or a large affected population. A major provincial political development
  can qualify when it changes governance, policy or public accountability.
- Reject routine district incidents, ordinary local crime, minor political statements, routine transfers,
  small ceremonies, minor accidents, petty disputes, routine city weather and recycled viral clips.
- Distinguish a consequential provincial story from a routine local item by impact, scale, evidence and public interest.
- International stories need not mention Pakistan if genuinely globally significant.
- Routine celebrity gossip, social trends and recycled clips are not news without major public-interest significance.
PUBLIC-AFFAIRS PRIORITY AND PRESS-RELEASE FILTER:
- Give serious editorial attention to Imran Khan, PTI, opposition politics, access to political prisoners,
  court proceedings, Supreme Court and High Court orders, judicial independence, constitutional disputes,
  election legitimacy, civil liberties, media freedom, accountability and major public protests.
- Do not allow routine government publicity to crowd these subjects out of the national desk.
- A government press release is a source lead, NOT automatically a news story. Routine announcements,
  meetings, ceremonial launches, inaugurations, routine transfers, directions to officials, job/scheme publicity
  and claims of achievements must not be labelled major merely because a minister or department announced them.
- Hold publicity-led announcements unless there is a material policy/legal change, independently verified
  implementation, measurable public consequence, significant budget/cost, court/parliamentary scrutiny,
  documented failure, or strong independent corroboration.
- Prefer what changed for citizens, who is affected, what legal authority applies, what evidence exists,
  what has not been delivered, and what happens next. Do not rewrite press-release language as journalism.
DIGITAL-FIRST TWO-LANE EDITORIAL MODEL:
- We serve digital audiences, not a legacy bulletin. Assess public importance AND digital audience interest separately.
- LANE A — IMPORTANT NEWS: national, major provincial/territory, or major international developments.
  National impact >=70; provincial regional_impact >=70; international global_impact >=80 OR clear Pakistan relevance >=75.
- LANE B — VERIFIED DIGITAL / VIRAL: a genuinely fast-growing public conversation, widely shared original video,
  major public reaction, remarkable human-interest event, consumer issue, sports/culture moment, creator/platform
  story, or an unusual event that digital audiences are actively discussing.
- Viral lane is NOT limited to stories labelled "viral" by publishers. Look for measured trend signals, coverage
  growth, original post/video, credible public reaction, and clear audience relevance. Treat AI-estimated
  viral_potential separately from measured trend_score; never describe an estimate as measured reach.
- Viral-lane minimums: confidence >=65, public_interest >=60, viral_potential >=80 AND measured trend_score >=45
  OR a verifiable original public post/video with strong public-interest relevance. Sensitive political, security,
  crime and conflict claims still require confidence >=75 and source verification; allegations must be labelled.
- Reject recycled clips, old stories repackaged as new, engagement bait, manipulated media, unverified claims,
  private-person humiliation, and trends with no meaningful audience relevance.
- Routine regional/local items remain rejected unless they qualify for the verified digital lane AND have clear
  public-interest value; this does not turn ordinary local crime into a national story.
- Set importance_class=major only for consequential events. Digital-lane items may be routine but must meet
  the separate viral-lane threshold.
- Viral potential can earn a story a place in the digital lane, but cannot convert it into a national-impact story
  or justify presenting an allegation as fact.
Never invent a source, link, quote or confirmation. If you cannot tell who originally reported it, use
type "unknown". If only the excerpt was read, say so in "basis". Distinguish confirmed facts from allegations and
speculation. Several outlets repeating the same wire report are NOT independent corroboration.
Return JSON: {{"stories":[...]}}.

""" + "\n\n".join(blocks)


FAST_LANE_NAMES = {
    "geo", "geo news", "geo news fast lane", "ary", "ary news", "ary news fast lane",
    "samaa", "samaa tv", "samaa fast lane", "express news", "express news fast lane",
    "express", "dawn", "dawn pakistan", "dawn latest", "dawn fast lane",
    "jang", "jang urdu", "jang fast lane", "the news", "the news international",
    "the news fast lane", "express tribune", "express tribune fast lane",
    "dunya news", "dunya news tv", "dunya news fast lane", "dunya news tv fast lane",
    "bbc", "bbc news", "bbc world", "bbc india", "bbc india politics",
    "bbc india entertainment", "bbc india sports and culture", "bbc india general desk", "bbc india economy",
    "cnn", "cnn news", "cnn international", "cnn india politics",
    "cnn india entertainment", "cnn india sports and culture", "cnn india general desk",
    "al jazeera", "al jazeera english", "al jazeera india politics",
    "al jazeera india entertainment", "al jazeera india sports and culture",
    "al jazeera india general desk", "al jazeera india public affairs",
    "bbc india general desk", "cnn india general desk", "al jazeera india general desk",
    "bbc india economy", "al jazeera india public affairs",
}


def is_fast_lane_member(member):
    """Only the ten explicitly approved Pakistani publishers bypass the second-source AI check."""
    name = str(member.get("source") or "").strip().lower()
    url = str(member.get("link") or "")
    publisher_url = str(member.get("publisher_url") or url)
    host = (urlparse(publisher_url).hostname or "").removeprefix("www.")
    # International outlets (including BBC, CNN and Al Jazeera) remain eligible
    # discovery sources, but they are NOT part of the user's ten-publisher fast lane.
    if any(host == d or host.endswith("." + d) for d in TRUSTED_PUBLISHERS):
        return True
    # A feed label, Google News wrapper or international publisher is not enough.
    return False


def is_direct_publisher_cluster(cluster):
    """Exact allowlist only: trusted Pakistani publishers and approved international India desks."""
    return any(is_fast_lane_member(m) for m in cluster.get("members", []) if isinstance(m, dict))


def strip_excluded_international_members(cluster):
    """Remove only Pakistan-related BBC/CNN/Al Jazeera reports; preserve other valid publishers in a mixed cluster."""
    members = [
        m for m in cluster.get("members", [])
        if not is_international_pakistan_item(
            m.get("source", ""), m.get("publisher_url") or m.get("link", ""),
            m.get("title", "") + " " + m.get("snippet", "")
        )
    ]
    if not members:
        return False
    if len(members) != len(cluster.get("members", [])):
        cluster["members"] = members
        if cluster.get("lead") not in members:
            cluster["lead"] = members[0]
        cluster["sources"] = sorted({str(m.get("source") or "unknown") for m in members})
        cluster["n_sources"] = len(cluster["sources"])
    return True



POLITICAL_TOPIC_RE = re.compile(
    r"\b(politic|political|election|electoral|parliament|senate|assembly|cabinet|"
    r"government|governance|opposition|ruling party|political party|prime minister|"
    r"president|minister|pti|pml[- ]?n|ppp|jui|mqm|imran khan|nawaz sharif|"
    r"bilawal|fazlur rehman|constitutional amendment|coalition|vote of no confidence|"
    r"white house|congress|democrat|republican|labour party|conservative party|"
    r"referendum|campaign|ballot)\b", re.I
)


def is_political_story(story):
    category = str(story.get("category") or "").lower()
    if category in {"politics", "us_politics"}:
        return True
    text = " ".join(str(story.get(k) or "") for k in ("event", "title", "excerpt"))
    return bool(POLITICAL_TOPIC_RE.search(text))


def infer_political_category(text):
    if not POLITICAL_TOPIC_RE.search(text or ""):
        return "other"
    if re.search(r"\b(united states|u\.?s\.?|white house|congress|senate|democrat|republican|"
                 r"presidential election|donald trump|us election)\b", text or "", re.I):
        return "us_politics"
    return "politics"


def reserve_political_story(direct_normal, ordinary_regular):
    """Reserve one eligible politics story when a normal queue slot is available."""
    return next((story for story in direct_normal + ordinary_regular if is_political_story(story)), None)


def make_direct_publisher_story(cluster):
    """Build a publishable story directly from a named publisher's published headline."""
    # Attribute the poster to the approved publisher even when another cluster member
    # happened to rank first during generic clustering.
    lead = next((m for m in cluster.get("members", []) if is_fast_lane_member(m)), None)
    if not lead:
        raise ValueError("Direct publisher story has no verified original-publisher member")
    # A trusted outlet may be one member in a cluster whose generic lead is untrusted.
    # Use only the trusted outlet's own title, snippet, URL and image for direct copy.
    cluster["lead"] = lead
    cluster["title"] = clean(lead.get("title") or "")
    cluster["excerpt"] = clean(lead.get("snippet") or "")
    cluster["image_url"] = lead.get("image_url") or ""
    source_name = str(lead.get("source") or "Publisher").strip()
    headline = clean(lead.get("title") or "")
    excerpt = clean(lead.get("snippet") or "")[:1500]
    global_outlet = any(x in source_name.lower() for x in ("bbc", "cnn", "al jazeera"))
    # Only an explicit publisher marker triggers immediate breaking treatment.
    # Event words in an otherwise routine/older report must not bypass the queue.
    urgent = bool(lead.get("breaking_label")) or bool(re.match(
        r"^\s*(?:\[?breaking\]?|just in|developing|live\s*[:—-])(?:\b|\s)",
        headline, re.I
    ))
    source_type = "wire" if source_name.lower() in ("reuters", "associated press", "ap") else "published_report"
    story = {
        "id": cluster["id"], "cluster": cluster, "event": headline, "category": infer_political_category(headline + " " + excerpt),
        # This lane deliberately has no model-generated assessment scores.
        # Zero means "not assessed", not a low score or fabricated confidence.
        "importance": 0, "pakistan_relevance": 0,
        "viral_estimate": 0, "viral_measured": cluster.get("sig", {}).get("viral_measured", 0),
        "viral_potential": 0, "public_interest": 0, "urgency": 95 if urgent else 0,
        "confidence": 0, "lifecycle": "emerging", "claim_status": "publisher_report",
        "is_global": global_outlet, "scope": "international" if global_outlet else "national",
        "target_market": "Global" if global_outlet else "Pakistan",
        "importance_class": "publisher_direct_unscored", "national_impact": 0, "regional_impact": 0,
        "region": "", "global_impact": 0,
        "why_pk": "Published by an established international newsroom." if global_outlet else "Published by an established Pakistani newsroom.",
        "original_source": {"type": source_type, "name": source_name, "url": lead.get("link", ""),
                            "publisher_url": lead.get("publisher_url") or lead.get("link", ""),
                            "basis": "Original publisher feed/search item; direct publishing lane."},
        "corroborating": [], "explanation": "Direct publisher lane; no AI assessment or second-source check.",
        "discovery": {"name": source_name, "url": lead.get("link", "")},
        "trend_score": 0, "trend_basis": "not_assessed", "trend_notes": [], "x_signal": "unavailable",
        "has_wire_or_official": False, "excerpt": excerpt, "image_url": lead.get("image_url", ""),
        "sources": [source_name], "first_pub": iso(cluster["first_pub"]),
        "last_update": iso(cluster["last_pub"]), "composite": 0,
        "editorial_lane": "publisher_fast_lane", "direct_source": True,
        "editorial_priority_band": "P1" if urgent else "P2",
    }
    story["quality_review"] = {"decision": "approved", "score_penalty": 0, "reason": "Approved publisher fast lane"}
    # Only genuinely urgent items bypass the normal ten-minute queue. Other trusted
    # publisher stories retain P2 ordering but use normal scheduled slots and the buffer cap.
    story["priority"] = "breaking" if urgent else "normal"
    return story


def has_explicit_breaking_publisher_item(cluster):
    try:
        if now() - cluster.get("last_pub") > timedelta(hours=6):
            return False
    except Exception:
        pass
    for member in cluster.get("members", []):
        if not isinstance(member, dict) or not is_fast_lane_member(member):
            continue
        title = str(member.get("title") or "")
        if member.get("breaking_label") or re.match(
            r"^\s*(?:\[?breaking\]?|just in|developing|live\s*[:—-])(?:\b|\s)", title, re.I
        ):
            return True
    return False


def analyse(clusters, defer_ordinary=False):
    direct_clusters = [c for c in clusters if is_direct_publisher_cluster(c)]
    regular_clusters = [c for c in clusters if not is_direct_publisher_cluster(c)]
    direct_stories = []
    for cluster in direct_clusters:
        try:
            direct_stories.append(make_direct_publisher_story(cluster))
        except Exception as ex:
            print(f"[publisher-fast-lane] malformed publisher item retained for retry: {ex}")
            if isinstance(cluster.get("hist"), dict):
                cluster["hist"]["analysed_n"] = None
    if direct_stories:
        print(f"[publisher-fast-lane] {len(direct_stories)} stories bypass AI assessment, scoring and second-source checks")
    # When trusted stories need buffer space, or a trusted breaking item arrives,
    # do not wait for optional AI work on unrelated publishers before queuing them.
    if direct_stories and regular_clusters and defer_ordinary:
        print(f"[publisher-fast-lane] deferred {len(regular_clusters)} ordinary AI assessments so trusted stories can queue immediately")
        return direct_stories
    # The regular AI lane is optional: its outage must never discard trusted-publisher stories.
    ordinary_stories = []
    if regular_clusters:
        try:
            ordinary_stories = analyse_ai(regular_clusters)
        except Exception as ex:
            print(f"[editorial] AI assessment unavailable for non-fast-lane items; trusted publisher lane continues: {ex}")
            USAGE["errors"].append(str(ex)[:140])
    return direct_stories + ordinary_stories


def analyse_ai(clusters):
    blocks, link_maps, analysed_clusters = [], [], []
    with ThreadPoolExecutor(12) as pool_ex:  # fetch the lead articles in parallel
        fetched = list(pool_ex.map(lambda c: fetch_article(c["lead"]), clusters))
    for n, c in enumerate(clusters, 1):
        text, links, image_url = fetched[n - 1]
        # If the full article is Hindi/Devanagari, reject the entire cluster.
        if has_devanagari(text):
            continue
        c["excerpt"] = text
        c["image_url"] = image_url or c["lead"].get("image_url", "")
        cand = list(links)
        for m in c["members"][:6]:
            cu = ed.canonical_url(m["link"])
            if cu not in cand:
                cand.append(cu)
        cand = cand[:10]
        link_maps.append({f"L{i + 1}": u for i, u in enumerate(cand)})
        analysed_clusters.append(c)
        heads = "\n".join(f"- [{m['source']}] {m['title']} ({pkt(m['ts'])})" for m in c["members"][:8])
        sig = "; ".join(c["sig"]["trend_notes"]) or "single outlet"
        lines = "\n".join(f"L{i + 1} {u}" for i, u in enumerate(cand))
        blocks.append(f"CLUSTER {len(blocks) + 1}\nHeadlines:\n{heads}\nMeasured signals: {sig}\n"
                      f"Lead article excerpt ({c['lead']['source']}): {text[:700] or 'NOT AVAILABLE (headlines only)'}\n"
                      f"CANDIDATE LINKS:\n{lines}")
    if not blocks:
        print("[editorial] no clusters had usable English/Urdu article text")
        return []
    data = gemini_json(analysis_prompt(blocks))
    assessments = data.get("stories", []) if isinstance(data, dict) else []
    print(f"[editorial] model returned {len(assessments)} assessments for {len(blocks)} clusters")
    out = []
    for s in assessments:
        try:
            n = int(s.get("n"))
        except (TypeError, ValueError, AttributeError):
            print(f"[editorial] ignored assessment with invalid cluster number: {s.get('n') if isinstance(s, dict) else 'non-object'}")
            continue
        if not 1 <= n <= len(analysed_clusters):
            print(f"[editorial] ignored out-of-range cluster number: {n}")
            continue
        c = analysed_clusters[n - 1]
        os_ = s.get("original_source") or {}
        ref = os_.get("url_ref", "")
        url = link_maps[n - 1].get(ref, "")           # links can only come from the supplied list
        otype = os_.get("type", "unknown") if os_.get("type") else "unknown"
        lead = c["members"][0]
        disc_link = ed.canonical_url(c["lead"]["link"]) if c["lead"]["kind"] == "local" else ed.canonical_url(lead["link"])
        story = {
            "id": c["id"], "cluster": c, "event": (s.get("event") or c["title"]).strip(),
            "category": s.get("category") if s.get("category") in CATEGORIES else "other",
            "importance": clamp(s.get("importance")), "pakistan_relevance": clamp(s.get("pakistan_relevance")),
            "viral_estimate": clamp(s.get("viral_potential")), "viral_measured": c["sig"].get("viral_measured", 0),
            "viral_potential": round(0.6 * clamp(s.get("viral_potential")) + 0.4 * c["sig"].get("viral_measured", 0)),
            "public_interest": clamp(s.get("public_interest")), "urgency": clamp(s.get("urgency")),
            "confidence": clamp(s.get("confidence")),
            "lifecycle": s.get("lifecycle") or "emerging", "claim_status": s.get("claim_status") or "developing",
            "is_global": bool(s.get("is_global")), "scope": str(s.get("scope") or "unknown").lower(),
"target_market": str(s.get("target_market") or ("Pakistan" if str(s.get("scope") or "").lower() in ("national", "provincial") else "Global")).strip(),
            "importance_class": str(s.get("importance_class") or "unknown").lower(),
            "national_impact": clamp(s.get("national_impact")), "regional_impact": clamp(s.get("regional_impact")),
            "region": str(s.get("region") or "").strip(), "global_impact": clamp(s.get("global_impact")),
            "why_pk": (s.get("why_pakistani_audience_cares") or "").strip(),
            "original_source": {"type": otype, "name": (os_.get("name") or "unknown").strip(),
                                "url": url, "basis": (os_.get("basis") or "").strip()},
            "corroborating": [x for x in (s.get("corroborating") or []) if isinstance(x, str)][:4],
            "explanation": (s.get("explanation") or "").strip(),
            "discovery": {"name": c["lead"]["source"], "url": disc_link},
            "trend_score": c["sig"]["trend_score"], "trend_basis": c["sig"]["trend_basis"],
            "trend_notes": c["sig"]["trend_notes"], "x_signal": c["sig"]["x_signal"],
            "has_wire_or_official": c["has_wire"] or c["has_official"], "excerpt": c["excerpt"],
            "image_url": c.get("image_url", ""),
            "sources": c["sources"], "first_pub": iso(c["first_pub"]),
            "last_update": iso(c["last_pub"]),
        }
        story["quality_review"] = eq.assess_story(story)
        # Two-lane final gate: consequential journalism OR verified digital conversation.
        valid_scope = story["scope"] in ("national", "provincial", "international")
        if not valid_scope:
            continue
        sensitive = story["category"] in ("politics", "courts", "security", "crime", "war", "us_politics")
        if story["confidence"] < (70 if sensitive else 60) or story["public_interest"] < 50:
            continue
        if story["is_global"] and story["scope"] != "international":
            continue
        if story["scope"] == "national" and story["national_impact"] < 45:
            continue
        if story["scope"] == "provincial" and (story["regional_impact"] < 60 or story["region"] not in
                ("Azad Jammu and Kashmir", "Gilgit-Baltistan", "Punjab", "Sindh", "Khyber Pakhtunkhwa", "Balochistan")):
            continue
        if story["scope"] == "international" and story["global_impact"] < 60:
            if story["pakistan_relevance"] < 70 or not story["why_pk"]:
                continue
        major_lane = (story["importance"] >= 55 and story["public_interest"] >= 50
                      and (story["scope"] != "national" or story["national_impact"] >= 55))
        measured_viral_lane = (story["viral_potential"] >= 70 and story["trend_score"] >= 25
                               and story["public_interest"] >= 50)
        if sensitive and story["confidence"] < 75:
            measured_viral_lane = False
        if not major_lane and not measured_viral_lane:
            continue
        story["editorial_lane"] = "important_news" if major_lane else "digital_viral"
        story["composite"] = max(0, ed.composite(story) - story["quality_review"].get("score_penalty", 0))
        out.append(story)
    return out


# ---------- 3. stage 3: creative writing ----------
NUM_RE = re.compile(r"\d[\d,\.]*")


def numbers(text):
    return {n.strip(",.").replace(",", "") for n in NUM_RE.findall(text) if n.strip(",.")}


def writing_prompt(blocks):
    return f"""You are the creative headline writer and social editor for a Pakistan news page on Facebook.
For each STORY return:
- "n": story number
- "category": the best matching category from ["politics","economy","security","sports","world","courts","disaster","health","tech","tech_ai","tech_gadgets","tech_mobile","tech_laptop","tech_apps","science","weather","fashion","lifestyle","crime","war","us_politics","other"]; classify the event, not the publisher
- "headline_primary": creative, curiosity-driven, accurate headline in natural English (max 14 words)
- "headline_alt": a different angle for internal comparison (max 14 words)
- "headline_choice": "primary" or "alt" (whichever is stronger and more accurate)
- "poster_headline_ur": the chosen headline as a punchy Urdu poster line (max 12 words)
- "poster_headline_en": short English poster line (max 12 words)
- "caption_opening": one hook sentence for the Facebook caption (max 25 words), accurate, not misleading
- "summary_en": 30-50 words, "summary_ur": the same in clear natural Urdu
- "attribution_line": one short line crediting the ORIGINAL source first, e.g. "According to a Supreme Court
   order" or "First reported by Dawn; also reported by Reuters". Use ONLY the attribution facts given.
- "primary_keyword", "secondary_keywords" (max 5), "entities": {{"people":[],"organisations":[],"locations":[]}}
- "hashtags": max 5 relevant hashtags, no stuffing, each starting with #
- "search_summary": max 160 characters
- "value_addition": object with:
  "type": "explainer" | "data" | "timeline" | "factcheck" | "none",
  "title": short explanatory title in English,
  "title_ur": same title in natural, fluent Urdu SCRIPT,
  "points": for explainer, 2-3 substantive objects {{ "label": "short English heading", "label_ur": "same heading in Urdu SCRIPT", "text": "18-30 words explaining the fact, mechanism, consequence or affected people in plain English; not a fragment or headline", "text_ur": "same explanation in natural Urdu SCRIPT", "source": "exact source name", "url": "exact supplied URL" }},
  "data_points": up to 4 objects {{ "label": "English label", "label_ur": "Urdu-script label", "value": number, "display_value": "exact sourced value", "source": "source name", "url": "exact supplied URL" }},
  "history": up to 6 chronological objects {{ "date": "effective date in YYYY-MM-DD", "value": numeric comparable value, "display_value": "exact price/value and unit", "source": "exact source name", "url": "exact supplied URL" }},
  "unit": exact unit such as "PKR per litre",
  "period_note": exact start/end period and duration only if supported by dated evidence,
  "timeline": up to 4 objects {{ "date": "sourced date", "text": "what happened in English", "text_ur": "same in Urdu SCRIPT", "source": "source name", "url": "exact supplied URL" }},
  "evidence_points": up to 3 objects {{ "label": "claim/evidence/status in English", "label_ur": "same in Urdu SCRIPT", "text": "what the supplied source establishes in English", "text_ur": "same in Urdu SCRIPT", "source": "source name", "url": "exact supplied URL" }},
  "source_note": short source attribution.
LANGUAGE HARD RULE: English must be proper English; Urdu must be written ONLY in Urdu/Arabic script. NEVER use Roman Urdu, transliterated Urdu, Hindi, or Devanagari. If Urdu-script wording cannot be produced accurately, leave the Urdu field empty; never transliterate.
EXPLAINER STANDARD: Use type="explainer" only when you can genuinely explain the story. Include 2-3 distinct points, each 18-30 plain-English words, with a combined minimum of 45 English words. Explain what happened, how or why it happened, and what it means / who is affected / what happens next, choosing only the dimensions supported by evidence. Do not repeat the headline in different words. Every point needs its exact source name and URL. If the supplied reporting does not support a real explanation, use type="none" rather than calling a short summary an explainer. An explainer is NOT automatically historical; use historical context only when relevant and supported by dated evidence. Choose ONE best visual format only when supplied evidence supports it; otherwise type="none".
HISTORICAL-PRICE RULE: If the story concerns petrol, diesel, electricity tariff, gas tariff, or another changing price, do not create a one-point explainer or a decorative single bar. Research the historical sequence using dated source records. Include at least 3 chronological history points with effective dates, comparable numeric values, units, exact source names and URLs. State the previous price, new price, effective-from date, and the period the previous price applied ONLY when reliable dated records establish them. If you cannot verify at least 3 dated comparable points, set type="none" and explain the research gap; never invent history or duration.
ANGLE: find the strongest FACTUAL angle: the single most surprising or consequential fact in the text, stated
plainly, so readers stop scrolling. Then add useful context: what changed, what it means, who is affected, or what
happens next. Do not merely repeat statements from different sides.
RULES: Use ONLY facts in the provided text and supplied dated archive. Keep names, numbers, dates exactly as given.
Every displayed point must carry the exact source name and URL supplied in the input. If you cannot attach provenance, use type="none". Do not invent statistics, comparisons, timelines, legal implications, quotes, sources or context. A chart needs
actual comparable numbers and units in the source. A timeline needs explicitly dated events. A fact-check needs
a specific claim and evidence. If evidence is insufficient, use type="none". Creative but never misleading.
Attribute allegations ("alleged", "according to"). If sources disagree, say so.
Return JSON: {{"stories":[...]}}.

""" + "\n\n".join(blocks)


def write_batch(stories):
    blocks, blobs = [], []
    for n, s in enumerate(stories, 1):
        c = s["cluster"]
        # The trusted fast lane has not run the full-article fetch used by the AI desk.
        # Fetch the original publisher article now so Urdu translation and value-addition
        # use substantive source text rather than an RSS headline/snippet alone.
        if s.get("direct_source") and len(str(s.get("excerpt") or "")) < 900:
            try:
                article_text, article_links, article_image = fetch_article(c.get("lead") or {})
                if article_text and not has_devanagari(article_text):
                    s["excerpt"] = article_text[:7000]
                    c["excerpt"] = s["excerpt"]
                if article_image:
                    s["image_url"] = article_image
                    c["image_url"] = article_image
            except Exception as fetch_error:
                print(f"[publisher-fast-lane] full article unavailable; using feed text: {fetch_error}")
        heads = " | ".join(m["title"] for m in c["members"][:5])
        osr = s["original_source"]
        facts = (f"original source: type={osr['type']}, name={osr['name']}, link {'available' if osr['url'] else 'not found'}; "
                 f"first reported by: {s['discovery']['name']}; independent corroboration: "
                 f"{', '.join(s['corroborating']) or 'none identified'}; claim status: {s['claim_status']}")
        blobs.append(" ".join([heads, s["excerpt"], s["event"]]))
        memory_context = s.get("related_memory") or []
        source_urls = [f"{m.get('source','unknown')}: {m.get('link','')}" for m in c["members"][:8] if m.get("link")]
        story_text = " ".join([s.get("event",""), heads, s.get("excerpt","")]).lower()
        price_topic = any(term in story_text for term in ("petrol", "gasoline", "diesel", "fuel price", "petroleum price", "پیٹرول", "پٹرول", "ڈیزل"))
        price_research = []
        if price_topic:
            try:
                leads = eq.discover_research_leads({"event": s.get("event","")}, limit=8)
                for lead in leads[:6]:
                    excerpt, resolved = eq.extract_research_article(lead["url"])
                    if excerpt:
                        price_research.append({"date": lead.get("published_raw",""), "source": lead.get("source_name",""),
                                               "url": resolved, "title": lead.get("title",""), "article_text": excerpt[:1800]})
                print(f"[price-history] collected {len(price_research)} external research extracts for story {n}")
            except Exception as research_error:
                print(f"[price-history] research unavailable for story {n}: {research_error}")
        publisher_mode = (
            "TRUSTED PUBLISHER FAST LANE: this story bypassed AI assessment only because its original article URL "
            "matches the approved publisher allowlist. You MUST still create a complete Urdu-script headline, "
            "English translation, Urdu and English summaries, and useful evidence-grounded value addition where "
            "the supplied article supports it. Do not invent corroboration or imply multiple sources. "
            "If a genuine explainer is unsupported, use value_addition type none. "
            if s.get("direct_source") else "STANDARD EDITORIAL STORY."
        )
        blocks.append(f"STORY {n}\nEditorial mode: {publisher_mode}\nEvent: {s['event']}\nHeadlines: {heads}\nText: {s['excerpt'][:1200] or 'headlines only'}\n"
                      f"Category: {s['category']}\nSupplied source URLs (use exact URL only when supplied text supports the fact): {source_urls}\n"
                      f"Related dated archive (research leads only; do not present as verified current facts): {memory_context}\n"
                      f"External price-history research extracts (source text for verification; use only explicit effective dates and figures, cite exact URL): {price_research}\n"
                      f"Attribution facts: {facts}")
    try:
        data = gemini_json(writing_prompt(blocks))
    except Exception as ai_error:
        # Trusted publisher status protects source provenance and fast assessment;
        # it must never degrade the Urdu creative into an English-only auto-publish.
        print(f"[writer] AI unavailable; Urdu-first enrichment deferred for all stories: {ai_error}")
        USAGE["ai_unavailable"] = True
        USAGE["errors"].append(str(ai_error)[:140])
        return {}
    out = {}
    need = ("headline_primary", "headline_alt", "poster_headline_en", "caption_opening",
            "summary_en", "summary_ur", "attribution_line", "primary_keyword", "search_summary")
    for w in data.get("stories", []):
        n = w.get("n")
        if not isinstance(n, int) or not 1 <= n <= len(stories):
            continue
        if not all(isinstance(w.get(k), str) and w[k].strip() for k in need):
            print(f"[skip] story {n}: incomplete AI output")
            continue
        # Never publish Hindi/Devanagari, including nested visual-card fields.
        if has_devanagari(w):
            print(f"[skip] story {n}: Hindi/Devanagari output rejected")
            continue
        # Urdu is preferred. If the Urdu poster line is unavailable, keep the story
        # and render its English poster line instead of discarding the story.
        if not has_urdu_script(w.get("poster_headline_ur", "")):
            w["poster_headline_ur"] = ""
            w["value_addition"] = {"type": "none", "reason": "English poster fallback: Urdu headline unavailable"}
        if has_roman_urdu_output(w):
            print(f"[skip] story {n}: Urdu-designated fields contain Roman Urdu or insufficient Urdu script")
            continue
        english = " ".join(w[k] for k in ("headline_primary", "headline_alt", "poster_headline_en",
                                          "caption_opening", "summary_en"))
        if not numbers(english) <= numbers(blobs[n - 1]):
            print(f"[skip] story {n}: a number is not in the source text")
            continue
        visual_ok, visual_reason = eq.validate_value_addition(w.get("value_addition") or {"type": "none"})
        if not visual_ok:
            print(f"[value-addition] story {n}: visual downgraded to none: {visual_reason}")
            w["value_addition"] = {"type": "none", "reason": visual_reason}
        tags = []
        for t in w.get("hashtags") or []:
            t = "#" + re.sub(r"[^\w]", "", str(t))
            if len(t) > 1 and t.lower() not in [x.lower() for x in tags]:
                tags.append(t)
        w["hashtags"] = tags[:5]
        w["headline_used"] = w["headline_alt"] if w.get("headline_choice") == "alt" else w["headline_primary"]
        # Fast-lane records start as category=other; use the writer's constrained
        # classification so their posters receive the correct Urdu/English desk label.
        if stories[n - 1].get("direct_source") and w.get("category") in CATEGORIES:
            stories[n - 1]["category"] = w["category"]
        out[n] = w
    # Incomplete/invalid creative is held for retry; never publish an English-only poster.
    for n, story in enumerate(stories, 1):
        if n not in out:
            print(f"[writer] story held: Urdu-first creative or required fields failed validation: {story.get('event','')[:70]}")
    return out


def fact_prompt(blocks):
    return """You are a strict fact-checker for a news page. For each ITEM compare the CAPTION with the SOURCE TEXT.
Verdict "ok" only if EVERY factual claim in the caption (who, what, numbers, dates, places, quotes, causes) is stated in
or directly supported by the source text, allegations are attributed, and nothing is exaggerated beyond the source.
Punchy wording is fine; extra claims are not. Also verify every factual element in VALUE ADDITION:
dates, amounts, comparisons, labels, chronology and source notes. If any element is unsupported by SOURCE TEXT
or the supplied dated archive, verdict must be "unsupported".
Return JSON: {"checks": [{"n": 1, "verdict": "ok" or "unsupported", "issues": ["..."]}]}

""" + "\n\n".join(blocks)



def _history_date_variants(value):
    try:
        day=datetime.strptime(str(value)[:10],"%Y-%m-%d")
    except (TypeError,ValueError):
        return []
    return [
        day.strftime("%Y-%m-%d"), day.strftime("%d %B %Y"), day.strftime("%B %d, %Y"),
        day.strftime("%d %b %Y"), day.strftime("%b %d, %Y"),
        f"{day.day} {day.strftime('%B %Y')}", f"{day.strftime('%B')} {day.day}, {day.year}",
        f"{day.day} {day.strftime('%b %Y')}", f"{day.strftime('%b')} {day.day}, {day.year}",
        day.strftime("%d %B"), day.strftime("%B %d"), day.strftime("%d-%m-%Y"),
        f"{day.day} {day.strftime('%B')} {day.year}", f"{day.strftime('%B')} {day.day}, {day.year}",
        f"{day.day} {day.strftime('%b')} {day.year}", f"{day.strftime('%b')} {day.day}, {day.year}"
    ]


def _history_row_matches_source(row, article_text):
    """Require the exact numeric value and effective date to appear in the cited article."""
    text=str(article_text or "").lower()
    if not text or not isinstance(row,dict):
        return False
    try:
        value=float(row.get("value"))
    except (TypeError,ValueError):
        return False
    number_variants={f"{value:g}",f"{value:.2f}",f"{value:.1f}"}
    display=str(row.get("display_value") or "")
    number_variants.update(re.sub(r",","",x) for x in re.findall(r"\d[\d,]*(?:\.\d+)?",display))
    number_match=any(re.search(r"(?<!\d)"+re.escape(v)+r"(?!\d)",text) for v in number_variants if v)
    date_match=any(v.lower() in text for v in _history_date_variants(row.get("date")))
    return number_match and date_match


def fact_check(stories, written):
    """Trusted publishers use the fast lane; other publishers receive the additional AI source check."""
    if not written:
        return written, []
    fast_lane, check_written = {}, {}
    for n, w in written.items():
        story = stories[n - 1]
        if story.get("direct_source") or is_trusted_publisher_story(story):
            fast_lane[n] = w
            source_name = (story.get("original_source") or {}).get("name") or "trusted publisher"
            print(f"[fact-check] fast lane: {source_name} — original published report; skipping second-source AI check")
        else:
            check_written[n] = w
    if not check_written:
        return fast_lane, []
    written = check_written
    blocks = {}
    for n, w in written.items():
        s_ = stories[n - 1]
        heads = " | ".join(m["title"] for m in s_["cluster"]["members"][:5])
        source_refs = " | ".join(f"{m.get('source','unknown')}: {m.get('link','')}" for m in s_["cluster"]["members"][:8] if m.get("link"))
        cap = " ".join([w["headline_used"], w["poster_headline_en"], w["caption_opening"], w["summary_en"],
                        w["attribution_line"]])
        value_addition_obj = w.get("value_addition") or {"type": "none"}
        value_addition = json.dumps(value_addition_obj, ensure_ascii=False)
        research_texts = []
        visual_rows=[]
        for key in ("history","series","timeline","points","evidence_points","data_points"):
            rows=value_addition_obj.get(key) or []
            if isinstance(rows,list):
                visual_rows.extend(row for row in rows if isinstance(row,dict))
        seen_visual_urls=set()
        for row in visual_rows[:10]:
            url=str(row.get("url") or "").strip()
            if not url or url in seen_visual_urls: continue
            seen_visual_urls.add(url)
            excerpt, resolved = eq.extract_research_article(url)
            if excerpt:
                research_texts.append({"date": row.get("date"), "source": row.get("source"),
                                       "url": resolved, "requested_url": url, "article_text": excerpt[:1800]})
        story_context=" ".join([str(s_.get("event") or ""),str(s_.get("excerpt") or ""),heads]).lower()
        price_topic=any(term in story_context for term in (
            "petrol","diesel","fuel price","gasoline","petroleum price","electricity tariff",
            "gas tariff","fuel prices","پیٹرول","پٹرول","ڈیزل","ایندھن کی قیمت"
        ))
        if price_topic and str(value_addition_obj.get("type") or "")!="data":
            print(f"[fact-check] price explainer removed for item {n}: a sourced historical data chart is required")
            value_addition_obj={"type":"none","reason":"Price stories require a dated historical data series."}
            w["value_addition"]=value_addition_obj
            value_addition=json.dumps(value_addition_obj,ensure_ascii=False)
        if str(value_addition_obj.get("type") or "")=="data":
            history=value_addition_obj.get("history") or value_addition_obj.get("series") or []
            if price_topic and len(history)<3:
                print(f"[fact-check] price chart removed for item {n}: fewer than three dated historical values")
                value_addition_obj={"type":"none","reason":"Price stories require at least three dated historical values."}
                w["value_addition"]=value_addition_obj
                value_addition=json.dumps(value_addition_obj,ensure_ascii=False)
                history=[]
            if history:
                source_text_by_url={}
                for source_record in research_texts:
                    source_text_by_url[source_record.get("requested_url")]=source_record.get("article_text","")
                    source_text_by_url[source_record.get("url")]=source_record.get("article_text","")
                verified_rows=[]
                for row in history:
                    source_text=source_text_by_url.get(row.get("url"),"")
                    if _history_row_matches_source(row,source_text):
                        verified_rows.append(row)
                    else:
                        print(f"[fact-check] historical data point rejected: {row.get('date')} {row.get('display_value') or row.get('value')} not found in cited article text")
                if len(verified_rows)<3:
                    print(f"[fact-check] historical chart removed for item {n}: fewer than three values independently matched to cited article text")
                    value_addition_obj={"type":"none","reason":"Historical dates and prices did not pass deterministic source-text verification."}
                else:
                    value_addition_obj["history"]=verified_rows
                    value_addition_obj.pop("series",None)
                w["value_addition"]=value_addition_obj
                value_addition=json.dumps(value_addition_obj,ensure_ascii=False)
        blocks[n] = (f"ITEM {n}\nSOURCE TEXT: {heads} || {s_['excerpt'][:1500] or 'headlines only'}"
                     f"\nSUPPLIED SOURCE URLS: {source_refs}\nHISTORICAL RESEARCH SOURCE TEXTS: {research_texts}"
                     f"\nCAPTION: {cap}\nVALUE ADDITION: {value_addition}")
    verdicts, keys = {}, list(blocks)
    for i in range(0, len(keys), 8):
        try:
            data = gemini_json(fact_prompt([blocks[k] for k in keys[i:i + 8]]))
            for ck in data.get("checks", []):
                if isinstance(ck.get("n"), int):
                    verdicts[ck["n"]] = ck
        except Exception as ex:
            print(f"[warn] fact-check batch failed: {ex}")
            USAGE["errors"].append(str(ex)[:140])
    ok, failed = dict(fast_lane), []
    for n, w in written.items():
        ck = verdicts.get(n)
        if ck is None:
            failed.append(n)
        elif str(ck.get("verdict", "")).lower() == "ok":
            ok[n] = w
        else:
            print(f"[fact-check] dropped: {stories[n - 1]['event'][:60]} | {'; '.join(map(str, ck.get('issues', [])))[:120]}")
    return ok, failed


def direct_publisher_copy(story):
    """Create source-faithful poster copy immediately; trusted publisher output never waits for an AI writer."""
    cluster = story["cluster"]
    lead = cluster.get("lead") or {}
    title = clean(lead.get("title") or story.get("event") or cluster.get("title") or "")[:110]
    excerpt = clean(story.get("excerpt") or lead.get("snippet") or title)[:420]
    source_name = (story.get("original_source") or {}).get("name") or lead.get("source") or "Publisher"
    title_is_urdu = has_urdu_script(title)
    excerpt_is_urdu = has_urdu_script(excerpt)
    return {
        "headline_primary": title, "headline_alt": title, "headline_choice": "primary",
        "poster_headline_ur": title if title_is_urdu else "",
        "poster_headline_en": "" if title_is_urdu else title,
        "caption_opening": title,
        "summary_en": (excerpt or title) if not excerpt_is_urdu else "",
        "summary_ur": excerpt if excerpt_is_urdu else "",
        "attribution_line": f"Source: {source_name}",
        "primary_keyword": " ".join(title.split()[:5]), "secondary_keywords": [],
        "entities": {}, "hashtags": [], "search_summary": title[:155],
        "value_addition": {"type": "none"}, "headline_used": title,
        "direct_copy_language": "ur" if title_is_urdu else "en",
    }


def validate_explainer(value_addition, story):
    """Deterministic gate: only genuinely explanatory, sourced and bilingual cards retain the EXPLAINER label."""
    if not isinstance(value_addition, dict) or str(value_addition.get("type") or "").lower() != "explainer":
        return True, "not an explainer"
    points = value_addition.get("points")
    if not isinstance(points, list) or not 2 <= len(points) <= 3:
        return False, "an explainer needs two or three distinct points"
    members = (story.get("cluster") or {}).get("members") or []
    allowed_urls = {ed.canonical_url(m.get("link", "")) for m in members
                    if isinstance(m, dict) and m.get("link")}
    total_words = 0
    for index, point in enumerate(points, 1):
        if not isinstance(point, dict):
            return False, f"point {index} is not a structured object"
        label = str(point.get("label") or "").strip()
        body = str(point.get("text") or "").strip()
        body_ur = str(point.get("text_ur") or "").strip()
        source = str(point.get("source") or "").strip()
        url = str(point.get("url") or "").strip()
        words = re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", body)
        if not label or not body or not source or not url:
            return False, f"point {index} is missing its label, explanation or provenance"
        if not 18 <= len(words) <= 30:
            return False, f"point {index} has {len(words)} English words; expected 18–30"
        if not has_urdu_script(body_ur):
            return False, f"point {index} has no complete Urdu-script explanation"
        try:
            canonical = ed.canonical_url(url)
        except Exception:
            canonical = ""
        if not canonical or canonical not in allowed_urls:
            return False, f"point {index} cites a URL outside the supplied story sources"
        total_words += len(words)
    if total_words < 45:
        return False, f"only {total_words} explanatory words; at least 45 are required"
    return True, "explainer passed deterministic quality gate"


def write_posts(stories, size=8):
    """Every story receives Urdu-first creative writing; trusted status skips assessment, not enrichment."""
    out = {}
    for start in range(0, len(stories), size):
        batch = stories[start:start + size]
        try:
            for relative_n, written in write_batch(batch).items():
                if 1 <= relative_n <= len(batch):
                    story = batch[relative_n - 1]
                    visual = written.get("value_addition") or {"type": "none"}
                    passed, reason = validate_explainer(visual, story)
                    if not passed:
                        print(f"[explainer] downgraded to regular news: {story.get('event','')[:65]} | {reason}")
                        written["value_addition"] = {"type": "none", "reason": reason}
                    elif str(visual.get("type") or "").lower() == "explainer":
                        print(f"[explainer] approved: {story.get('event','')[:65]} | {reason}")
                    out[start + relative_n] = written
        except Exception as ex:
            print(f"[warn] writing batch {start // size + 1} failed: {ex}")
            USAGE["errors"].append(str(ex)[:140])
    return out



def youtube_step(state, queue, t0):
    """Check public RSS feeds for all configured channels every newsroom cycle; never backfill old uploads."""
    info = {"checked": 0, "new": [], "errors": [], "seeded": 0, "skipped": False}
    last_check = state.get("yt_last_checked")
    if valid_timestamp(last_check) and t0 - parse(last_check) < timedelta(minutes=10):
        info["skipped"] = True
        return info
    try:
        videos, errors = yt.fetch_videos(UA)
    except Exception as exc:
        videos, errors = [], [str(exc)]
    info["errors"], info["checked"] = errors, len(videos)
    if not errors:
        state["yt_last_checked"] = iso(t0)
    recent = [v for v in videos if v.get("channel") == "Adeel Raja"]
    recent.sort(key=lambda v: v["ts"].timestamp() if v.get("ts") else 0, reverse=True)
    if recent:
        state["yt_recent"] = [{"title": v["title"], "link": v["link"]} for v in recent[:6]]
    # On first activation, queue only videos published today in Pakistan time.
    # Do not backfill the channel's older catalogue.
    seen = state.setdefault("yt_seen", {})
    first_scan = not state.get("yt_baseline_set")
    if first_scan:
        today_pk = t0.astimezone(PKT).date()
        fresh = [v for v in videos if v.get("ts") and v["ts"].astimezone(PKT).date() == today_pk and v["video_id"] not in seen]
        state["yt_baseline_set"] = iso(t0)
        info["seeded"] = len(videos) - len(fresh)
    else:
        fresh = [v for v in videos if v["video_id"] not in seen]
    for video in videos:
        seen[video["video_id"]] = iso(t0)
    if len(seen) > 2000:
        state["yt_seen"] = dict(list(seen.items())[-1500:])
        seen = state["yt_seen"]
    fresh = [v for v in fresh if v.get("ts") is None or t0 - v["ts"] <= timedelta(hours=YT_MAX_AGE_H)]
    if not fresh:
        return info
    captions = {}
    try:
        result = gemini_json(yt.caption_prompt(fresh))
        for row in (result.get("stories", []) if isinstance(result, dict) else []):
            n, caption = row.get("n"), str(row.get("caption") or "").strip()
            if isinstance(n, int) and 1 <= n <= len(fresh) and caption:
                captions[n] = caption
    except Exception as exc:
        print(f"[youtube] AI caption unavailable; using factual template: {exc}")
    queued = {str(item.get("qid")) for item in queue.get("items", [])}
    for n, video in enumerate(fresh, 1):
        qid = "yt-" + video["video_id"]
        if qid in queued:
            continue
        caption = captions.get(n) or yt.fallback_caption(video)
        if video["link"] not in caption:
            caption = caption.rstrip() + "\n\n▶️ " + video["link"]
        queue["items"].append({
            "qid": qid, "type": "youtube", "status": "queued", "priority": "promo",
            "created": iso(t0), "not_before": iso(t0), "attempts": 0, "caption": caption,
            "category": "youtube", "headline": "[YouTube] " + video["title"],
            "link": video["link"], "tokens": [], "title": video["title"],
            "source_name": "Adeel Raja YouTube",
            "meta": {"scores": {"composite": 100}, "channel": video["channel"],
                     "youtube_description": video.get("description", "")}})
        queued.add(qid)
        info["new"].append(video)
    print(f"[youtube] checked {info['checked']} feed entries; queued {len(info['new'])} new uploads")
    return info


def social_promotions_step(state, queue, t0):
    """Poll X, Instagram and TikTok on their configured intervals and queue link posts."""
    info = sp.poll_social(state, t0)
    existing = {str(item.get("qid")) for item in queue.get("items", [])}
    for post in info.get("new", []):
        qid = "social-" + post["platform"] + "-" + str(post["id"])
        if qid in existing:
            continue
        queue["items"].append({
            "qid": qid, "type": "social_link", "source_platform": post["platform"],
            "status": "queued", "priority": "promo", "created": iso(t0),
            "not_before": iso(t0), "attempts": 0, "caption": sp.promo_caption(post),
            "category": post["platform"], "headline": "[{}] {}".format(
                post["platform"].upper(), post.get("title") or "New Adeel Raja post"),
            "title": post.get("title") or "", "link": post["url"], "tokens": [],
            "source_name": "Adeel Raja " + post["platform"].upper(),
            "meta": {"scores": {"composite": 100}, "source_platform": post["platform"],
                     "source_post_id": str(post["id"]), "source_created_at": post.get("created_at", "")}
        })
        existing.add(qid)
    print(f"[social] checked={info.get('checked', {})}; new links queued={len(info.get('new', []))}; "
          f"seeded={info.get('seeded', {})}; skipped={info.get('skipped', [])}; errors={info.get('errors', [])}")
    return info


def build_caption(story, w):
    parts = [str(w.get(k) or "").strip() for k in
             ("caption_opening", "summary_en", "summary_ur", "attribution_line")]
    parts = [part for part in parts if part]  # do not leave empty language blocks in direct-source copy
    if w.get("hashtags"):
        parts.append(" ".join(w["hashtags"]))
    return "\n\n".join(parts)


# ---------- queue + schedule ----------
def count_day(queue, state, day, include_queued=True):
    n = 0
    for it in queue["items"]:
        if it.get("type") == "engage":
            continue
        if it["status"] == "published" and parse(it["published"]["time"]).astimezone(PKT).date() == day:
            n += 1
        elif include_queued and it["status"] == "queued" and it["priority"] == "normal" \
                and parse(it["not_before"]).astimezone(PKT).date() == day:
            n += 1
    return n


def current_gap(queue, extra=0):
    """One normal Facebook poster every 10 minutes during the publishing window."""
    return 10


def assign_slot(queue, t0):
    last = None
    for it in queue["items"]:
        if it["status"] == "published":
            ts = parse(it["published"]["time"])
        elif it["status"] == "queued" and it["priority"] == "normal":
            ts = parse(it["not_before"])
        else:
            continue
        last = ts if last is None or ts > last else last
    slot = t0 if last is None else max(t0, last + timedelta(minutes=current_gap(queue, 1)))
    for _ in range(14):
        slot = ed.next_slot(slot, PKT, WINDOW_START, WINDOW_END)
        if count_day(queue, None, slot.astimezone(PKT).date()) < MAX_PER_DAY:
            return slot
        nxt = (slot.astimezone(PKT) + timedelta(days=1)).replace(hour=WINDOW_START, minute=0, second=0, microsecond=0)
        slot = nxt.astimezone(timezone.utc)
    return slot


def enqueue(queue, story, w, caption, t0):
    prio = story.get("priority", "normal")
    slot = t0 if prio in ("breaking", "high") else assign_slot(queue, t0)
    target_market = story.get("target_market") or ("Pakistan" if story.get("scope") in ("national", "provincial") else "Global")
    # Urdu is the primary poster language; English is the automatic fallback.
    poster_language = "ur" if has_urdu_script(w.get("poster_headline_ur", "")) else "en"
    item = {
        "qid": story["id"], "status": "queued", "priority": prio, "created": iso(t0), "not_before": iso(slot),
        "target_market": target_market, "poster_language": poster_language,
        "attempts": 0, "caption": caption, "category": story["category"],
        "image_url": story.get("image_url", ""),
        "tag": ("عوامی مفاد" if story.get("public_interest", 0) >= 70 else None) if poster_language == "ur" else None,
        "poster": {"ur": str(w.get("poster_headline_ur") or "").strip(), "en": w["poster_headline_en"].strip()},
        "value_addition": w.get("value_addition") if isinstance(w.get("value_addition"), dict) else {"type": "none"},
        "headline": w["headline_used"], "headline_alt": w["headline_alt"],
        "tokens": sorted(story["cluster"]["tokens"])[:14], "title": story["cluster"]["title"],
        "urls": sorted({ed.canonical_url(m.get("link", "")) for m in story["cluster"]["members"] if m.get("link")}),
        "source_name": story["original_source"]["name"] if story["original_source"]["url"] else story["discovery"]["name"],
        "meta": {"keywords": [w["primary_keyword"]] + list(w.get("secondary_keywords") or []),
                 "entities": w.get("entities") or {}, "hashtags": w["hashtags"], "search_summary": w["search_summary"],
                 "scores": {k: story[k] for k in ("importance", "trend_score", "viral_potential", "pakistan_relevance",
                                                  "public_interest", "urgency", "confidence", "composite")},
                 "viral_estimate": story["viral_estimate"], "viral_measured": story["viral_measured"],
                 "trend_basis": story["trend_basis"], "trend_notes": story["trend_notes"], "x_signal": story["x_signal"],
                 "lifecycle": story["lifecycle"], "claim_status": story["claim_status"], "why_pk": story["why_pk"],
                 "scope": story["scope"], "importance_class": story["importance_class"],
                 "direct_source": bool(story.get("direct_source")),
                 "source_lane": story.get("editorial_lane", "assessed"),
                 "editorial_priority_band": story.get("editorial_priority_band", "P3"),
                 "region": story["region"], "national_impact": story["national_impact"],
                 "regional_impact": story["regional_impact"], "global_impact": story["global_impact"],
                 "explanation": story["explanation"], "original_source": story["original_source"],
                 "discovery": story["discovery"], "corroborating": story["corroborating"],
                 "first_published": story["first_pub"], "last_update": story["last_update"],
                 "supporting": [{"name": m["source"], "url": m["link"]} for m in story["cluster"]["members"][:6]],
                  "editorial_priority_band": story.get("editorial_priority_band", "P3")},
    }
    queue["items"].append(item)
    return item


def housekeeping(queue, t0, review_archive=None):
    """Expire overdue items out of the live queue; preserve an audit copy separately."""
    archive = review_archive if isinstance(review_archive, list) else []
    for it in queue["items"]:
        if it["status"] == "queued":
            ttl = 3 if it.get("type") == "engage" else {"breaking": 3, "high": 6, "promo": 24}.get(it["priority"], QUEUE_TTL_H)
            if t0 - parse(it["not_before"]) > timedelta(hours=ttl):
                it["status"] = "needs_review"
                it["needs_review_at"] = iso(t0)
                it["review_reason"] = "Scheduled slot passed; retained for editorial review, not published or deleted."
    # These two legacy reasons are not actionable editorial reviews: the slot expired
    # or the source failed the current publisher-provenance rule. Archive, don't publish.
    archive_reasons = {
        "Scheduled slot passed; retained for editorial review, not published or deleted.",
        "Legacy fast-lane item lacks a verifiable original publisher domain; held to prevent an unverified post."
    }
    active, moved = [], 0
    for item in queue["items"]:
        if item.get("status") == "needs_review" and item.get("review_reason") in archive_reasons:
            item["archived_at"] = iso(t0)
            item["archive_status"] = "expired_or_policy_rejected"
            archive.append(item)
            moved += 1
        else:
            active.append(item)
    queue["items"] = active
    if moved:
        print(f"[review] cleared {moved} expired / policy-held records into review_archive.json; active review holds={sum(1 for x in active if x.get('status') == 'needs_review')}")
    # Keep a bounded audit archive; the GitHub bot-data branch persists it separately.
    if len(archive) > 2000:
        del archive[:-2000]


def last_published(queue):
    times = [parse(i["published"]["time"]) for i in queue["items"] if i["status"] == "published"]
    return max(times) if times else None


def defer_ordinary_lane(depth, direct_candidate_count):
    """Keep trusted intake fast while the queue fills; resume ordinary assessment at 24-27."""
    return direct_candidate_count > 0 and (depth < DEPTH_SKIP or depth >= QUEUE_CAP)


def direct_normal_selection_budget(remaining, direct_normal, ordinary_regular):
    """Reserve one slot for assessed ordinary sources when there are at least two slots."""
    return remaining - 1 if remaining >= 2 and direct_normal and ordinary_regular else remaining


def pick_due(queue, t0):
    """Publish one due Facebook poster per ten-minute scheduled run."""
    due = [i for i in queue["items"] if i["status"] == "queued" and parse(i["not_before"]) <= t0]
    if not due:
        return None, "nothing due yet"
    order = {"P1": 0, "P2": 1, "P3": 2, "P4": 3, "P5": 4}
    # True breaking/high items first; then social link promotions before routine news.
    due.sort(key=lambda i: (
        0 if i.get("priority") in ("breaking", "high") else
        1 if i.get("type") in ("youtube", "social_link") else 2,
        order.get((i.get("meta") or {}).get("editorial_priority_band", "P3"), 2),
        0 if (i.get("meta") or {}).get("direct_source") else 1,
        -((i.get("meta") or {}).get("scores") or {}).get("composite", 0)
    ))
    last = last_published(queue)
    today = t0.astimezone(PKT).date()
    done = count_day(queue, None, today, include_queued=False)
    gap = current_gap(queue)
    for it in due:
        platform = it.get("source_platform") or ("youtube" if it.get("type") == "youtube" else "")
        cooldown_hours = {"x": 2, "youtube": 4, "instagram": 8, "tiktok": 8}.get(platform, 0)
        if platform and cooldown_hours:
            last_platform_promo = max((parse(row["published"]["time"]) for row in queue["items"]
                if row.get("status") == "published"
                and (row.get("source_platform") or ("youtube" if row.get("type") == "youtube" else "")) == platform
                and valid_timestamp((row.get("published") or {}).get("time"))), default=None)
            if last_platform_promo and t0 - last_platform_promo < timedelta(hours=cooldown_hours):
                continue
        if it["priority"] in ("breaking", "high", "promo"):
            # Breaking bypasses editorial scoring and the normal queue buffer, not the
            # global publication cadence: never publish two feed posters inside ten minutes.
            if last and t0 - last < timedelta(minutes=BREAKING_GAP_MIN):
                continue
            if it["priority"] == "high" and done >= MAX_PER_DAY + BREAKING_EXTRA:
                continue
            return it, ""
        if not (WINDOW_START <= t0.astimezone(PKT).hour < WINDOW_END):
            continue
        if last and t0 - last < timedelta(minutes=gap):
            continue
        if done >= MAX_PER_DAY:
            continue
        return it, ""
    return None, (f"due items are waiting for the {gap}-minute gap, the daily limit or the publishing window")


# ---------- publishing (Facebook code unchanged from v1 except it returns the post id) ----------
GRAPH_API_VERSION = env("FB_GRAPH_VERSION", "v27.0")


def post_facebook_link(link, message):
    """Publish a YouTube video as a native Facebook Page link post."""
    page, token = env("FB_PAGE_ID"), env("FB_PAGE_TOKEN")
    if not (page and token):
        raise RuntimeError("Facebook Page ID/token is not configured; item remains queued.")
    response = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{page}/feed",
        data={"message": message, "link": link, "access_token": token}, timeout=35)
    if response.status_code != 200:
        raise requests.HTTPError(f"Facebook Graph API {response.status_code}: {response.text[:300]}", response=response)
    payload = response.json()
    post_id = payload.get("id") or payload.get("post_id")
    if not post_id:
        raise RuntimeError(f"Facebook link post response did not confirm an id: {str(payload)[:300]}")
    print("[facebook] YouTube link post published", post_id)
    return str(post_id)


def post_facebook(path, text):
    page, token = env("FB_PAGE_ID"), env("FB_PAGE_TOKEN")
    if not (page and token):
        raise RuntimeError("Facebook Page ID/token is not configured; item remains queued.")
    with open(path, "rb") as f:
        r = requests.post(f"https://graph.facebook.com/{GRAPH_API_VERSION}/{page}/photos",
                          data={"caption": text, "access_token": token},
                          files={"source": f}, timeout=45)
    if r.status_code != 200:
        raise requests.HTTPError(f"Facebook Graph API {r.status_code}: {r.text[:300]}", response=r)
    payload = r.json()
    # The photo object id is not proof of a published feed post. Require post_id.
    post_id = payload.get("post_id")
    if not post_id:
        raise RuntimeError(f"Facebook response did not confirm a published feed post_id: {str(payload)[:300]}")
    print("[facebook] feed photo posted", post_id)
    return post_id


def post_facebook_photo_story(path):
    """Publish a separately uploaded 9:16 image as a Facebook Page Story."""
    page, token = env("FB_PAGE_ID"), env("FB_PAGE_TOKEN")
    if not (page and token):
        raise RuntimeError("Facebook Page credentials are not configured")
    # Stories require a fresh, unpublished photo upload; a feed-post photo ID cannot be reused.
    with open(path, "rb") as f:
        upload = requests.post(
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/{page}/photos",
            data={"published": "false", "access_token": token},
            files={"source": f}, timeout=25)
    if upload.status_code != 200:
        raise RuntimeError(f"Story photo upload {upload.status_code}: {upload.text[:300]}")
    photo_id = upload.json().get("id")
    if not photo_id:
        raise RuntimeError(f"Story photo upload returned no photo id: {upload.text[:300]}")
    story = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{page}/photo_stories",
        data={"photo_id": photo_id, "access_token": token}, timeout=25)
    if story.status_code != 200 or not story.json().get("success"):
        raise RuntimeError(f"Facebook Story publish {story.status_code}: {story.text[:300]}")
    story_id = story.json().get("post_id")
    print("[facebook-story] photo Story published", story_id or "")
    return story_id


def make_poster(item, tag):
    """Render from the fixed local newsroom master; no external image API or missing image helper."""
    os.makedirs(POSTER_DIR, exist_ok=True)
    path = f"{POSTER_DIR}/{tag}-{item['qid']}.jpg"
    poster_data = item.get("poster") or {}
    urdu_headline = str(poster_data.get("ur") or "").strip()
    english_headline = str(poster_data.get("en") or "").strip()
    if has_devanagari(poster_data):
        raise ValueError("Hindi/Devanagari poster text is blocked")
    if has_urdu_script(urdu_headline):
        item["poster_language"] = "ur"
        poster_headline = urdu_headline
    elif english_headline:
        item["poster_language"] = "en"
        item["tag"] = None  # avoid Urdu-only decorative labels on English fallback artwork
        poster_headline = ""
        print(f"[poster] Urdu headline unavailable; using English fallback for {item.get('qid')}")
    else:
        raise ValueError("Both Urdu and English poster headlines are missing")
    poster.render(poster_headline, english_headline, item["category"],
                  item["priority"] == "breaking", [item.get("source_name") or "News Desk"],
                  HANDLE, path, variant=0, tag=item.get("tag"),
                  person=None, credit=item.get("source_name") or "News Desk",
                  value_addition=item.get("value_addition"))
    return path

def persist_publish_claim():
    """Push the 'publishing' queue claim to bot-data before contacting Facebook."""
    token, repo = env("GH_TOKEN"), env("REPO")
    if not token or not repo:
        raise RuntimeError("Cannot publish safely: GitHub token/repository not available for durable pre-publish checkpoint.")
    subprocess.run(["git", "-C", STATE_DIR, "config", "user.name", "newshub-bot"], check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    subprocess.run(["git", "-C", STATE_DIR, "config", "user.email", "bot@users.noreply.github.com"], check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    subprocess.run(["git", "-C", STATE_DIR, "add", "queue.json"], check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    staged = subprocess.run(["git", "-C", STATE_DIR, "diff", "--cached", "--quiet"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if staged.returncode == 0:
        raise RuntimeError("Pre-publish queue claim produced no durable change.")
    if staged.returncode != 1:
        raise RuntimeError("Unable to inspect staged pre-publish queue claim.")
    subprocess.run(["git", "-C", STATE_DIR, "commit", "-m", "Persist Facebook pre-publish claim"],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    remote = f"https://x-access-token:{token}@github.com/{repo}.git"
    subprocess.run(["git", "-C", STATE_DIR, "push", "--force", remote, "HEAD:bot-data"],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def publish_one(queue, state, item, t0):
    """Publish a news poster or native YouTube link post, then persist confirmation."""
    is_link_item = item.get("type") in ("youtube", "social_link")
    path = None
    if not is_link_item:
        try:
            path = make_poster(item, t0.astimezone(PKT).strftime("%Y%m%d-%H%M"))
        except Exception as ex:
            item["poster_error"] = str(ex)[:500]
            item["attempts"] = item.get("attempts", 0) + 1
            if item["attempts"] >= 5:
                item["status"] = "failed"
            print(f"[poster] FAILED: {ex}; item retained for retry/review")
            return False

    if not (env("FB_PAGE_ID") and env("FB_PAGE_TOKEN")):
        item["publish_blocked"] = "Facebook Page credentials missing"
        print("[facebook] credentials missing; no attempt consumed and item remains queued")
        return False

    # Persist a claim BEFORE the external side effect. If the runner dies after
    # Facebook accepts the upload but before local persistence, the next run will
    # quarantine this record rather than blindly publish a duplicate.
    item["status"] = "publishing"
    item["attempts"] = item.get("attempts", 0) + 1
    item["publishing_started"] = iso(t0)
    item.pop("publish_blocked", None)
    save_json(QUEUE_FILE, queue)
    try:
        persist_publish_claim()
    except Exception as checkpoint_error:
        # No Facebook call occurred. Restore queued status; if the remote claim landed
        # despite a transport error, the final workflow save reconciles it safely.
        item["status"] = "queued"
        item.pop("publishing_started", None)
        item["facebook_error"] = f"Pre-publish checkpoint failed: {checkpoint_error}"[:500]
        save_json(QUEUE_FILE, queue)
        print(f"[facebook] blocked: durable queue checkpoint failed; no post attempted: {checkpoint_error}")
        return False

    try:
        fb_id = str(post_facebook_link(item["link"], item["caption"]) if is_link_item else post_facebook(path, item["caption"]))
    except requests.HTTPError as ex:
        status_code = getattr(getattr(ex, "response", None), "status_code", 0)
        item["facebook_error"] = str(ex)[:500]
        if 500 <= status_code < 600:
            # A Graph API 5xx can occur after the remote side effect; do not blindly retry.
            item["status"] = "needs_review"
            item["needs_review_at"] = iso(t0)
            item["review_reason"] = f"Facebook returned HTTP {status_code}; publication outcome may be uncertain. Check Page before retrying."
        elif status_code == 429:
            item["status"] = "queued" if item["attempts"] < 5 else "failed"
            item["not_before"] = iso(t0 + timedelta(minutes=min(10 * item["attempts"], 60)))
        else:
            # Explicit 4xx validation/auth errors are rejections, not successful posts.
            item["status"] = "needs_review" if status_code in (400, 401, 403) else (
                "queued" if item["attempts"] < 5 else "failed"
            )
            if item["status"] == "needs_review":
                item["needs_review_at"] = iso(t0)
                item["review_reason"] = f"Facebook rejected the request with HTTP {status_code}; check Page permissions/configuration."
        save_json(QUEUE_FILE, queue)
        print(f"[facebook] Graph API HTTP {status_code}; status={item['status']}")
        return False
    except (requests.Timeout, requests.ConnectionError) as ex:
        # The server may have accepted the upload before the connection failed.
        item["status"] = "needs_review"
        item["needs_review_at"] = iso(t0)
        item["review_reason"] = "Facebook upload outcome uncertain after network failure; check Page before retrying."
        item["facebook_error"] = str(ex)[:500]
        save_json(QUEUE_FILE, queue)
        print(f"[facebook] outcome uncertain; quarantined to prevent duplicate publication: {ex}")
        return False
    except Exception as ex:
        item["status"] = "needs_review"
        item["needs_review_at"] = iso(t0)
        item["review_reason"] = "Facebook response did not provide a confirmed post ID; check Page before retrying."
        item["facebook_error"] = str(ex)[:500]
        save_json(QUEUE_FILE, queue)
        print(f"[facebook] no confirmed post ID; quarantined to prevent duplicates: {ex}")
        return False

    story_id = None
    story_status = "not_attempted"
    story_path = os.path.splitext(path)[0] + "_story.jpg" if path else ""
    try:
        if story_path and os.path.exists(story_path):
            story_id = post_facebook_photo_story(story_path)
            story_status = "published"
        elif is_link_item:
            story_status = "not_applicable_social_link"
        else:
            story_status = "missing_story_asset"
            print("[facebook-story] no vertical Story export found")
    except Exception as story_error:
        story_status = "failed"
        item["facebook_story_error"] = str(story_error)[:500]
        print(f"[facebook-story] FAILED (feed post remains successful): {story_error}")

    item["status"] = "published"
    item["distribution"] = "facebook_link" if is_link_item else "facebook_feed"
    item["published"] = {"time": iso(t0), "facebook_post_id": fb_id,
                         "facebook_post_url": f"https://www.facebook.com/{fb_id}",
                         "facebook_story_id": str(story_id) if story_id else None,
                         "facebook_story_status": story_status,
                         "public_check": "API accepted publication; public visibility not independently verified"}
    state.setdefault("published", []).append({
        "tokens": item.get("tokens", []), "urls": item.get("urls", []), "time": iso(t0),
        "title": item.get("title", item.get("headline", "")),
        "headline": item.get("headline", ""), "category": item.get("category", "other"),
        "source_name": item.get("source_name", ""), "priority": item.get("priority", "normal"),
        "poster_language": item.get("poster_language", "ur"),
        "target_market": item.get("target_market", "Pakistan"),
        "facebook_post_id": fb_id, "facebook_story_status": story_status
    })
    save_json(QUEUE_FILE, queue)
    print("[queue] Facebook " + ("social link" if is_link_item else "poster") + " published", item.get("qid"), item["published"]["facebook_post_url"])
    return True

# ---------- report ----------
def assessed_ranked_items(rows):
    """Do not present unscored trusted-publisher intake as measured or ranked performance."""
    return [s for s in (rows or [])
            if not s.get("direct_source") and s.get("editorial_lane") != "publisher_fast_lane"]


def build_report(info):
    L = ["# News Hub report - " + pkt(info["now"]) + (" (DRY RUN: nothing published)" if DRY_RUN else ""), ""]
    L += ["## Collection",
          f"- New items this run: {info['new_items']} | items in rolling pool: {info['pool']}",
          f"- Unique story clusters: {info['clusters']} (duplicates merged: {info['pool'] - info['clusters']})",
          f"- Clusters dropped as already published/queued: {info['dups']}; unchanged since last analysis: {info['unchanged']}",
          f"- Items per outlet: " + ", ".join(f"{k} {v}" for k, v in sorted(info['stats'].items(), key=lambda x: -x[1])[:12]),
          f"- Trend data: {info['trends_basis']} ({info['n_trends']} trending queries); discovery signals only, never verification", ""]
    yt_info = info.get("youtube") or {}
    if yt_info:
        L += ["## YouTube channel promotions",
              f"- Feed entries checked: {yt_info.get('checked', 0)} | new uploads queued: {len(yt_info.get('new', []))} | first-run seeded: {yt_info.get('seeded', 0)} | skipped by 8-hour interval: {yt_info.get('skipped', False)}"]
        for video in yt_info.get("new", []):
            L.append(f"- {video.get('channel')}: {video.get('title')} | {video.get('link')}")
        for warning in yt_info.get("errors", [])[:5]:
            L.append(f"- Feed warning: {warning[:160]}")
        L.append("")
    if info.get("social"):
        si = info["social"]
        L += ["## Social profile link monitoring (not posters)",
              f"- New links queued: {len(si.get('new', []))} | checked: {si.get('checked', {})} | first-run seeded: {si.get('seeded', {})}",
              f"- Skipped by interval: {si.get('skipped', [])} | errors / missing API credentials: {si.get('errors', [])}", ""]
    if info.get("lists"):
        for key, title in (("important", "Top 5 important (assessed stories only)"),
                           ("trending", "Top 5 trending (measured signals; assessed stories only)"),
                           ("viral", "Top 5 viral potential (assessed stories only; estimates, not measured reach)")):
            rows = assessed_ranked_items(info["lists"].get(key, []))
            L.append(f"## {title}")
            if not rows:
                L.append("- No assessed stories available for this ranking in this run.")
            for s in rows:
                L.append(f"- {s['event']} | imp {s['importance']} | trend {s['trend_score']} ({s['trend_basis']}) | "
                         f"viral~{s['viral_potential']} | conf {s['confidence']} | urgency {s['urgency']}")
            L.append("")
    if SOURCE_HEALTH:
        active = sum(1 for _, status, count, bozo in SOURCE_HEALTH if status == 200 and count > 0 and not bozo)
        empty = sum(1 for _, status, count, _ in SOURCE_HEALTH if status != "ERROR" and count == 0)
        failed = sum(1 for _, status, _, _ in SOURCE_HEALTH if status == "ERROR")
        malformed = sum(1 for _, _, _, bozo in SOURCE_HEALTH if bozo)
        L += ["## Source health",
              f"- Overall feeds with entries: {active}/{len(SOURCE_HEALTH)} | empty: {empty} | failed: {failed} | malformed/partial: {malformed}",
              f"- Trusted publisher desks with at least one healthy source: {SOURCE_HEALTH_SUMMARY.get('active', 0)}/{SOURCE_HEALTH_SUMMARY.get('total', 0)}"]
        for name, status, count, bozo in [r for r in SOURCE_HEALTH if r[1] == "ERROR" or r[2] == 0 or r[3]][:15]:
            L.append(f"- ATTENTION: {name} | HTTP/status={status} | entries={count} | malformed={bozo}")
        summary = SOURCE_HEALTH_SUMMARY
        if summary:
            if summary.get("unavailable"):
                L.append("- Trusted publisher desks with no healthy source: " + ", ".join(summary["unavailable"]))
        L.append("")
    L.append("## Selected for the queue")
    for it in info["queued_now"]:
        m = it["meta"]
        L += [f"### {it['headline']}  [{it['priority'].upper()}]",
              f"- Poster: {it['poster']['ur']} / {it['poster']['en']} | category {it['category']}",
              f"- Alternative headline: {it['headline_alt']}",
              f"- Scores: {m['scores']} | lifecycle {m['lifecycle']} | claim status {m['claim_status']}",
              f"- Why ranked: {m['explanation']}" + (f" | Why Pakistan cares: {m['why_pk']}" if m['why_pk'] else ""),
              f"- Trend evidence ({m['trend_basis']}): {'; '.join(m['trend_notes']) or 'none'}",
              f"- Original source: {m['original_source']['type']} - {m['original_source']['name']} "
              f"{m['original_source']['url'] or '(no link found)'} | basis: {m['original_source']['basis']}",
              f"- Discovery source: {m['discovery']['name']} {m['discovery']['url']}",
              f"- Supporting coverage: " + ", ".join(f"{x['name']}" for x in m['supporting']),
              f"- Keywords: {', '.join(m['keywords'])} | hashtags: {' '.join(m['hashtags'])}",
              f"- Scheduled: {pkt(parse(it['not_before']))}", f"- Caption:\n```\n{it['caption']}\n```", ""]
    L += [f"- Indian outlets blocked this run: {BLOCKED_COUNT[0]} items", ""]
    today = info["now"].astimezone(PKT).date()
    L += ["## Today", f"- News posts published today: {count_day(info['queue'], None, today, include_queued=False)} "
          f"(maximum {MAX_PER_DAY}; no daily volume target) | current spacing: {current_gap(info['queue'])} min | "
          f"normal stories waiting: {sum(1 for i in info['queue']['items'] if i['status'] == 'queued' and i['priority'] == 'normal')}", ""]
    L.append("## Queue status")
    for it in info["queue"]["items"]:
        L.append(f"- [{it['status']}] {it['priority']} | {it['headline'][:70]} | "
                 f"{pkt(parse(it['not_before']))}")
    L += ["", "## Publishing this run", f"- {info['publish_note']}", "",
          "## Gemini usage",
          f"- Calls: {USAGE['calls']} | prompt tokens: {USAGE['prompt_tokens']} | output tokens: {USAGE['output_tokens']}",
          f"- Errors: {len(USAGE['errors'])}" + ("".join(f"\n  - {e[:140]}" for e in USAGE['errors'][:6]))]
    return "\n".join(L)


# ---------- main ----------
def recent_published_history(state, t0):
    """Return a valid 30-day publication history, including posts published this run."""
    rows = state.get("published", []) if isinstance(state.get("published"), list) else []
    return [p for p in rows if isinstance(p, dict) and isinstance(p.get("tokens"), (list, tuple))
            and isinstance(p.get("urls", []), list) and valid_timestamp(p.get("time"))
            and t0 - parse(p["time"]) < timedelta(days=30)]


def main():
    t0 = now()
    # Every run starts with an empty output folder so audit artifacts contain only fresh posters.
    os.makedirs(POSTER_DIR, exist_ok=True)
    for old_poster in glob.glob(f"{POSTER_DIR}/*.jpg"):
        os.remove(old_poster)
    state = load_json(STATE_FILE, {})
    # A single malformed persisted collection/timestamp must not stop the entire newsroom.
    for key in ("pool", "history", "published", "editorial_review"):
        if not isinstance(state.get(key, []), list):
            print(f"[state] malformed {key} collection; resetting only that collection")
            state[key] = []
    if not isinstance(state.get("seen"), dict):
        state["seen"] = {}
    for key in ("last_run", "last_analysis"):
        if state.get(key) and not valid_timestamp(state.get(key)):
            print(f"[state] malformed {key} timestamp; ignoring it")
            state.pop(key, None)
    queue = load_json(QUEUE_FILE, {"items": []})
    review_archive = load_json(REVIEW_ARCHIVE_FILE, [])
    if not isinstance(review_archive, list):
        review_archive = []
    if not isinstance(queue.get("items"), list):
        print("[queue] invalid items collection; resetting queue container")
        queue = {"items": []}
    valid_items = []
    # Legacy English-only queue rows are quarantined, then their source clusters are
    # made eligible for fresh Urdu-first writing instead of being silently stranded.
    legacy_urdu_requeue_ids = set()
    legacy_urdu_requeue_tokens = []
    for row in queue["items"]:
        if not isinstance(row, dict):
            print("[queue] discarded malformed non-object record")
            continue
        if row.get("status") not in ("queued", "publishing", "published", "failed", "needs_review"):
            print("[queue] quarantined record with invalid status")
            row["status"] = "needs_review"
            row["review_reason"] = "Invalid or missing queue status"
        if row.get("status") == "publishing":
            row["status"] = "needs_review"
            row["needs_review_at"] = iso(t0)
            row["review_reason"] = "Previous run stopped during Facebook upload; publication outcome is uncertain. Check Page before retrying to prevent duplicates."
        row.setdefault("priority", "normal")
        row.setdefault("meta", {})
        if not isinstance(row["meta"], dict):
            row["meta"] = {}
        row["meta"].setdefault("scores", {})
        if not isinstance(row["meta"]["scores"], dict):
            row["meta"]["scores"] = {}
        row["meta"]["scores"].setdefault("composite", 0)
        row.setdefault("poster_language", "ur" if has_urdu_script((row.get("poster") or {}).get("ur", "")) else "en")
        if not valid_timestamp(row.get("created")):
            row["created"] = iso(t0)
            row["status"] = "needs_review"
            row["review_reason"] = "Invalid queue creation timestamp; manual review required"
        if not valid_timestamp(row.get("not_before")):
            row["not_before"] = iso(t0)
            row["status"] = "needs_review"
            row["review_reason"] = "Invalid scheduled timestamp; manual review required"
        link_item = row.get("type") in ("youtube", "social_link")
        if (not row.get("headline") or not row.get("caption") or
                (not link_item and not isinstance(row.get("poster"), dict)) or
                (link_item and not row.get("link"))):
            row["status"] = "needs_review"
            row["review_reason"] = "Incomplete queue record; manual review required"
            row.setdefault("needs_review_at", iso(t0))
        elif (not link_item and row.get("status") == "queued"
              and not has_urdu_script((row.get("poster") or {}).get("ur", ""))
              and not str((row.get("poster") or {}).get("en") or "").strip()):
            row["status"] = "needs_review"
            row["needs_review_at"] = iso(t0)
            row["review_reason"] = "Poster has neither a valid Urdu headline nor an English fallback."
            if row.get("qid"):
                legacy_urdu_requeue_ids.add(str(row["qid"]))
            if isinstance(row.get("tokens"), list) and row["tokens"]:
                legacy_urdu_requeue_tokens.append(frozenset(str(token) for token in row["tokens"]))
        if row.get("status") == "published" and not (
            isinstance(row.get("published"), dict) and valid_timestamp(row["published"].get("time"))
        ):
            row["status"] = "needs_review"
            row["review_reason"] = "Published record missing/invalid publication timestamp; manual reconciliation required"
            row.setdefault("needs_review_at", iso(t0))
        valid_items.append(row)
    queue["items"] = valid_items
    # Restore new-video promotions; engagement polls remain retired.
    queue["items"] = [it for it in queue["items"] if it.get("type") != "engage"]
    housekeeping(queue, t0, review_archive)

    # rolling pool of recent items so clusters keep their full coverage between runs
    new_items, stats = collect_new(state)
    youtube_info = youtube_step(state, queue, t0)
    social_info = social_promotions_step(state, queue, t0)
    pool = [p for p in state.get("pool", [])
            if isinstance(p, dict) and p.get("id") and p.get("source") and p.get("kind")
            and p.get("title") and p.get("link") and valid_timestamp(p.get("ts"))
            and t0 - parse(p["ts"]) < timedelta(hours=POOL_HOURS)]
    pool_ids = {p["id"] for p in pool}
    pool += [i for i in new_items if i["id"] not in pool_ids]
    trends, trends_basis = fetch_trends()

    items = [{**p, "ts": parse(p["ts"])} for p in pool]
    clusters = ed.cluster_items(items)
    history = [h for h in state.get("history", []) if isinstance(h, dict)
               and isinstance(h.get("tokens"), (list, tuple)) and h.get("tokens")
               and valid_timestamp(h.get("last_seen")) and t0 - parse(h["last_seen"]) < timedelta(hours=24)]
    published = recent_published_history(state, t0)
    queued_tokens = [{"tokens": i.get("tokens", []), "urls": i.get("urls", [])} for i in queue["items"] if i["status"] in ("queued", "published")]

    dups = unchanged = 0
    candidates = []
    for c in clusters:
        if not strip_excluded_international_members(c):
            print(f"[source-policy] excluded Pakistan-related BBC/CNN/Al Jazeera item: {c['title'][:90]}")
            continue
        hi = ed.match_list(c["tokens"], history)
        hist = history[hi] if hi is not None else None
        # Keep every quarantined legacy story eligible across multiple refill cycles;
        # only the selected/enqueued subset is marked analysed again below.
        legacy_requeue_match = (
            c.get("id") in legacy_urdu_requeue_ids
            or any(ed.sim(c["tokens"], old_tokens) >= 0.50 for old_tokens in legacy_urdu_requeue_tokens)
        )
        if hist is not None and legacy_requeue_match:
            hist["analysed_n"] = None
        c["sig"] = ed.trend_signals(c, trends, hist, t0)
        # Cross-run deduplication: match canonical article URLs first, then story-token similarity.
        cluster_urls = {ed.canonical_url(m.get("link", "")) for m in c["members"] if m.get("link")}
        duplicate = False
        for prior in published + queued_tokens:
            prior_urls = {ed.canonical_url(u) for u in prior.get("urls", []) if u}
            if cluster_urls and prior_urls and cluster_urls.intersection(prior_urls):
                duplicate = True
                break
            prior_tokens = prior.get("tokens", [])
            if prior_tokens and ed.sim(c["tokens"], frozenset(prior_tokens)) >= 0.50:
                duplicate = True
                break
        if duplicate:
            dups += 1
            print(f"[priority] P5 DUPLICATE — excluded: {c['title'][:90]}")
        elif hist and hist.get("analysed_n") is not None and not legacy_requeue_match and c["n_sources"] < hist["analysed_n"] + 2:
            unchanged += 1
        else:
            candidates.append(c)
        # update history (measured growth between runs)
        if hist is None:
            history.append({"tokens": sorted(c["tokens"])[:14], "first_seen": iso(t0), "last_seen": iso(t0),
                            "n_sources": c["n_sources"], "analysed_n": None})
            c["hist"] = history[-1]
        else:
            hist["last_seen"], hist["n_sources"] = iso(t0), c["n_sources"]
            c["hist"] = hist
    for c in candidates:
        c["pre"] = ed.prelim_score(c, c["sig"], t0)
    candidates = [c for c in sorted(candidates, key=lambda c: (not is_direct_publisher_cluster(c), -c["pre"]))
                  if is_direct_publisher_cluster(c) or c["pre"] > -15][:ANALYSE_TOP]
    print(f"[info] pool {len(pool)} -> {len(clusters)} clusters -> {len(candidates)} to analyse "
          f"(dups {dups}, unchanged {unchanged})")

    info = {"now": t0, "new_items": len(new_items), "pool": len(pool), "clusters": len(clusters), "dups": dups,
            "unchanged": unchanged, "stats": stats, "trends_basis": trends_basis, "n_trends": len(trends), "youtube": youtube_info,
            "queued_now": [], "queue": queue, "publish_note": "", "publisher": "facebook_posters_and_youtube_links"}
    gemini_ok = True
    depth = sum(1 for i in queue["items"] if i["status"] == "queued" and i["priority"] == "normal")
    last_an = parse(state["last_analysis"]) if valid_timestamp(state.get("last_analysis")) else None
    strong = any(is_direct_publisher_cluster(c) or c["pre"] >= FORCE_PRE for c in candidates)
    cadence_ok = last_an is None or t0 - last_an >= timedelta(minutes=ANALYSIS_EVERY_MIN)
    if candidates and not strong and not (cadence_ok and depth < DEPTH_SKIP):
        print(f"[info] analysis skipped (queue depth {depth}, last analysis "
              f"{'never' if not last_an else int((t0 - last_an).total_seconds() // 60)} min ago); stories wait in the pool")
        candidates = []
    if candidates:
        state["last_analysis"] = iso(t0)
        try:
            normal_slots_left = max(0, QUEUE_CAP - depth)
            direct_candidate_count = sum(1 for c in candidates if is_direct_publisher_cluster(c))
            # Build the trusted-publisher buffer first. Once it reaches 24, assess
            # ordinary sources too, but pause that optional lane again at a completely
            # full 28-item queue. This prevents non-trusted coverage starving forever.
            defer_ordinary = defer_ordinary_lane(depth, direct_candidate_count)
            stories = analyse(candidates, defer_ordinary=defer_ordinary)
            # Soft-PR desk: retain promotional announcements as research leads, but do not schedule
            # them until independent accountability evidence is found. This is a hold, not a verdict.
            research_path = os.path.join(STATE_DIR, "accountability-research.json")
            research_holds = []
            research_cases = []
            for story in stories:
                if story.get("direct_source"):
                    publishable_direct = story
                    publishable_direct["quality_review"] = {"decision": "approved", "score_penalty": 0}
                    continue
                review = story.get("quality_review") or eq.assess_story(story)
                story["quality_review"] = review
                if review.get("requires_accountability_research"):
                    research_cases.append(story)
                    if not DRY_RUN:
                        try:
                            found = eq.attach_research_leads(story, research_path, iso(t0), limit=16)
                            print(f"[research] stored {found} unverified discovery leads for: {story['event'][:70]}")
                        except Exception as research_error:
                            print(f"[research] discovery unavailable; case retained: {research_error}")
                            eq.ensure_research_case(story, research_path, iso(t0))
                if review.get("decision") == "research_required":
                    research_holds.append(story)
            if research_holds:
                print(f"[quality] held {len(research_holds)} stories for accountability research; not queued")
                stories = [s for s in stories if (s.get("quality_review") or {}).get("decision") != "research_required"]
            # Deterministic national-headline gate: model scores alone cannot publish routine items.
            eligible_stories=[]
            for story in stories:
                if story.get("direct_source"):
                    eligible_stories.append(story)
                    continue
                accepted, reason=ep.eligible(story)
                if accepted:
                    eligible_stories.append(story)
                else:
                    print(f"[quality] held non-headline item ({reason}): {str(story.get('event') or '')[:100]}")
            stories=eligible_stories
            # P1-P3 are publishable ranks. P4 is retained for manual/editorial review;
            # P5 duplicates and stale items never enter the active queue.
            publishable = []
            review_log = state.setdefault("editorial_review", [])
            for story in stories:
                # A saturated story with no fresh publisher update for six hours is P5.
                try:
                    # Use the latest publisher update, not the first headline time.
                    story["stale"] = t0 - parse(story.get("last_update")) > timedelta(hours=6)
                except Exception:
                    story["stale"] = False
                band = ("P5" if story["stale"] else story.get("editorial_priority_band")) if story.get("direct_source") else ep.priority_band(story, trusted_publisher=is_trusted_publisher_story(story))
                story["editorial_priority_band"] = band
                if band == "P5":
                    print(f"[priority] P5 STALE — excluded: {str(story.get('event') or '')[:90]}")
                    if story.get("direct_source") and isinstance(story.get("cluster", {}).get("hist"), dict):
                        story["cluster"]["hist"]["analysed_n"] = story["cluster"].get("n_sources", 0)
                    continue
                if band == "P4":
                    review_log.append({"id": story.get("id"), "event": story.get("event"),
                                       "band": "P4", "reason": (story.get("quality_review") or {}).get("reason")
                                                  or "Original source or claim status needs editorial review",
                                       "source": (story.get("original_source") or {}).get("name"),
                                       "url": (story.get("original_source") or {}).get("url"),
                                       "held_at": iso(t0), "status": "held_not_publishable"})
                    print(f"[priority] P4 HOLD — not scheduled: {str(story.get('event') or '')[:90]}")
                    continue
                publishable.append(story)
            state["editorial_review"] = review_log[-500:]
            stories = publishable
            print(f"[priority] publishable P1-P3={len(stories)}; P4 held for review; P5 duplicates/stale excluded")
            memory_path = os.path.join(STATE_DIR, "event-memory.json")
            for story in stories:
                story["related_memory"] = nm.related_memory(story, memory_path, limit=3)
            if not DRY_RUN and stories:
                added_memory, total_memory = nm.remember(stories, memory_path, iso(t0))
                print(f"[memory] archived {added_memory} new dated events; total archive {total_memory}")
                # The historical controversy scanner was removed during the poster-only
                # simplification. Do not call a missing function here: optional research
                # tooling must never abort the core collect -> verify -> queue -> publish path.
                # Keep the dated event memory above; controversy comparisons remain disabled
                # until a real, tested scanner is implemented.
            info["lists"] = ed.top_lists(stories)
            min_comp = MIN_COMPOSITE if depth >= 4 else FILL_COMPOSITE
            # Maintain a rolling 24-28 approved-story buffer. Never overfill it;
            # breaking stories remain eligible for immediate treatment separately.
            normal_slots_left = max(0, QUEUE_CAP - depth)
            # Still inspect the candidate set at a full normal buffer so a genuinely
            # urgent breaking/high-priority item can bypass the routine buffer cap.
            selection_limit = min(SELECT_N, normal_slots_left)
            direct_ready = [s for s in stories if s.get("direct_source")]
            direct_breaking = [s for s in direct_ready if s.get("priority") == "breaking"]
            direct_normal = [s for s in direct_ready if s.get("priority") != "breaking"]
            ordinary_ready = [s for s in stories if not s.get("direct_source")]
            # Breaking bypasses the routine buffer. Non-breaking trusted stories use
            # remaining normal slots, so a 4-per-cycle intake cannot overwhelm 1-per-cycle publishing.
            chosen = list(direct_breaking)
            # Also let an AI-reviewed P1 from other authentic sources bypass a full
            # normal buffer; ordinary P2/P3 stories still respect the 28-item cap.
            ordinary_breaking = [s for s in ordinary_ready
                                 if ep.priority_band(s, trusted_publisher=is_trusted_publisher_story(s)) == "P1"]
            chosen.extend(ordinary_breaking[:max(0, SELECT_N - len(chosen))])
            ordinary_regular = [s for s in ordinary_ready if s.get("id") not in
                                {x.get("id") for x in ordinary_breaking}]
            remaining = max(0, selection_limit - len(chosen))
            # Reserve one normal slot for Pakistani or international political coverage
            # whenever an eligible candidate exists; this prevents other desks crowding it out.
            political_pick = reserve_political_story(direct_normal, ordinary_regular) if remaining else None
            if political_pick:
                chosen.append(political_pick)
                direct_normal = [x for x in direct_normal if x.get("id") != political_pick.get("id")]
                ordinary_regular = [x for x in ordinary_regular if x.get("id") != political_pick.get("id")]
                print(f"[selection] reserved political coverage slot: {political_pick.get('event','')[:90]}")
            remaining = max(0, selection_limit - len(chosen))
            direct_budget = direct_normal_selection_budget(remaining, direct_normal, ordinary_regular)
            chosen.extend(direct_normal[:direct_budget])
            remaining = max(0, selection_limit - len(chosen))
            if remaining:
                chosen.extend(ed.select_balanced(ordinary_regular, remaining, MIN_CONFIDENCE, min_comp,
                                                  BREAK_URGENCY, BREAK_CONFIDENCE, max_breaking=2))
            # Ordinary AI-reviewed candidates can be marked analysed now. Direct-publisher
            # candidates are checkpointed only after a queue write actually succeeds.
            for c in candidates:
                if not is_direct_publisher_cluster(c) and not defer_ordinary and selection_limit > 0:
                    c["hist"]["analysed_n"] = c["n_sources"]
            print(f"[queue] normal approved buffer={depth}/{QUEUE_CAP}; replenishment slots={min(SELECT_N, normal_slots_left)}; urgent review remains enabled")
            for story in chosen:
                band = story.get("editorial_priority_band", "P3")
                if band == "P1":
                    story["priority"] = "breaking"
                else:
                    # P2 is a ranking advantage, not a cadence bypass. It still receives
                    # a normal ten-minute slot so the intake cannot flood the delivery queue.
                    story["priority"] = "normal"
            written = write_posts(chosen) if chosen else {}
            # Retry selected stories if creative generation failed; don't let an AI
            # writing outage mark the cluster as fully analysed.
            for n, story in enumerate(chosen, 1):
                if n not in written:
                    story["cluster"]["hist"]["analysed_n"] = None
            # Trusted publisher fast-lane items bypass this check; all other written items
            # remain fail-closed and are retried if their additional AI check is unavailable.
            written, unchecked = fact_check(chosen, written)
            for n in unchecked:  # fact-check could not run for these: retry them next time
                chosen[n - 1]["cluster"]["hist"]["analysed_n"] = None
            normal_added = 0
            for n, s in enumerate(chosen, 1):
                w = written.get(n)
                if not w:
                    continue
                if s.get("priority") not in ("breaking", "high") and depth + normal_added >= QUEUE_CAP:
                    s["cluster"]["hist"]["analysed_n"] = None
                    print(f"[queue] normal buffer full ({QUEUE_CAP}); holding for next cycle: {s['event'][:60]}")
                    continue
                if s.get("priority") not in ("breaking", "high") and assign_slot(queue, t0) - t0 > timedelta(hours=MAX_AHEAD_H):
                    s["cluster"]["hist"]["analysed_n"] = None
                    print(f"[info] queue is full for the next {MAX_AHEAD_H}h; held for next cycle: {s['event'][:60]}")
                    continue
                try:
                    it = enqueue(queue, s, w, build_caption(s, w), t0)
                except Exception as queue_error:
                    s["cluster"]["hist"]["analysed_n"] = None
                    print(f"[queue] failed to enqueue; item retained for next cycle: {queue_error}")
                    USAGE["errors"].append(str(queue_error)[:140])
                    continue
                if it["priority"] == "normal":
                    normal_added += 1
                info["queued_now"].append(it)
                if s.get("direct_source"):
                    s["cluster"]["hist"]["analysed_n"] = s["cluster"]["n_sources"]
        except Exception as ex:  # a Gemini outage must never publish incomplete output
            gemini_ok = False
            print(f"[error] editorial analysis failed, nothing new queued: {ex}")
            USAGE["errors"].append(str(ex)[:140])
    else:
        print("[info] no new story clusters to analyse (no Gemini call made)")

    # Revalidate legacy queued stories against the CURRENT source policy before any post.
    # This prevents pre-rollout Indian/unsupported sources or unverified fast-lane labels
    # from slipping through after the rules have changed.
    held_old = 0
    excluded_old = 0
    for queued in queue["items"]:
        if queued.get("status") != "queued" or queued.get("type") in ("engage", "youtube"):
            continue
        meta = queued.get("meta") or {}
        original = meta.get("original_source") or {}
        discovery = meta.get("discovery") or {}
        names = [str(x or "").strip() for x in (
            discovery.get("name"), original.get("name"), queued.get("source_name")
        ) if str(x or "").strip()]
        source_label = " | ".join(names)
        source_text = " ".join(str(x or "") for x in (
            queued.get("headline"), queued.get("title"), queued.get("caption"),
            discovery.get("name"), original.get("name")
        ))
        candidate_urls = [
            original.get("publisher_url"), original.get("url"),
            discovery.get("publisher_url"), discovery.get("url")
        ]
        source_url = next((str(u) for u in candidate_urls if u), "")
        if is_blocked(source_label, source_url, source_text):
            queued["status"] = "failed"
            queued["failure_reason"] = "Excluded by current source policy (Indian outlet, India-source restriction, or excluded Pakistan report)."
            meta["source_policy_excluded"] = True
            queued["meta"] = meta
            excluded_old += 1
            continue

        allowed_publisher_url = ""
        for candidate_url in candidate_urls:
            host = (urlparse(str(candidate_url or "")).hostname or "").removeprefix("www.")
            if any(host == d or host.endswith("." + d) for d in set(TRUSTED_PUBLISHERS) | INTERNATIONAL_DESKS):
                allowed_publisher_url = str(candidate_url)
                break
        publisher_member = {
            "source": source_label, "link": source_url,
            "publisher_url": allowed_publisher_url
        }
        claimed_direct = bool(
            meta.get("direct_source") or meta.get("source_lane") == "publisher_fast_lane"
            or any(name.lower() in FAST_LANE_NAMES for name in names)
        )
        verified_direct = is_fast_lane_member(publisher_member)
        if claimed_direct and not verified_direct:
            queued["status"] = "needs_review"
            queued["needs_review_at"] = iso(t0)
            queued["review_reason"] = "Legacy fast-lane item lacks a verifiable original publisher domain; held to prevent an unverified post."
            held_old += 1
            continue
        if verified_direct:
            meta["direct_source"] = True
            meta["source_lane"] = "publisher_fast_lane"
            meta.setdefault("editorial_priority_band", "P2")
            queued["meta"] = meta
            continue

        scores = meta.get("scores") or {}
        legacy_story = {"scope": meta.get("scope"), "importance_class": meta.get("importance_class"),
                        "confidence": scores.get("confidence"), "importance": scores.get("importance"),
                        "public_interest": scores.get("public_interest"), "urgency": scores.get("urgency"),
                        "national_impact": meta.get("national_impact"),
                        "regional_impact": meta.get("regional_impact"), "global_impact": meta.get("global_impact"),
                        "pakistan_relevance": scores.get("pakistan_relevance"), "why_pk": meta.get("why_pk")}
        accepted, reason = ep.eligible(legacy_story)
        if not accepted:
            queued["status"] = "needs_review"
            queued["needs_review_at"] = iso(t0)
            queued["review_reason"] = "Strict headline recheck: " + reason
            held_old += 1
    if held_old or excluded_old:
        print(f"[queue-policy] held for review={held_old}; excluded by current source rules={excluded_old}")

    publish_ok = True
    # Publish at most one Facebook news poster per run
    item, why = pick_due(queue, t0)
    if item is None:
        info["publish_note"] = f"No post published: {why}."
    elif DRY_RUN:
        if item.get("type") in ("youtube", "social_link"):
            info["publish_note"] = f"DRY RUN: would publish social link '{item.get('link')}' now."
        else:
            path = make_poster(item, "dryrun")
            info["publish_note"] = f"DRY RUN: would publish '{item['headline']}' now (poster saved: {path})."
    else:
        ok = publish_one(queue, state, item, t0)
        publish_ok = bool(ok)
        info["publish_note"] = f"Published '{item['headline']}'." if ok else "Publishing failed; item retained or quarantined for safe review."
    if DRY_RUN:  # draw posters for what was queued so they can be inspected
        for it in info["queued_now"]:
            make_poster(it, "dryrun")

    info["youtube"] = youtube_info
    info["social"] = social_info
    report = build_report(info)
    print("\n" + report)
    report_dir = "reports" if DRY_RUN else os.path.join(STATE_DIR, "reports")
    os.makedirs(report_dir, exist_ok=True)
    with open(f"{report_dir}/latest.md", "w") as f:
        f.write(report)

    if not DRY_RUN:
        ts = t0.timestamp()
        for it in new_items:
            state.setdefault("seen", {})[it["id"]] = ts
        state["seen"] = {k: v for k, v in state["seen"].items() if v > ts - 3 * 86400}
        # publish_one() may have appended a post after the initial history snapshot.
        # Refresh from state before saving so the just-published item is never overwritten.
        published = recent_published_history(state, t0)
        state.update(pool=pool, history=history, published=published, last_run=iso(t0))
        for p in glob.glob(f"{POSTER_DIR}/*.jpg"):
            if os.path.getmtime(p) < time.time() - 3 * 86400:
                os.remove(p)
        save_json(STATE_FILE, state)
        save_json(QUEUE_FILE, queue)
        save_json(REVIEW_ARCHIVE_FILE, review_archive)
        if not publish_ok:
            # Persist queue/state first, then mark the Actions run failed so the outage is visible.
            sys.exit(1)
        if not gemini_ok and not any(i["status"] == "queued" for i in queue["items"]):
            sys.exit(1)


if __name__ == "__main__":
    main()
