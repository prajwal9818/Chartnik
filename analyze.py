"""
Analyze one YouTube video and save what it teaches under a topic.

Environment:
  VIDEO_URL        YouTube link              (required)
  TOPIC            topic to save under       (default: General)
  GEMINI_API_KEY   Google AI Studio key      (required)
  GEMINI_MODEL     optional, default gemini-flash-latest
  PROXY_URL        optional proxy for transcript download
  NTFY_TOPIC       optional, sends a phone notification when done

Steps: transcript (if YouTube allows it) -> insights -> save under the topic
-> rebuild that topic's combined "intelligence" -> publish to docs/knowledge/.
If the transcript is blocked, Gemini reads the video straight from its link.
"""
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone

import requests

IST = timezone(timedelta(hours=5, minutes=30))
KB_DIR = "docs/knowledge"
MODEL = os.environ.get("GEMINI_MODEL") or "gemini-flash-latest"
MAX_TRANSCRIPT_CHARS = 600_000

VIDEO_SYSTEM = """You are a sharp research analyst helping a busy retail investor in India learn from YouTube \
videos without watching them. Stay faithful to the video: never invent facts, numbers, price levels or quotes. \
Separate what is stated as fact from opinion and from unverified claims. Be concrete (names, numbers, levels, \
dates, timestamps like [12:30] when available). Flag promotional or pump-style language, missing risk \
discussion, and guarantees of returns. Write in English even if the video is in another language.
Return ONLY a JSON object with these keys:
"summary": string, 5-8 sentences covering the video's main argument,
"key_points": array of 8-12 short strings (include a timestamp when you know it),
"insights": array of 3-6 non-obvious takeaways, connections or implications worth remembering,
"claims_to_verify": array of claims that need checking, each with why,
"actionable": array of concrete things a viewer could do or watch for (levels, triggers, checklists), empty if none,
"stocks": array of {"name": string, "stance": "bullish|bearish|neutral", "note": string} for companies discussed,
"sentiment": one of "bullish","bearish","neutral","mixed","not-applicable",
"quality": string, 1-2 sentences on how trustworthy, balanced and evidence-based the video is."""

SYNTH_SYSTEM = """You maintain a living knowledge base on ONE topic for a retail investor, built from many \
YouTube videos. You receive the topic, the previous synthesis (may be empty) and the analysed videos. Produce an \
updated synthesis that merges everything: keep what is still supported, fold in new material, and make \
agreements, disagreements and gaps explicit. Do not invent facts that are not in the videos. Cite videos by \
their number in square brackets like [2].
Return ONLY a JSON object with these keys:
"headline": one sentence capturing the current best understanding,
"overview": 4-8 sentences,
"themes": array of {"title": string, "detail": string} (the main ideas, most important first),
"agreements": array of points several videos agree on,
"disagreements": array of points where videos conflict, say who says what,
"actionable": array of the most useful concrete things to do or watch,
"risks": array of risks and cautions raised or missing,
"open_questions": array of what is still unknown or worth researching next."""


# --------------------------------------------------------------------------
def video_id(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", url)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url.strip()):
        return url.strip()
    raise ValueError(f"Could not find a YouTube video id in: {url}")


def slugify(topic):
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")
    return slug or "topic-" + hashlib.md5(topic.encode()).hexdigest()[:6]


def video_meta(vid):
    try:
        r = requests.get("https://www.youtube.com/oembed", timeout=20, params={
            "url": f"https://www.youtube.com/watch?v={vid}", "format": "json"})
        r.raise_for_status()
        j = r.json()
        return j.get("title") or vid, j.get("author_name") or ""
    except Exception:
        return vid, ""


def fetch_transcript(vid):
    """Timestamped transcript text (about one line per 30 seconds)."""
    from youtube_transcript_api import YouTubeTranscriptApi
    kwargs = {}
    proxy = os.environ.get("PROXY_URL")
    if proxy:
        from youtube_transcript_api.proxies import GenericProxyConfig
        kwargs["proxy_config"] = GenericProxyConfig(http_url=proxy, https_url=proxy)
    listing = YouTubeTranscriptApi(**kwargs).list(vid)
    try:
        tr = listing.find_transcript(["en", "en-IN", "hi"])
    except Exception:
        tr = next(iter(listing))
    lines, buf, start = [], [], 0
    for sn in tr.fetch():
        if not buf:
            start = int(sn.start)
        buf.append(sn.text.replace("\n", " "))
        if sn.start - start >= 30:
            lines.append(f"[{start // 60:02d}:{start % 60:02d}] {' '.join(buf)}")
            buf = []
    if buf:
        lines.append(f"[{start // 60:02d}:{start % 60:02d}] {' '.join(buf)}")
    text = "\n".join(lines)
    if not text.strip():
        raise RuntimeError("empty transcript")
    return text


# --------------------------------------------------------------------------
def parse_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])


def gemini(parts, system, retries=4):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    body = {"contents": [{"role": "user", "parts": parts}],
            "systemInstruction": {"parts": [{"text": system}]},
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}}
    for attempt in range(retries):
        r = requests.post(url, headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
                          json=body, timeout=900)
        if r.status_code in (429, 500, 503) and attempt < retries - 1:
            time.sleep(20 * (attempt + 1))
            continue
        if r.status_code != 200:
            hint = " (set the GEMINI_MODEL repository variable to a current model)" if r.status_code == 404 else ""
            raise RuntimeError(f"Gemini error {r.status_code}{hint}: {r.text[:300]}")
        break
    cand = r.json()["candidates"][0]["content"]["parts"]
    return parse_json("".join(p.get("text", "") for p in cand))


