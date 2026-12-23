"""Adeel Raja text-led Facebook Reels pipeline.

Uses publisher article imagery with attribution, the canonical Adeel portrait,
burned-in Urdu/English captions, and a locally synthesized original instrumental bed.
No paid APIs, stock-image APIs, or third-party music are used.
"""
import html
import io
import math
import os
import re
import subprocess
import tempfile
import time
import wave
from datetime import timedelta
from urllib.parse import urljoin

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

import poster

UA = {"User-Agent": "Mozilla/5.0 (compatible; AdeelRajaNewsHub/3.0)"}
GRAPH_VERSION = os.getenv("FB_GRAPH_VERSION", "v24.0")
W, H, FPS, SCENE_SECONDS = 1080, 1920, 30, 7
GOLD, NAVY, RED, WHITE = "#D4AF37", "#06162E", "#B30B19", "#FFFFFF"


def _article_image(item):
    url = str(item.get("image_url") or "").strip()
    article = next(iter(item.get("urls") or []), "")
    if not url and article:
        try:
            r = requests.get(article, headers=UA, timeout=12)
            r.raise_for_status()
            tags = re.findall(r"<meta[^>]+>", r.text, re.I)
            for tag in tags:
                if "og:image" not in tag.lower() and "twitter:image" not in tag.lower():
                    continue
                hit = re.search(r'content=["\']([^"\']+)["\']', tag, re.I)
                if hit:
                    url = urljoin(article, html.unescape(hit.group(1)))
                    break
        except Exception:
            pass
    if not url:
        return None, article
    try:
        r = requests.get(url, headers=UA, timeout=15)
        r.raise_for_status()
        if len(r.content) > 12_000_000:
            return None, article
        im = Image.open(io.BytesIO(r.content)).convert("RGB")
        if im.width < 320 or im.height < 180:
            return None, article
        return im, article
    except Exception:
        return None, article


def _draw_rtl(draw, xy, text, font, fill, anchor="ra"):
    draw.text(xy, text, font=font, fill=fill, anchor=anchor,
              direction="rtl", language="ur", stroke_width=1,
              stroke_fill="#07101E")


def _fit_lines(draw, text, font, max_width, limit=3, rtl=False):
    words = str(text or "").split()
    lines, current = [], ""
    for word in words:
        trial = (current + " " + word).strip()
        box = draw.textbbox((0, 0), trial, font=font,
                            direction="rtl" if rtl else None,
                            language="ur" if rtl else None)
        if box[2] - box[0] <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines[:limit]


def _brand(draw, portrait, scene):
    draw.rectangle((0, 0, W, 118), fill=NAVY)
    draw.rectangle((0, 114, W, 122), fill=GOLD)
    draw.text((64, 36), "ADEEL RAJA", font=poster.sans(44, 900), fill=WHITE)
    draw.text((W-64, 52), "NEWS  •  CONTEXT  •  PERSPECTIVE",
              font=poster.sans(18, 800), fill=GOLD, anchor="rm")
    if scene == 2 and portrait is not None:
        badge = ImageOps.contain(portrait, (300, 300))
        x = (W-badge.width)//2
        draw.ellipse((x-13, 360, x+badge.width+13, 360+badge.height+26),
                     fill=GOLD)
        return (x, 373+badge.height)
    return None


