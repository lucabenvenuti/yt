"""Daily YouTube digest: RSS -> Gemini (watches the video itself) -> email + Markdown.

No transcripts, no yt-dlp, no cookies, no YouTube API key.
Usage:  python digest.py            # full run
        python digest.py --dry-run  # only list the videos that would be summarized
"""
from __future__ import annotations

import json, os, smtplib, sys, time, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
DRY_RUN = "--dry-run" in sys.argv

# Optional .env for local/Mac runs (KEY=VALUE per line). On GitHub, secrets are env vars.
if (ROOT / ".env").exists():
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"'))

LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "48"))  # state.json dedups, so overlap is safe
MAX_VIDEOS = int(os.getenv("MAX_VIDEOS", "20"))          # quota guard; extras wait for next run
MAX_ATTEMPTS = 3                                         # runs per video before giving up
PAUSE_SECONDS = int(os.getenv("PAUSE_SECONDS", "60"))    # free tier tokens/minute
MODELS = [m for m in (os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
                      os.getenv("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash-lite")) if m]
TZ = ZoneInfo(os.getenv("DIGEST_TZ", "Europe/Berlin"))
PROMPT = (
    "Summarize this video in ENGLISH (even if it is spoken in Italian) in about 2,000 "
    "characters. First line: the main thesis in one sentence. Then the key points, "
    "including concrete numbers, names and recommendations. Plain text, no preamble."
)
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
UA = {"User-Agent": "Mozilla/5.0 (yt-digest)"}


# ---------- discovery ----------
def http_get(url: str, tries: int = 3) -> bytes:
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return r.read()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def parse_feed(xml_bytes: bytes) -> list[dict]:
    out = []
    for e in ET.fromstring(xml_bytes).findall("a:entry", NS):
        out.append({
            "id": e.findtext("yt:videoId", namespaces=NS),
            "title": e.findtext("a:title", namespaces=NS),
            "author": e.findtext("a:author/a:name", namespaces=NS),
            "published": datetime.fromisoformat(e.findtext("a:published", namespaces=NS)),
        })
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def is_short(vid: str) -> bool:
    """/shorts/<id> answers 200 for Shorts and redirects for normal videos."""
    try:
        req = urllib.request.Request(f"https://www.youtube.com/shorts/{vid}", headers=UA, method="HEAD")
        return urllib.request.build_opener(_NoRedirect).open(req, timeout=15).status == 200
    except Exception:
        return False