def analyze_video(vid, title, channel):
    watch = f"https://www.youtube.com/watch?v={vid}"
    header = f"Video title: {title}\nChannel: {channel}\nLink: {watch}\n"
    source = "transcript"
    try:
        transcript = fetch_transcript(vid)
        os.makedirs(f"{KB_DIR}/transcripts", exist_ok=True)
        with open(f"{KB_DIR}/transcripts/{vid}.txt", "w") as f:
            f.write(f"{title}\n{channel}\n{watch}\n\n{transcript}\n")
        parts = [{"text": header + "\nTranscript:\n" + transcript[:MAX_TRANSCRIPT_CHARS]}]
    except Exception as e:
        print("Transcript unavailable, letting Gemini read the video directly:", type(e).__name__)
        source = "video"
        parts = [{"file_data": {"file_uri": watch}}, {"text": header + "\nAnalyze this video."}]
    result = gemini(parts, VIDEO_SYSTEM)
    entry = {"id": vid, "url": watch, "title": title, "channel": channel, "source": source,
             "added": datetime.now(IST).strftime("%d %b %Y")}
    for key, default in (("summary", ""), ("key_points", []), ("insights", []), ("claims_to_verify", []),
                         ("actionable", []), ("stocks", []), ("sentiment", "not-applicable"), ("quality", "")):
        entry[key] = result.get(key, default)
    return entry


def synthesize(kb):
    lines = [f"Topic: {kb['name']}", "", "Previous synthesis:",
             json.dumps(kb.get("synthesis") or {}, ensure_ascii=False), "", "Videos:"]
    for i, v in enumerate(kb["videos"], 1):
        lines.append(f"[{i}] {v['title']} - {v['channel']} ({v['added']}, sentiment {v['sentiment']})")
        lines.append("Summary: " + v["summary"])
        lines.append("Key points: " + " | ".join(v["key_points"][:10]))
        lines.append("Insights: " + " | ".join(v["insights"][:6]))
        lines.append("To verify: " + " | ".join(v["claims_to_verify"][:4]))
    return gemini([{"text": "\n".join(lines)}], SYNTH_SYSTEM)


def update_knowledge(topic, entry):
    os.makedirs(KB_DIR, exist_ok=True)
    slug = slugify(topic)
    path = f"{KB_DIR}/{slug}.json"
    try:
        with open(path) as f:
            kb = json.load(f)
    except Exception:
        kb = {"name": topic, "slug": slug, "videos": [], "synthesis": None}
    kb["videos"] = [v for v in kb["videos"] if v["id"] != entry["id"]] + [entry]
    kb["synthesis"] = synthesize(kb)
    kb["updated"] = datetime.now(IST).strftime("%d %b %Y, %H:%M IST")
    with open(path, "w") as f:
        json.dump(kb, f, ensure_ascii=False, indent=1)

    idx_path = f"{KB_DIR}/index.json"
    try:
        with open(idx_path) as f:
            idx = json.load(f)
    except Exception:
        idx = []
    idx = [t for t in idx if t["slug"] != slug]
    idx.insert(0, {"slug": slug, "name": kb["name"], "videos": len(kb["videos"]), "updated": kb["updated"],
                   "headline": (kb["synthesis"] or {}).get("headline", "")})
    with open(idx_path, "w") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
    return kb


# --------------------------------------------------------------------------
def git_publish(paths, message):
    def run(*cmd):
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    try:
        run("git", "config", "user.name", "github-actions[bot]")
        run("git", "config", "user.email", "github-actions[bot]@users.noreply.github.com")
        run("git", "add", *paths)
        if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
            return True
        run("git", "commit", "-m", message)
        run("git", "pull", "--rebase")
        run("git", "push")
        return True
    except Exception as e:
        print("git publish failed:", e)
        return False


def page_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def notify(title, body, click=None, priority="default"):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    headers = {"Title": title, "Priority": priority, "Markdown": "yes"}
    if click:
        headers["Click"] = click
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), headers=headers, timeout=30)
    except Exception as e:
        print("ntfy failed:", e)


def main():
    url = os.environ["VIDEO_URL"].strip()
    topic = (os.environ.get("TOPIC") or "General").strip()[:60] or "General"
    try:
        vid = video_id(url)
        title, channel = video_meta(vid)
        entry = analyze_video(vid, title, channel)
        kb = update_knowledge(topic, entry)
    except Exception as e:
        notify("Video analysis failed", f"{url}\n\n{e}", priority="high")
        raise
    git_publish(["docs/knowledge"], f"Add video insights to {topic}")
    base = page_url()
    click = f"{base}#k={kb['slug']}" if base else None
    first = entry["summary"].split(". ")[0].strip()
    notify("Insight ready", f"**{title}**\n\n{first}.\n\nSaved under **{kb['name']}** "
           f"({len(kb['videos'])} video(s) in this topic). Tap to open.", click)
    print(f"Saved '{title}' under topic '{kb['name']}'")


if __name__ == "__main__":
    main()
