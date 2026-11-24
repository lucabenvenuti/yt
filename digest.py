"""Daily YouTube digest: RSS -> Gemini (watches the video itself) -> HTML email + saved files.

No transcripts, no yt-dlp, no cookies, no YouTube API key.

  python digest.py                     # send today's digest now (prepares it first if needed)
  python digest.py prepare             # find + summarize, save digests/DATE.md and .html
  python digest.py send --at 08:00     # wait until 08:00, then send today's digest
  python digest.py --dry-run           # only list what would be done (no Gemini, no email)
"""
from __future__ import annotations

import html, json, os, re, smtplib, sys, time, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
DIGESTS = ROOT / "digests"
ARGS = sys.argv[1:]
DRY_RUN = "--dry-run" in ARGS

# Optional .env for local/Mac runs (KEY=VALUE per line). On GitHub, secrets are env vars.
if (ROOT / ".env").exists():
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"'))

LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "48"))  # state.json dedups, so overlap is safe
MAX_VIDEOS = int(os.getenv("MAX_VIDEOS", "20"))          # quota guard; extras wait for next run
LONG_MINUTES = int(os.getenv("LONG_MINUTES", "60"))      # longer videos are listed, not summarized
MAX_ATTEMPTS = 3                                         # runs per video before giving up
PAUSE_SECONDS = int(os.getenv("PAUSE_SECONDS", "60"))    # free tier tokens/minute
MODELS = [m for m in (os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                      os.getenv("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")) if m]
TZ = ZoneInfo(os.getenv("DIGEST_TZ", "Europe/Berlin"))
PROMPT = (
    "Summarize this video in ENGLISH (even if it is spoken in Italian) in about 2,000 characters, "
    "formatted in Markdown. First line: the main thesis in one sentence, with no heading or label. "
    "Then the key points as a bulleted list ('- '), each starting with a short **bold label**, "
    "including concrete numbers, names, places and prices. If the video gives recommendations, "
    "end with a line '**Recommendations:**' and a short bulleted list. No preamble, no headings."
)
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def opt(name: str) -> str | None:
    return ARGS[ARGS.index(name) + 1] if name in ARGS and ARGS.index(name) + 1 < len(ARGS) else None


def today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def at_today(hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.now(TZ).replace(hour=h, minute=m, second=0, microsecond=0)


def load_state() -> dict:
    s = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    s.setdefault("done", {}); s.setdefault("failed", {})
    return s


def save_state(s: dict) -> None:
    keep = (datetime.now(timezone.utc) - timedelta(days=60)).date().isoformat()
    s["done"] = {k: d for k, d in s["done"].items() if d >= keep}
    STATE_FILE.write_text(json.dumps(s, indent=1, sort_keys=True))


# ---------- discovery ----------
def http_get(url: str, tries: int = 3, headers: dict | None = None) -> bytes:
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise                                           # real answer (e.g. 404): don't retry
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def parse_feed(xml_bytes: bytes) -> list[dict]:
    return [{
        "id": e.findtext("yt:videoId", namespaces=NS),
        "title": e.findtext("a:title", namespaces=NS),
        "author": e.findtext("a:author/a:name", namespaces=NS),
        "published": datetime.fromisoformat(e.findtext("a:published", namespaces=NS)),
    } for e in ET.fromstring(xml_bytes).findall("a:entry", NS)]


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


def duration_seconds(vid: str) -> int | None:
    """Video length read from the public watch page. None if unknown."""
    try:
        page = http_get(f"https://www.youtube.com/watch?v={vid}", tries=2,
                        headers={"Cookie": "SOCS=CAI", "Accept-Language": "en-US,en"}).decode("utf-8", "ignore")
        m = re.search(r'"lengthSeconds":"(\d+)"', page)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def channel_videos(channel_id: str) -> list[dict]:
    # UULF = long-form uploads only: no Shorts, no livestreams. All 15 latest entries are used.
    try:
        return parse_feed(http_get(f"https://www.youtube.com/feeds/videos.xml?playlist_id=UULF{channel_id[2:]}"))
    except urllib.error.HTTPError as e:                     # missing playlist; network errors propagate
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
                        media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW, temperature=0.2),
                )
                text = (r.text or "").strip()
                if len(text) >= 300:
                    print(f"  done with {model}")
                    return text, None
                last = f"{model}: empty/short response"
                break                                       # try next model
            except errors.ClientError as e:                 # 4xx
                last = f"{model}: {e.code} {e.message}"
                if e.code == 429:                           # rate limit -> wait, retry
                    time.sleep(65)
                    continue
                if e.code in (400, 404):                    # unknown model / rejected -> try next model
                    break
                return None, last                           # private/removed/too long
            except errors.ServerError as e:                 # 5xx overloaded
                last = f"{model}: {e.code} {e.message}"
                time.sleep(30 * (attempt + 1))
            except Exception as e:                          # network, timeout
                last = f"{model}: {e}"
                time.sleep(30)
    return None, last


