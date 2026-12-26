"""Daily YouTube digest: RSS -> Gemini (watches the video itself) -> HTML email + saved files.

No transcripts, no yt-dlp, no cookies. Video lengths come from the YouTube Data API (same Google key).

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

def setting(name: str, default, cast=int):
    """Number from a secret/env var. Empty or invalid -> default. Accepts "8,0" for 8.0 and
    "1.000" / "1,000" / "1 000" for 1000 (whole numbers ignore separators)."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        if cast is int:
            if re.fullmatch(r"\d+[.,]0", raw):             # "45.0" / "45,0" -> 45
                raw = raw[:-2]
            digits = re.sub(r"[ .,']", "", raw)             # "1.000" / "1,000" / "1 000" -> 1000
            return int(digits)
        return float(raw.replace(",", "."))
    except ValueError:
        print(f"Setting {name}={raw!r} is not a number; using {default}")
        return default


LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "48"))  # state.json dedups, so overlap is safe
MAX_VIDEOS = int(os.getenv("MAX_VIDEOS", "20"))          # quota guard; extras wait for next run
LONG_MINUTES = setting("MAXIMUM_YOUTUBE_VIDEO_LENGTH", 45)          # minutes; longer videos are only listed
SUMMARY_CHARS = setting("CHARACTERS_PER_SUMMARY", 2000)           # circa, per 20 minutes of video
SUMMARY_MINUTES = 20                                     # SUMMARY_CHARS is the target for this many minutes
SUMMARY_MIN, SUMMARY_MAX = 400, 4500                     # bounds of the target, in characters
# Low-priority channels: only videos whose title matches KEEP are used, and they always go
# to the end of the queue (also when postponed), so a quota shortage cuts them first.
LOW_PRIORITY = {"UCWOA1ZGywLbqmigxE4Qlvuw": "Netflix"}
LOW_PRIORITY_KEEP = re.compile(r"trailer|teaser|first look|clips?\b|sneak peeks?", re.I)
LOW_PRIORITY_DROP = re.compile(r"recap", re.I)
MAX_ATTEMPTS = 3                                         # runs per video before giving up
NEXT_RUN_HOURS = 26                                      # next daily run is ~24 h later (+2 h margin)
PAUSE_SECONDS = int(os.getenv("PAUSE_SECONDS", "60"))    # free tier tokens/minute
# Up to four models, tried in order: main, backup 1, backup 2, backup 3. Names come from the secrets
# GEMINI_MODEL, GEMINI_FALLBACK_MODEL, GEMINI_FALLBACK_MODEL_2 and GEMINI_FALLBACK_MODEL_3; a missing
# or empty secret uses the default here (no default for backups 2 and 3). Duplicates are tried once.
MODELS = list(dict.fromkeys(m.strip() for m in (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite",
                                                 os.getenv("GEMINI_FALLBACK_MODEL") or "gemini-3.1-flash-lite",
                                                 os.getenv("GEMINI_FALLBACK_MODEL_2") or "",
                                                 os.getenv("GEMINI_FALLBACK_MODEL_3") or "") if m.strip()))
ROLE = lambda m: ("main", "backup 1", "backup 2", "backup 3")[MODELS.index(m)] if m in MODELS[:4] else "backup"
TZ = ZoneInfo(os.getenv("DIGEST_TZ", "Europe/Berlin"))
def target_chars(seconds: int | None) -> int:
    """Summary length scales with the video: SUMMARY_CHARS per SUMMARY_MINUTES, rounded to 100,
    kept between SUMMARY_MIN and SUMMARY_MAX. Unknown length -> SUMMARY_CHARS."""
    if not seconds:
        return SUMMARY_CHARS
    t = round(SUMMARY_CHARS * seconds / 60 / SUMMARY_MINUTES / 100) * 100
    return max(SUMMARY_MIN, min(SUMMARY_MAX, t))