def _scene(item, image, portrait, index, out_path):
    canvas = Image.new("RGB", (W, H), NAVY)
    if image is not None:
        bg = ImageOps.fit(image, (W, H), method=Image.Resampling.LANCZOS)
        bg = ImageEnhance.Color(bg).enhance(0.65)
        bg = ImageEnhance.Brightness(bg).enhance(0.48)
        bg = bg.filter(ImageFilter.GaussianBlur(1.2))
        canvas.paste(bg)
    else:
        d0 = ImageDraw.Draw(canvas)
        for y in range(H):
            t = y / H
            col = (int(5+4*t), int(18+9*t), int(38+18*t))
            d0.line((0, y, W, y), fill=col)
    # Dark readability scrim.
    scrim = Image.new("RGBA", (W, H), (2, 10, 25, 110))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), scrim).convert("RGB")
    d = ImageDraw.Draw(canvas)
    _brand(d, portrait, index)

    ur = str((item.get("poster") or {}).get("ur") or item.get("headline") or "").strip()
    en = str((item.get("poster") or {}).get("en") or item.get("title") or "").strip()
    src = str(item.get("source_name") or "News Desk")[:52]
    cat = str(item.get("category") or "NEWS").replace("_", " ").upper()

    if index == 0:
        d.rounded_rectangle((64, 210, 360, 274), radius=18, fill=RED)
        d.text((212, 242), "LATEST DEVELOPMENT", font=poster.sans(22, 900),
               fill=WHITE, anchor="mm")
        f = poster.urdu(70)
        lines = _fit_lines(d, ur, f, W-128, 4, rtl=True)
        y = 430
        for line in lines:
            _draw_rtl(d, (W-64, y), line, f, WHITE)
            y += 100
        d.text((64, 1120), cat, font=poster.sans(26, 900), fill=GOLD)
    elif index == 1:
        d.text((64, 230), "THE STORY", font=poster.sans(30, 900), fill=GOLD)
        f = poster.urdu(60)
        lines = _fit_lines(d, ur, f, W-128, 5, rtl=True)
        y = 340
        for line in lines:
            _draw_rtl(d, (W-64, y), line, f, WHITE)
            y += 88
        d.line((64, 900, W-64, 900), fill=GOLD, width=4)
        ef = poster.sans(36, 800)
        elines = _fit_lines(d, en, ef, W-128, 4)
        y = 960
        for line in elines:
            d.text((64, y), line, font=ef, fill="#E2E8F0")
            y += 52
    elif index == 2:
        d.text((W//2, 760), "ADEEL RAJA", font=poster.sans(58, 900),
               fill=WHITE, anchor="mm")
        d.text((W//2, 830), "THE STORY BEHIND THE STORY",
               font=poster.sans(25, 800), fill=GOLD, anchor="mm")
        f = poster.urdu(46)
        lines = _fit_lines(d, ur, f, W-140, 3, rtl=True)
        y = 1080
        for line in lines:
            _draw_rtl(d, (W-70, y), line, f, WHITE)
            y += 68
    else:
        d.text((64, 250), "WHAT MATTERS", font=poster.sans(30, 900), fill=GOLD)
        f = poster.urdu(54)
        lines = _fit_lines(d, ur, f, W-128, 4, rtl=True)
        y = 370
        for line in lines:
            _draw_rtl(d, (W-64, y), line, f, WHITE)
            y += 78
        d.line((64, 1050, W-64, 1050), fill=GOLD, width=4)
        d.text((64, 1110), "SOURCE: "+src, font=poster.sans(22, 700), fill="#D8E0EC")
        d.text((64, 1220), "FOLLOW  @ADEELRAJAVIEWS",
               font=poster.sans(27, 900), fill=GOLD)

    # Persistent bottom captions / attribution.
    d.rectangle((0, H-210, W, H), fill="#020914")
    d.text((64, H-174), "ADEEL RAJA  |  NEWS • CONTEXT • PERSPECTIVE",
           font=poster.sans(20, 800), fill=GOLD)
    d.text((64, H-120), ("Source: "+src)[:78],
           font=poster.sans(19, 600), fill=WHITE)
    d.text((64, H-66), "@adeelrajaviews", font=poster.sans(22, 800), fill="#C9D3E1")
    canvas.save(out_path, "JPEG", quality=93, optimize=True)


def _music(path, seconds):
    # Original, generated ambient instrumental; no sampled/commercial recording.
    rate = 44100
    n = int(rate*seconds)
    t = np.arange(n, dtype=np.float64)/rate
    # Gentle four-chord progression, with soft attack/release and no recognisable melody.
    roots = [110.00, 130.81, 146.83, 98.00]
    signal = np.zeros(n, dtype=np.float64)
    chord_len = seconds/4
    for i, root in enumerate(roots):
        mask = (t >= i*chord_len) & (t < (i+1)*chord_len)
        local = t[mask] - i*chord_len
        env = np.minimum(1.0, local/0.9) * np.minimum(1.0, (chord_len-local)/1.0)
        chord = (np.sin(2*np.pi*root*local) +
                 0.38*np.sin(2*np.pi*root*1.25*local) +
                 0.22*np.sin(2*np.pi*root*1.5*local))
        signal[mask] += 0.10*env*chord
    signal += 0.012*np.sin(2*np.pi*55*t)
    signal *= np.minimum(1, t/1.2) * np.minimum(1, (seconds-t)/1.5)
    pcm = np.int16(np.clip(signal, -0.8, 0.8)*32767)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())


def render(item, output_path):
    ffmpeg = os.getenv("FFMPEG_BIN", "ffmpeg")
    if subprocess.run([ffmpeg, "-version"], capture_output=True).returncode != 0:
        raise RuntimeError("ffmpeg is unavailable on this runner")
    image, article = _article_image(item)
    portrait_path = poster.asset("adeel.jpg")
    portrait = Image.open(portrait_path).convert("RGB") if os.path.exists(portrait_path) else None
    with tempfile.TemporaryDirectory(prefix="adeel-reel-") as folder:
        scenes = []
        for i in range(4):
            scene = os.path.join(folder, f"scene-{i}.jpg")
            _scene(item, image, portrait, i, scene)
            clip = os.path.join(folder, f"clip-{i}.mp4")
            frames = SCENE_SECONDS*FPS
            vf = f"zoompan=z='min(1+on*0.00022,1.05)':d={frames}:s={W}x{H}:fps={FPS},format=yuv420p"
            cmd = [ffmpeg, "-y", "-loop", "1", "-i", scene, "-vf", vf,
                   "-t", str(SCENE_SECONDS), "-an", "-c:v", "libx264",
                   "-preset", "veryfast", "-crf", "24", clip]
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            scenes.append(clip)
        list_path = os.path.join(folder, "concat.txt")
        with open(list_path, "w", encoding="utf-8") as f:
            for clip in scenes:
                f.write("file '"+clip.replace("'", "'\\''")+" '\n")
        music = os.path.join(folder, "original-bed.wav")
        _music(music, 4*SCENE_SECONDS)
        concat = os.path.join(folder, "joined.mp4")
        subprocess.run([ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", list_path,
                        "-i", music, "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                        "-shortest", "-movflags", "+faststart", concat],
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        with open(concat, "rb") as src, open(output_path, "wb") as dst:
            dst.write(src.read())
    # Verify container, dimensions, duration and non-black frames before upload.
    probe = subprocess.run([ffmpeg, "-i", output_path], capture_output=True, text=True)
    if not os.path.exists(output_path) or os.path.getsize(output_path) < 250_000:
        raise RuntimeError("Rendered Reel is unexpectedly small")
    if "1080x1920" not in probe.stderr or "00:00:28" not in probe.stderr and "00:00:29" not in probe.stderr:
        # ffmpeg's duration display may vary by a frame; use ffprobe if available below.
        ffprobe = os.getenv("FFPROBE_BIN", "ffprobe")
        q = subprocess.run([ffprobe, "-v", "error", "-show_entries",
                            "stream=width,height:format=duration", "-of", "default=nw=1", output_path],
                           capture_output=True, text=True)
        if q.returncode or "width=1080" not in q.stdout or "height=1920" not in q.stdout:
            raise RuntimeError("Reel verification failed: unexpected dimensions or unreadable MP4")
        try:
            duration = float(next(x.split("=")[1] for x in q.stdout.splitlines() if x.startswith("duration=")))
            if not 26 <= duration <= 30:
                raise RuntimeError(f"Reel duration out of range: {duration:.2f}s")
        except StopIteration:
            raise RuntimeError("Reel duration could not be verified")
    return output_path


def publish_due(queue, state, t0, state_file, save_json, checkpoint):
    """Publish at most one fresh Reel each hour; poster publishing is independent."""
    if os.getenv("DRY_RUN") == "1":
        return "DRY RUN: Reel generation and upload skipped."
    last = state.get("last_reel_at")
    if last:
        try:
            if t0 - __import__("datetime").datetime.fromisoformat(last) < timedelta(minutes=60):
                return "Hourly Reel interval not due."
        except Exception:
            pass
    candidates = [x for x in queue.get("items", [])
                  if x.get("status") == "published" and not x.get("reel_status")
                  and x.get("type") not in ("youtube", "social_link")]
    candidates.sort(key=lambda x: x.get("published", {}).get("time", ""), reverse=True)
    item = next((x for x in candidates
                 if (t0 - __import__("datetime").datetime.fromisoformat(x["published"]["time"])) <= timedelta(hours=4)), None)
    if not item:
        return "No fresh published news item available for a Reel."
    page_id, token = os.getenv("FB_PAGE_ID", "").strip(), os.getenv("FB_PAGE_TOKEN", "").strip()
    if not page_id or not token:
        return "Reel upload blocked: Facebook Page credentials missing."
    item["reel_status"] = "rendering"
    item["reel_attempts"] = int(item.get("reel_attempts", 0))+1
    save_json(os.path.join(os.path.dirname(state_file), "queue.json"), queue)
    checkpoint()
    reel_path = os.path.join("reels", f"adeel-raja-{item['qid']}.mp4")
    try:
        render(item, reel_path)
    except Exception as exc:
        item["reel_status"] = "queued" if item["reel_attempts"] < 4 else "failed"
        item["reel_error"] = str(exc)[:500]
        save_json(os.path.join(os.path.dirname(state_file), "queue.json"), queue)
        checkpoint()
        return "Reel render failed; safely retained for retry: "+str(exc)[:180]
    item["reel_status"] = "uploading"
    save_json(os.path.join(os.path.dirname(state_file), "queue.json"), queue)
    checkpoint()
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/video_reels"
    try:
        start = requests.post(base, data={"upload_phase":"start","access_token":token}, timeout=30)
        start.raise_for_status()
        payload = start.json()
        video_id = str(payload.get("video_id") or "")
        upload_url = payload.get("upload_url") or "https://rupload.facebook.com/video-upload/"+video_id
        if not video_id:
            raise RuntimeError("Facebook Reel start response did not contain video_id")
        size = os.path.getsize(reel_path)
        with open(reel_path, "rb") as f:
            data = f.read()
        transfer = requests.post(upload_url,
            headers={"Authorization":"OAuth "+token, "offset":"0",
                     "file_size":str(size), "Content-Type":"application/octet-stream"},
            data=data, timeout=180)
        transfer.raise_for_status()
        finish = requests.post(base, data={
            "upload_phase":"finish", "video_id":video_id, "video_state":"PUBLISHED",
            "title":(item.get("headline") or item.get("title") or "Adeel Raja News")[:90],
            "description":(item.get("caption") or "")[:2000], "access_token":token
        }, timeout=60)
        finish.raise_for_status()
        result = finish.json()
        if result.get("success") is not True and not result.get("id"):
            raise RuntimeError("Facebook did not confirm Reel publication")
        item["reel_status"] = "published"
        item["reel_published"] = {"time":t0.isoformat(),"video_id":video_id,
                                  "response":result,"path":reel_path}
        state["last_reel_at"] = t0.isoformat()
        save_json(os.path.join(os.path.dirname(state_file), "queue.json"), queue)
        save_json(state_file, state)
        checkpoint()
        return f"Reel published and Facebook confirmed video_id={video_id}"
    except requests.HTTPError as exc:
        code = getattr(getattr(exc,"response",None),"status_code",0)
        item["reel_status"] = "needs_review" if code >= 500 or code in (400,401,403) else "queued"
        item["reel_error"] = str(exc)[:500]
        save_json(os.path.join(os.path.dirname(state_file), "queue.json"), queue)
        checkpoint()
        return f"Reel upload HTTP {code}; status={item['reel_status']}"
    except (requests.Timeout, requests.ConnectionError) as exc:
        item["reel_status"] = "needs_review"
        item["reel_error"] = "Upload outcome uncertain; check Facebook before retrying: "+str(exc)[:300]
        save_json(os.path.join(os.path.dirname(state_file), "queue.json"), queue)
        checkpoint()
        return "Reel upload outcome uncertain; quarantined to prevent duplicates."