# ---------- rendering ----------
def fmt_duration(sec: int | None) -> str:
    if not sec:
        return "length unknown"
    h, m = divmod(round(sec / 60), 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"


def inline(s: str) -> str:
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    return re.sub(r"(https?://[^\s<)]+)", r'<a href="\1">\1</a>', s)


def md_to_html(md: str) -> str:
    """Small Markdown subset: paragraphs, (nested) bullets, **bold**, links, #headings."""
    out, levels = [], []
    for line in md.splitlines():
        if not line.strip():
            continue
        m = re.match(r"(\s*)(?:[-*•]|\d+\.)\s+(.*)", line)
        if m:
            ind = len(m.group(1).expandtabs(4))
            while levels and levels[-1] > ind:
                out.append("</ul>"); levels.pop()
            if not levels or levels[-1] < ind:
                out.append("<ul>"); levels.append(ind)
            out.append(f"<li>{inline(m.group(2))}</li>")
            continue
        while levels:
            out.append("</ul>"); levels.pop()
        h = re.match(r"#{1,6}\s+(.*)", line)
        out.append(f"<h4>{inline(h.group(1))}</h4>" if h else f"<p>{inline(line.strip())}</p>")
    return "\n".join(out + ["</ul>"] * len(levels))


CSS = """
body{margin:0;background:#f3f4f6;font:15px/1.55 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1f2937}
.wrap{max-width:720px;margin:0 auto;padding:24px 14px}
h1{font-size:26px;margin:0 0 2px}.sub{color:#6b7280;margin:0 0 18px}
.box{background:#fff;border-radius:12px;padding:16px 20px;margin-bottom:16px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.box h3{margin:0 0 8px;font-size:17px}.toc ol{margin:0;padding-left:22px}.toc li{margin:3px 0}
.toc a{color:#1f2937;text-decoration:none}.ch{color:#dc2626;font-weight:700;font-size:12px;text-transform:uppercase;letter-spacing:.05em}
.card h2{font-size:19px;line-height:1.3;margin:4px 0 4px}.card h2 a{color:#111827;text-decoration:none}
.meta{color:#6b7280;font-size:13px;margin-bottom:10px}.thumb{float:right;width:150px;margin:0 0 8px 14px;border-radius:8px}
.thesis{font-weight:600;font-size:16px}.card ul{padding-left:20px;margin:6px 0}.card li{margin:5px 0}
.muted,.muted a{color:#6b7280;font-size:13px}a{color:#2563eb}.clear{clear:both}
"""


def render(day: str, summaries: list, long: list, problems: list) -> tuple[str, str, str]:
    """Returns (subject, markdown, html)."""
    subject = f"YouTube digest {day} · {len(summaries)} summaries" + (f" · {len(long)} long videos" if long else "")

    md = [f"# YouTube digest {day}\n"]
    for v, s in summaries:
        md.append(f"## {v['author']} — {v['title']}\nhttps://youtu.be/{v['id']}  ·  "
                  f"{v['published'].astimezone(TZ):%d.%m.%Y %H:%M}  ·  {fmt_duration(v['seconds'])}\n\n{s}\n\n---\n")
    if not summaries:
        md.append("No new videos to summarize.\n")
    if long:
        md.append(f"## Longer than {LONG_MINUTES} minutes (not summarized)\n" + "\n".join(
            f"- {v['author']} — {v['title']} ({fmt_duration(v['seconds'])}) https://youtu.be/{v['id']}" for v in long) + "\n")
    if problems:
        md.append("### Problems\n" + "\n".join(f"- {p}" for p in problems) + "\n")
    text = "\n".join(md)

    e = html.escape
    parts = [f"<h1>📺 YouTube digest</h1><p class='sub'>{datetime.strptime(day, '%Y-%m-%d'):%A %d %B %Y} · "
             f"{len(summaries)} summaries{f' · {len(long)} long videos' if long else ''}</p>"]
    if len(summaries) > 1:
        parts.append("<div class='box toc'><h3>In this digest</h3><ol>" + "".join(
            f"<li><a href='#v{i}'><b>{e(v['author'])}</b> — {e(v['title'])}</a></li>"
            for i, (v, _) in enumerate(summaries)) + "</ol></div>")
    for i, (v, s) in enumerate(summaries):
        url = f"https://youtu.be/{v['id']}"
        body = md_to_html(s)
        if body.startswith("<p>"):
            body = "<p class='thesis'>" + body[3:]
        meta = f"{v['published'].astimezone(TZ):%d.%m.%Y %H:%M} · {fmt_duration(v['seconds'])}"
        parts.append(
            f"<div class='box card' id='v{i}'><a href='{url}'><img class='thumb' alt='' "
            f"src='https://i.ytimg.com/vi/{v['id']}/mqdefault.jpg'></a>"
            f"<div class='ch'>{e(v['author'])}</div><h2><a href='{url}'>{e(v['title'])}</a></h2>"
            f"<div class='meta'>{meta} · <a href='{url}'>Watch ▶</a></div>{body}<div class='clear'></div></div>")
    if not summaries:
        parts.append("<div class='box'>No new videos to summarize.</div>")
    if long:
        parts.append(f"<div class='box'><h3>⏱ Longer than {LONG_MINUTES} minutes — not summarized</h3><ul>" + "".join(
            f"<li><b>{e(v['author'])}</b> — <a href='https://youtu.be/{v['id']}'>{e(v['title'])}</a> "
            f"<span class='muted'>({fmt_duration(v['seconds'])})</span></li>" for v in long) + "</ul></div>")
    if problems:
        parts.append("<div class='box muted'><h3>Problems</h3>" + md_to_html("\n".join(f"- {p}" for p in problems)) + "</div>")
    page = (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            f"<title>{e(subject)}</title><style>{CSS}</style></head><body><div class='wrap'>{''.join(parts)}</div></body></html>")
    return subject, text, page


# ---------- steps ----------
def prepare(state: dict) -> int:
    day = today()
    if not DRY_RUN and state.get("prepared", {}).get("date") == day:
        print(f"Digest for {day} already prepared")
        return 0
    if (nb := opt("--not-before")) and datetime.now(TZ) < at_today(nb):
        print(f"Before {nb} local time (daylight-saving twin run); skipping")
        return 0

    done, failed = state["done"], state["failed"]
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=LOOKBACK_HOURS)
    channels = read_channels()
    try:  # preflight: fail fast with a clear message if YouTube is unreachable
        urllib.request.urlopen(urllib.request.Request(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={channels[0]}", headers=UA), timeout=15).close()
    except urllib.error.HTTPError:
        pass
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
    if len(problems) == len(channels):
        print("\n".join(problems))
        return 1                                            # job fails -> GitHub notifies you

    long, short = [], []
    for v in sorted(found.values(), key=lambda v: v["published"]):
        v["seconds"] = duration_seconds(v["id"])
        (long if v["seconds"] and v["seconds"] > LONG_MINUTES * 60 else short).append(v)
    if len(short) > MAX_VIDEOS:
        problems.append(f"{len(short) - MAX_VIDEOS} videos postponed to next run (MAX_VIDEOS={MAX_VIDEOS})")
        short = short[:MAX_VIDEOS]
    if DRY_RUN:
        for v in short + long:
            tag = "LONG " if v in long else ""
            print(f"  {tag}{v['published'].astimezone(TZ):%d.%m %H:%M}  {fmt_duration(v['seconds']):>14}  "
                  f"{v['author']} — {v['title']}  https://youtu.be/{v['id']}")
        return 0

    from google import genai
    from google.genai import types
    client = genai.Client(http_options=types.HttpOptions(timeout=600_000))  # ms; reads GEMINI_API_KEY

    summaries = []
    for i, v in enumerate(short):
        if i:
            time.sleep(PAUSE_SECONDS)
        print(f"Summarizing {v['id']} {v['title']}")
        summary, err = summarize(client, v["id"])
        if summary:
            summaries.append((v, summary))
            done[v["id"]] = now.date().isoformat()
            failed.pop(v["id"], None)
        elif err and ": 400 " in err:                      # Gemini rejects this video: retrying won't help
            done[v["id"]] = now.date().isoformat()
            failed.pop(v["id"], None)
            problems.append(f"Gemini can't process: {v['author']} — {v['title']} https://youtu.be/{v['id']} "
                            f"({fmt_duration(v['seconds'])}; {err})")
        else:
            failed[v["id"]] = failed.get(v["id"], 0) + 1
            tail = "giving up" if failed[v["id"]] >= MAX_ATTEMPTS else "will retry next run"
            problems.append(f"Not summarized: {v['author']} — {v['title']} https://youtu.be/{v['id']} ({err}; {tail})")
    for v in long:
        done[v["id"]] = now.date().isoformat()              # listed once, never summarized

    subject, text, page = render(day, summaries, long, problems)
    DIGESTS.mkdir(exist_ok=True)
    (DIGESTS / f"{day}.md").write_text(text)
    (DIGESTS / f"{day}.html").write_text(page)
    state["prepared"] = {"date": day, "subject": subject}
    save_state(state)
    print(f"Prepared digests/{day}.html ({len(summaries)} summaries, {len(long)} long)")
    return 0


def send_email(subject: str, text: str, page: str) -> None:
    user = os.environ["GMAIL_USER"].strip()
    if "@" not in user:
        user += "@gmail.com"                                # accept "lucabenvenuti" too
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, f"YouTube digest <{user}>", os.getenv("MAIL_TO", user)
    msg.set_content(text)
    msg.add_alternative(page, subtype="html")
    for attempt in range(3):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
                smtp.login(user, os.environ["GMAIL_APP_PASSWORD"].replace(" ", ""))
                smtp.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError:
            raise
        except Exception as e:
            if attempt == 2:
                raise
            print(f"SMTP error ({e}); retrying")
            time.sleep(30)


def send(state: dict) -> int:
    day, at = today(), opt("--at")
    if at:
        if state.get("sent") == day:
            print(f"Digest for {day} already sent")
            return 0
        if datetime.now(TZ) < at_today(at) - timedelta(hours=1):
            print(f"More than 1 h before {at} (daylight-saving twin run); skipping")
            return 0
    if state.get("prepared", {}).get("date") != day or not (DIGESTS / f"{day}.html").exists():
        print("Today's digest is not prepared yet; preparing now")
        if rc := prepare(state):
            return rc
    if at and (wait := (at_today(at) - datetime.now(TZ)).total_seconds()) > 0:
        print(f"Waiting {wait / 60:.0f} min to send at exactly {at}")
        time.sleep(wait)
    send_email(state["prepared"]["subject"], (DIGESTS / f"{day}.md").read_text(), (DIGESTS / f"{day}.html").read_text())
    state["sent"] = day
    save_state(state)
    print(f"Sent to {os.getenv('MAIL_TO', os.environ['GMAIL_USER'])} at {datetime.now(TZ):%H:%M:%S}")
    return 0


if __name__ == "__main__":
    mode = next((a for a in ARGS if a in ("prepare", "send", "all")), "all")
    st = load_state()
    sys.exit(prepare(st) if mode == "prepare" or DRY_RUN else send(st))