PROMPT = lambda chars: (
    f"Summarize this video in ENGLISH (even if it is spoken in Italian) in about {chars:,} characters, "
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
    """GET with retries for temporary problems: network errors, 429 and 5xx (e.g. 503).
    Other HTTP errors (404 etc.) are real answers and are raised at once."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if (e.code != 429 and e.code < 500) or i == tries - 1:
                raise
            time.sleep(10 * (i + 1))                        # 10 s, then 20 s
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


def iso_seconds(d: str) -> int:
    """ISO 8601 duration (e.g. PT1H2M3S, P1DT2H) -> seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", d or "")
    if not m:
        return 0
    days, h, mi, sec = (int(x or 0) for x in m.groups())
    return ((days * 24 + h) * 60 + mi) * 60 + sec


def durations(ids: list[str]) -> tuple[dict[str, int], str | None]:
    """Video lengths via the official YouTube Data API (free; 1 quota unit per 50 videos).
    Returns ({id: seconds}, error). Uses YOUTUBE_API_KEY, else GEMINI_API_KEY."""
    key = os.getenv("YOUTUBE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if not key or not ids:
        return {}, None if ids else None
    out = {}
    for i in range(0, len(ids), 50):
        url = ("https://www.googleapis.com/youtube/v3/videos?part=contentDetails&id="
               + ",".join(ids[i:i + 50]) + f"&key={key}")
        try:
            data = json.loads(http_get(url))
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read())["error"]["message"]
            except Exception:
                msg = str(e)
            return out, f"YouTube Data API {e.code}: {msg}"
        except Exception as e:
            return out, f"YouTube Data API: {e}"
        for item in data.get("items", []):
            out[item["id"]] = iso_seconds(item["contentDetails"].get("duration", ""))
    return out, None


def api_videos(channel_id: str) -> list[dict] | None:
    """Latest long-form uploads via the official YouTube Data API (1 quota unit per channel).
    YouTube often answers the RSS feeds with 503 when called from GitHub's servers; the API is not
    affected. Returns None if the API can't be used for this channel, so the caller falls back to RSS."""
    key = os.getenv("YOUTUBE_API_KEY")
    if not key:
        return None
    url = ("https://www.googleapis.com/youtube/v3/playlistItems?part=snippet,contentDetails&maxResults=15"
           f"&playlistId=UULF{channel_id[2:]}&key={key}")
    try:
        data = json.loads(http_get(url, tries=2))
    except Exception as e:                                  # message never contains the URL/key
        print(f"  API failed for {channel_id} ({e}); using RSS")
        return None
    out = []
    for it in data.get("items", []):
        c, sn = it.get("contentDetails", {}), it.get("snippet", {})
        if not c.get("videoId") or not c.get("videoPublishedAt"):
            continue                                        # private or deleted video
        out.append({"id": c["videoId"], "title": sn.get("title", ""),
                    "author": sn.get("videoOwnerChannelTitle") or sn.get("channelTitle", ""),
                    "published": datetime.fromisoformat(c["videoPublishedAt"].replace("Z", "+00:00"))})
    return out


def channel_videos(channel_id: str) -> list[dict]:
    # UULF = long-form uploads only: no Shorts, no livestreams. API first, RSS as backup.
    vids = api_videos(channel_id)
    if vids is not None:
        return vids
    try:
        return parse_feed(http_get(f"https://www.youtube.com/feeds/videos.xml?playlist_id=UULF{channel_id[2:]}"))
    except urllib.error.HTTPError as e:
        if e.code not in (400, 404):                        # YouTube overloaded (5xx): don't hammer it further
            raise
        print(f"  UULF feed missing for {channel_id} ({e}); using full channel feed")
    videos = parse_feed(http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"))
    return [v for v in videos if not is_short(v["id"])]


def channel_names() -> dict[str, str]:
    """{channel id: name} from the '# Name' comments in channels.txt, for readable problems."""
    out = {}
    for line in (ROOT / "channels.txt").read_text().splitlines():
        url, _, name = line.partition("#")
        url = url.strip().rstrip("/")
        if url and name.strip():
            out[url.split("/")[-1]] = name.strip()
    return out


def read_channels() -> list[str]:
    ids = []
    for line in (ROOT / "channels.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip().rstrip("/")
        if line:
            ids.append(line.split("/")[-1])
    return ids


# ---------- summarization ----------
EXHAUSTED: set[str] = set()                                 # models whose daily quota ran out this run
# Thinking level for every model except the last one (the safety net keeps its own default). If a model
# rejects the setting, the request is repeated without it and the model keeps its default for the run.
THINKING = (os.getenv("GEMINI_THINKING") or "high").strip().upper()
NO_THINKING: set[str] = set()                               # models that rejected the thinking setting
THOUGHTS: dict[str, int] = {}                               # thinking tokens used per model this run
FAILURES: dict[tuple[str, str], int] = {}                   # (model, reason) -> failed attempts this run
MODEL_ATTEMPTS = max(1, int(os.getenv("GEMINI_ATTEMPTS") or "2"))   # failures per model before the next one
THINKERS = MODELS[:-1] if len(MODELS) > 1 else MODELS       # models that get the thinking level


def failed_attempt(model: str, reason: str, vid: str) -> str:
    """Logs one failed Gemini attempt; returns the short reason used in 'Problems'."""
    reason = " ".join(str(reason).split())[:140]
    FAILURES[(model, reason)] = FAILURES.get((model, reason), 0) + 1
    print(f"  {ROLE(model)} model failed for {vid}: {reason}")
    return reason


def thinking_for(model: str) -> str | None:
    return THINKING if model in THINKERS and model not in NO_THINKING else None


def ktok(n: float) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(round(n))


def thinking_note(model: str, n: int = 1) -> str:
    """e.g. 'thinking high, ~2.3k thinking tokens per video' for the line at the bottom of an issue."""
    if model in THINKERS and model in NO_THINKING:
        level = f"thinking {THINKING.lower()} not supported, model default"
    elif thinking_for(model):
        level = f"thinking {THINKING.lower()}"
    else:
        level = "thinking: model default"
    t = THOUGHTS.get(model, 0)
    used = "no thinking tokens" if not t else f"~{ktok(t / max(n, 1))} thinking tokens" + (" per video" if n > 1 else "")
    return f"{level}, {used}"


def generate(client, model: str, contents, **cfg):
    """generate_content with the thinking level applied to main and backup 1."""
    from google.genai import errors, types
    level = thinking_for(model)
    try:
        conf = types.GenerateContentConfig(**cfg, **({"thinking_config": types.ThinkingConfig(thinking_level=level)}
                                                     if level else {}))
    except Exception:                                       # library too old for thinking levels
        NO_THINKING.add(model)
        level, conf = None, types.GenerateContentConfig(**cfg)
    try:
        r = client.models.generate_content(model=model, contents=contents, config=conf)
    except errors.ClientError as e:
        if not (level and e.code == 400):
            raise
        r = client.models.generate_content(model=model, contents=contents, config=types.GenerateContentConfig(**cfg))
        NO_THINKING.add(model)                              # worked without it: the setting was the problem
        print(f"  {ROLE(model)} model rejected thinking level {level}; using its default")
    THOUGHTS[model] = THOUGHTS.get(model, 0) + (getattr(r.usage_metadata, "thoughts_token_count", 0) or 0)
    return r

def summarize(client, vid: str, chars: int = 0) -> tuple[str | None, str | None, str | None]:
    """Returns (summary, error, model used). Never raises. chars = target length (0 = default)."""
    chars = chars or SUMMARY_CHARS
    from google.genai import errors, types

    last = "daily Gemini quota used up" if all(m in EXHAUSTED for m in MODELS) else "unknown error"
    for model in MODELS:
        if model in EXHAUSTED:
            continue
        for attempt in range(MODEL_ATTEMPTS):
            final = attempt == MODEL_ATTEMPTS - 1           # no waiting before moving to the next model
            try:
                before = THOUGHTS.get(model, 0)
                r = generate(client, model, types.Content(parts=[
                        types.Part(file_data=types.FileData(file_uri=f"https://www.youtube.com/watch?v={vid}")),
                        types.Part(text=PROMPT(chars)),
                    ]), media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW, temperature=0.2)
                text = (r.text or "").strip()
                if len(text) >= min(300, chars // 3):             # shorter = failed answer
                    print(f"  done with {ROLE(model)} model ({ktok(THOUGHTS.get(model, 0) - before)} thinking tokens)")
                    return text, None, model
                last = f"{model}: empty/short response"
                failed_attempt(model, "empty or too short response", vid)
                break                                       # try next model
            except errors.ClientError as e:                 # 4xx
                last = f"{model}: {e.code} {e.message}"
                failed_attempt(model, f"{e.code} {e.message}", vid)
                if e.code == 429:
                    if "day" in str(e.message).lower():     # daily quota used up -> skip model for this run
                        EXHAUSTED.add(model)
                        break
                    if not final:
                        time.sleep(65)                      # per-minute limit -> wait, retry
                    continue
                if e.code in (400, 404):                    # unknown model / rejected -> try next model
                    break
                return None, last, None                     # private/removed/too long
            except errors.ServerError as e:                 # 5xx overloaded
                last = f"{model}: {e.code} {e.message}"
                failed_attempt(model, f"{e.code} {e.message}", vid)
                if not final:
                    time.sleep(30)
            except Exception as e:                          # network, timeout
                last = f"{model}: {e}"
                failed_attempt(model, f"{type(e).__name__}: {e}" if str(e) else type(e).__name__, vid)
                if not final:
                    time.sleep(30)
    return None, last, None


# ---------- rendering ----------
def fmt_duration(sec: int | None) -> str:
    if not sec:
        return "length unknown"
    h, m = divmod(round(sec / 60), 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"


# Inline styles: email apps (Gmail, iCloud, Outlook) often ignore <style> blocks.
ST = {
    "body": "margin:0;padding:0;background:#f3f4f6;",
    "wrap": "max-width:700px;margin:0 auto;padding:20px 12px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:15px;line-height:1.55;color:#1f2937;",
    "h1": "font-size:26px;margin:0 0 2px;color:#111827;",
    "sub": "color:#6b7280;margin:0 0 18px;font-size:14px;",
    "box": "background:#ffffff;border-radius:12px;padding:16px 20px;margin:0 0 16px;border:1px solid #e5e7eb;",
    "h3": "margin:0 0 8px;font-size:17px;color:#111827;",
    "ch": "color:#dc2626;font-weight:700;font-size:12px;text-transform:uppercase;letter-spacing:.05em;",
    "h2": "font-size:19px;line-height:1.3;margin:4px 0;",
    "h2a": "color:#111827;text-decoration:none;",
    "meta": "color:#6b7280;font-size:13px;margin:0 0 10px;",
    "thumb": "float:right;width:150px;max-width:40%;margin:0 0 8px 14px;border-radius:8px;border:0;",
    "thesis": "font-weight:600;font-size:16px;margin:0 0 8px;color:#111827;",
    "p": "margin:0 0 8px;",
    "ul": "padding-left:20px;margin:6px 0 8px;",
    "li": "margin:0 0 5px;",
    "a": "color:#2563eb;",
    "muted": "color:#6b7280;font-size:13px;",
    "toca": "color:#1f2937;text-decoration:none;",
}


def inline(s: str) -> str:
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])", r"<i>\1</i>", s)
    return re.sub(r"(https?://[^\s<)]+)", rf'<a style="{ST["a"]}" href="\1">\1</a>', s)


def md_to_html(md: str) -> str:
    """Markdown subset -> HTML with inline styles: paragraphs, (nested) bullets, bold, italic, links, headings."""
    out, levels = [], []
    for line in md.splitlines():
        if not line.strip() or re.fullmatch(r"\s*([-*_])\1{2,}\s*", line):
            continue
        m = re.match(r"(\s*)(?:[-*•+]|\d+[.)])\s+(.*)", line)
        if m:
            ind = len(m.group(1).expandtabs(4))
            while levels and levels[-1] > ind:
                out.append("</ul>"); levels.pop()
            if not levels or levels[-1] < ind:
                out.append(f'<ul style="{ST["ul"]}">'); levels.append(ind)
            out.append(f'<li style="{ST["li"]}">{inline(m.group(2))}</li>')
            continue
        while levels:
            out.append("</ul>"); levels.pop()
        h = re.match(r"#{1,6}\s+(.*)", line)
        out.append(f'<p style="{ST["p"]}"><b>{inline(h.group(1))}</b></p>' if h
                   else f'<p style="{ST["p"]}">{inline(line.strip())}</p>')
    return "\n".join(out + ["</ul>"] * len(levels))


def md_to_text(md: str) -> str:
    """Plain-text fallback without Markdown symbols."""
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", md)
    t = re.sub(r"^#{1,6}\s+", "", t, flags=re.M)
    return re.sub(r"^(\s*)[*+]\s+", r"\1• ", re.sub(r"^(\s*)-\s+", r"\1• ", t, flags=re.M), flags=re.M)


def render(day: str, summaries: list, long: list, problems: list, dropped: list = (),
           used: dict | None = None) -> tuple[str, str, str, str]:
    """Returns (subject, markdown file, plain-text email part, html)."""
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
    if dropped:
        md.append("## Skipped for good (not summarized today, too old for tomorrow)\n" + "\n".join(
            f"- {v['author']} — {v['title']} ({fmt_duration(v['seconds'])}) https://youtu.be/{v['id']}" for v in dropped) + "\n")
    if problems:
        md.append("### Problems\n" + "\n".join(f"- {p}" for p in problems) + "\n")
    # e.g. "Models: 12/13 videos with gemini-3.5-flash-lite · 1/13 with gemini-3.1-flash-lite"
    models_line = ("Models: " + " · ".join(f"{n}/{len(summaries)} videos with {m} ({thinking_note(m, n)})"
                                            for m, n in sorted((used or {}).items(), key=lambda x: -x[1]))
                   if summaries and used else "")
    if models_line:
        md.append(f"_{models_line}_\n")
    text = "\n".join(md)

    e = lambda x: html.escape(x or "")
    box = lambda inner, extra="": f'<div style="{ST["box"]}{extra}">{inner}</div>'
    parts = [f'<h1 style="{ST["h1"]}">📺 YouTube digest</h1><p style="{ST["sub"]}">'
             f"{datetime.strptime(day, '%Y-%m-%d'):%A %d %B %Y} · {len(summaries)} summaries"
             f"{f' · {len(long)} long videos' if long else ''}</p>"]
    if len(summaries) > 1:
        parts.append(box(f'<h3 style="{ST["h3"]}">In this digest</h3><ol style="{ST["ul"]}">' + "".join(
            f'<li style="{ST["li"]}"><a style="{ST["toca"]}" href="https://youtu.be/{v["id"]}"><b>{e(v["author"])}</b> — {e(v["title"])}</a></li>'
            for v, _ in summaries) + "</ol>"))
    for v, s in summaries:
        url = f"https://youtu.be/{v['id']}"
        body = md_to_html(s)
        body = re.sub(r'^<p style="[^"]*">', f'<p style="{ST["thesis"]}">', body, count=1)
        meta = f"{v['published'].astimezone(TZ):%d.%m.%Y %H:%M} · {fmt_duration(v['seconds'])}"
        parts.append(box(
            f'<a href="{url}"><img style="{ST["thumb"]}" width="150" alt="" src="https://i.ytimg.com/vi/{v["id"]}/mqdefault.jpg"></a>'
            f'<div style="{ST["ch"]}">{e(v["author"])}</div>'
            f'<h2 style="{ST["h2"]}"><a style="{ST["h2a"]}" href="{url}">{e(v["title"])}</a></h2>'
            f'<div style="{ST["meta"]}">{meta} · <a style="{ST["a"]}" href="{url}">Watch ▶</a></div>'
            f'{body}<div style="clear:both"></div>'))
    if not summaries:
        parts.append(box("No new videos to summarize."))
    if long:
        parts.append(box(f'<h3 style="{ST["h3"]}">⏱ Longer than {LONG_MINUTES} minutes — not summarized</h3><ul style="{ST["ul"]}">' + "".join(
            f'<li style="{ST["li"]}"><b>{e(v["author"])}</b> — <a style="{ST["a"]}" href="https://youtu.be/{v["id"]}">{e(v["title"])}</a> '
            f'<span style="{ST["muted"]}">({fmt_duration(v["seconds"])})</span></li>' for v in long) + "</ul>"))
    if dropped:
        parts.append(box(f'<h3 style="{ST["h3"]}">⏭ Skipped for good</h3>'
                         f'<p style="{ST["muted"]}">Not summarized today (daily limit reached or Gemini unavailable) '
                         f'and too old to wait for tomorrow:</p><ul style="{ST["ul"]}">' + "".join(
            f'<li style="{ST["li"]}"><b>{e(v["author"])}</b> — <a style="{ST["a"]}" href="https://youtu.be/{v["id"]}">{e(v["title"])}</a> '
            f'<span style="{ST["muted"]}">({fmt_duration(v["seconds"])})</span></li>' for v in dropped) + "</ul>"))
    if problems:
        parts.append(box(f'<h3 style="{ST["h3"]}">Problems</h3><div style="{ST["muted"]}">'
                         + md_to_html("\n".join(f"- {p}" for p in problems)) + "</div>"))
    if models_line:
        parts.append(f'<p style="{ST["muted"]}text-align:center;margin:4px 0 0;">{e(models_line)}</p>')
    page = (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(subject)}</title></head><body style="{ST["body"]}"><div style="{ST["wrap"]}">{"".join(parts)}</div></body></html>')
    return subject, text, md_to_text(text), page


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
    try:  # preflight (RSS only): fail fast with a clear message if YouTube is unreachable
        if os.getenv("YOUTUBE_API_KEY"):
            raise urllib.error.HTTPError("", 200, "API used, RSS only as backup", {}, None)
        urllib.request.urlopen(urllib.request.Request(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={channels[0]}", headers=UA), timeout=15).close()
    except urllib.error.HTTPError:
        pass
    except Exception as e:
        print(f"Cannot reach youtube.com ({e}). Check /etc/hosts, VPN, proxy or content blockers.")
        return 1

    found, problems, errors = {}, [], {}
    names = channel_names()

    def scan(ch: str) -> None:
        for v in channel_videos(ch):
            v["low"] = ch in LOW_PRIORITY
            if v["low"] and (not LOW_PRIORITY_KEEP.search(v["title"]) or LOW_PRIORITY_DROP.search(v["title"])):
                continue                                    # e.g. Netflix recaps, sports, promos
            if v["published"] >= cutoff and v["id"] not in done and failed.get(v["id"], 0) < MAX_ATTEMPTS:
                found[v["id"]] = v

    for ch in channels:
        try:
            scan(ch)
        except Exception as e:
            errors[ch] = e
    # Second pass: YouTube's 503s usually come in short bursts, so retry the failed channels once
    # after a pause (skipped if most channels failed: then YouTube is down and waiting won't help).
    if errors and len(errors) <= max(3, len(channels) // 4):
        print(f"{len(errors)} feeds failed; retrying them in 60 s")
        time.sleep(60)
        for ch in list(errors):
            try:
                scan(ch)
                del errors[ch]
            except Exception as e:
                errors[ch] = e
    for ch, e in errors.items():
        problems.append(f"Feed failed for {names.get(ch, ch)}: {e}. Checked again tomorrow; "
                        f"its videos stay in the {LOOKBACK_HOURS}-hour window, so nothing is lost "
                        f"unless it fails again tomorrow.")
    print(f"{len(channels)} channels, {len(found)} new videos, {len(errors)} feed errors")
    if len(errors) == len(channels):
        print("\n".join(problems))
        return 1                                            # job fails -> GitHub notifies you

    long, short = [], []
    lengths, err = durations(list(found))
    if err:
        problems.append(f"Video lengths unavailable, so videos over {LONG_MINUTES} min were summarized too ({err}). "
                        "Fix: enable 'YouTube Data API v3' in Google Cloud for the project of your API key.")
    for v in sorted(found.values(), key=lambda v: (v["low"], v["published"])):   # low-priority always last
        v["seconds"] = lengths.get(v["id"]) or None
        (long if v["seconds"] and v["seconds"] > LONG_MINUTES * 60 else short).append(v)
    dropped = []
    last_chance = now - timedelta(hours=LOOKBACK_HOURS - NEXT_RUN_HOURS)       # older ones are gone tomorrow
    if len(short) > MAX_VIDEOS:
        held, short = short[MAX_VIDEOS:], short[:MAX_VIDEOS]
        dropped = [v for v in held if v["published"] < last_chance]
        if len(held) > len(dropped):
            problems.append(f"{len(held) - len(dropped)} videos postponed to next run (MAX_VIDEOS={MAX_VIDEOS})")
    if DRY_RUN:
        for v in short + long + dropped:
            tag = "LONG " if v in long else "DROP " if v in dropped else ""
            print(f"  {tag}{v['published'].astimezone(TZ):%d.%m %H:%M}  {fmt_duration(v['seconds']):>14}  "
                  f"{v['author']} — {v['title']}  https://youtu.be/{v['id']}")
        return 0

    from google import genai
    from google.genai import types
    client = genai.Client(http_options=types.HttpOptions(timeout=600_000))  # ms; reads GEMINI_API_KEY

    summaries, used = [], {}
    for i, v in enumerate(short):
        if i:
            time.sleep(PAUSE_SECONDS)
        print(f"Summarizing {v['id']} {v['title']}")
        chars = target_chars(v.get("seconds"))
        print(f"  target ~{chars:,} characters")
        summary, err, model = summarize(client, v["id"], chars)
        if summary:
            summaries.append((v, summary))
            used[model] = used.get(model, 0) + 1
            done[v["id"]] = now.date().isoformat()
            failed.pop(v["id"], None)
        elif err and ": 400 " in err:                      # Gemini rejects this video: retrying won't help
            done[v["id"]] = now.date().isoformat()
            failed.pop(v["id"], None)
            problems.append(f"Gemini can't process: {v['author']} — {v['title']} https://youtu.be/{v['id']} "
                            f"({fmt_duration(v['seconds'])}; {err})")
        elif v["published"] < last_chance:                # e.g. Gemini quota ran out, too old to retry
            done[v["id"]] = now.date().isoformat()
            failed.pop(v["id"], None)
            dropped.append(v)
        else:
            failed[v["id"]] = failed.get(v["id"], 0) + 1
            tail = "giving up" if failed[v["id"]] >= MAX_ATTEMPTS else "will retry next run"
            problems.append(f"Not summarized: {v['author']} — {v['title']} https://youtu.be/{v['id']} ({err}; {tail})")
    for v in long + dropped:
        done[v["id"]] = now.date().isoformat()              # listed once, never summarized

    if FAILURES:                                            # why models failed (backups took over)
        problems.append("Gemini errors this run (backups took over where possible): " + "; ".join(
            f"{ROLE(m)} {m}: {r} ×{n}" for (m, r), n in sorted(FAILURES.items(), key=lambda x: MODELS.index(x[0][0])
                                                                if x[0][0] in MODELS else 9)))
    subject, text, plain, page = render(day, summaries, long, problems, dropped, used)
    DIGESTS.mkdir(exist_ok=True)
    (DIGESTS / f"{day}.md").write_text(text)
    (DIGESTS / f"{day}.html").write_text(page)
    state["prepared"] = {"date": day, "subject": subject}
    save_state(state)
    print(f"Prepared digests/{day}.html ({len(summaries)} summaries, {len(long)} long)")
    return 0


def send_email(subject: str, text: str, page: str) -> None:
    """Sends the email only if GMAIL_USER is set (email is off on GitHub: RSS only)."""
    user = os.getenv("GMAIL_USER", "").strip()
    if not user:
        print("Email off (no GMAIL_USER): published via RSS only")
        return
    if "@" not in user:
        user += "@gmail.com"                                # accept "lucabenvenuti" too
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, f"YouTube digest <{user}>", os.getenv("MAIL_TO", user)
    msg.set_content(text)                                  # fallback for text-only mail apps
    msg.add_alternative(page, subtype="html")              # what Mail/iCloud/Gmail display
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
    send_email(state["prepared"]["subject"], md_to_text((DIGESTS / f"{day}.md").read_text()),
               (DIGESTS / f"{day}.html").read_text())
    state["sent"] = day
    save_state(state)
    print(f"Released at {datetime.now(TZ):%H:%M:%S}")
    return 0


if __name__ == "__main__":
    mode = next((a for a in ARGS if a in ("prepare", "send", "all")), "all")
    st = load_state()
    if "--redo" in ARGS:                                    # manual exception: rebuild today's digest
        day = datetime.now(timezone.utc).date().isoformat()
        st["done"] = {k: d for k, d in st["done"].items() if d != day}
        st.pop("prepared", None)
        st.pop("sent", None)
        print(f"Redo: today's digest is rebuilt from scratch")
    sys.exit(prepare(st) if mode == "prepare" or DRY_RUN else send(st))