def channel_videos(channel_id: str) -> list[dict]:
    # UULF = long-form uploads only: no Shorts, no livestreams. All 15 latest entries are used.
    try:
        return parse_feed(http_get(f"https://www.youtube.com/feeds/videos.xml?playlist_id=UULF{channel_id[2:]}"))
    except urllib.error.HTTPError as e:  # e.g. 404 for this playlist; network errors propagate
        print(f"  UULF feed failed for {channel_id} ({e}); using full channel feed")
    videos = parse_feed(http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"))
    return [v for v in videos if not is_short(v["id"])]


def read_channels() -> list[str]:
    ids = []
    for line in (ROOT / "channels.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip().rstrip("/")
        if line:
            ids.append(line.split("/")[-1])
    return ids


# ---------- summarization ----------
def summarize(client, vid: str) -> tuple[str | None, str | None]:
    """Returns (summary, error). Never raises."""
    from google.genai import errors, types

    last = "unknown error"
    for model in MODELS:
        for attempt in range(3):
            try:
                r = client.models.generate_content(
                    model=model,
                    contents=types.Content(parts=[
                        types.Part(file_data=types.FileData(file_uri=f"https://www.youtube.com/watch?v={vid}")),
                        types.Part(text=PROMPT),
                    ]),
                    config=types.GenerateContentConfig(
                        media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
                        temperature=0.2,
                    ),
                )
                text = (r.text or "").strip()
                if len(text) >= 300:
                    return text, None
                last = f"{model}: empty/short response"
                break                                   # try next model
            except errors.ClientError as e:             # 4xx
                last = f"{model}: {e.code} {e.message}"
                if e.code == 429:                       # rate limit -> wait, retry
                    time.sleep(65)
                    continue
                if e.code == 404:                       # model name retired -> next model
                    break
                return None, last                       # private/removed/age-restricted
            except errors.ServerError as e:             # 5xx overloaded
                last = f"{model}: {e.code} {e.message}"
                time.sleep(30 * (attempt + 1))
            except Exception as e:                      # network, timeout
                last = f"{model}: {e}"
                time.sleep(30)
    return None, last


# ---------- delivery ----------
def send_email(subject: str, body: str) -> None:
    user = os.environ["GMAIL_USER"].strip()
    if "@" not in user:
        user += "@gmail.com"  # accept "lucabenvenuti" as well as the full address
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, os.getenv("MAIL_TO", user)
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(user, os.environ["GMAIL_APP_PASSWORD"].replace(" ", ""))
        smtp.send_message(msg)


def main() -> int:
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"done": {}, "failed": {}}
    done, failed = state["done"], state["failed"]
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=LOOKBACK_HOURS)

    channels = read_channels()
    try:  # preflight: fail fast with a clear message if YouTube is unreachable
        urllib.request.urlopen(urllib.request.Request("https://www.youtube.com/feeds/videos.xml?channel_id="
                                                      + channels[0], headers=UA), timeout=15).close()
    except urllib.error.HTTPError:
        pass  # server answered, so it is reachable
    except Exception as e:
        print(f"Cannot reach youtube.com ({e}). Check /etc/hosts, VPN, proxy or content blockers.")
        return 1
    found, problems = {}, []
    for ch in channels:
        try:
            for v in channel_videos(ch):
                if v["published"] >= cutoff and v["id"] not in done and failed.get(v["id"], 0) < MAX_ATTEMPTS:
                    found[v["id"]] = v
        except Exception as e:
            problems.append(f"Feed failed for channel {ch}: {e}")
    print(f"{len(channels)} channels, {len(found)} new videos, {len(problems)} feed errors")
    if channels and len(problems) == len(channels):
        print("\n".join(problems))
        return 1                                        # job fails -> GitHub notifies you

    videos = sorted(found.values(), key=lambda v: v["published"])
    if len(videos) > MAX_VIDEOS:
        problems.append(f"{len(videos) - MAX_VIDEOS} videos postponed to next run (MAX_VIDEOS={MAX_VIDEOS})")
        videos = videos[:MAX_VIDEOS]
    if DRY_RUN:
        for v in videos:
            print(f"  {v['published'].astimezone(TZ):%d.%m %H:%M}  {v['author']} — {v['title']}  https://youtu.be/{v['id']}")
        return 0

    from google import genai
    from google.genai import types
    client = genai.Client(http_options=types.HttpOptions(timeout=600_000))  # ms; reads GEMINI_API_KEY

    sections = []
    for i, v in enumerate(videos):
        if i:
            time.sleep(PAUSE_SECONDS)
        print(f"Summarizing {v['id']} {v['title']}")
        summary, err = summarize(client, v["id"])
        head = f"## {v['author']} — {v['title']}\nhttps://youtu.be/{v['id']}  ·  {v['published'].astimezone(TZ):%d.%m.%Y %H:%M}"
        if summary:
            sections.append(f"{head}\n\n{summary}\n")
            done[v["id"]] = now.date().isoformat()
            failed.pop(v["id"], None)
        else:
            failed[v["id"]] = failed.get(v["id"], 0) + 1
            tail = "giving up" if failed[v["id"]] >= MAX_ATTEMPTS else "will retry next run"
            problems.append(f"Not summarized: {v['author']} — {v['title']} https://youtu.be/{v['id']} ({err}; {tail})")

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    body = f"# YouTube digest {today}\n\n"
    body += "\n---\n\n".join(sections) if sections else "No new videos.\n"
    if problems:
        body += "\n---\n\n### Problems\n" + "\n".join(f"- {p}" for p in problems) + "\n"

    if sections:
        (ROOT / "digests").mkdir(exist_ok=True)
        (ROOT / "digests" / f"{today}.md").write_text(body)
    send_email(f"YouTube digest {today} ({len(sections)} videos)", body)

    # Save state only after the email went out: if sending fails, next run redoes the work.
    keep = (now - timedelta(days=60)).date().isoformat()
    state["done"] = {k: d for k, d in done.items() if d >= keep}
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
