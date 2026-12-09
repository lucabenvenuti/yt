"""Build the RSS feeds + small website for GitHub Pages. Output goes to site/.

  feed.xml   one item per day  (digests/*.html,  same HTML as the daily email)
  films.xml  one item per week (trailers/*.html, same HTML as the Saturday email)

  python feed.py
"""
from __future__ import annotations

import html, re, shutil
from datetime import datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
NOINDEX = '<meta name="robots" content="noindex, nofollow">'   # ask search engines not to list the pages
SITE = ROOT / "site"
BASE = "https://lucabenvenuti.github.io/yt"
TZ = ZoneInfo("Europe/Berlin")

# (source folder, feed file, title, description, days kept, first day published, release hour Berlin)
# A day appears in the feed only from its release hour on, same time as the email.
FEEDS = [
    ("digests", "feed.xml", "YouTube digest",
     "Daily summaries of new videos from my YouTube channels", 30, "2026-11-27", 8),
    ("trailers", "films.xml", "Weekly films & series",
     "New and upcoming films and series in the USA and Italy, every Saturday", 120, "2026-11-28", 9),
]


def parts(page: str) -> tuple[str, str]:
    """(title, body) of a saved email HTML file."""
    title = html.unescape(re.search(r"<title>(.*?)</title>", page, re.S).group(1))
    body = re.search(r"<body[^>]*>(.*)</body>", page, re.S).group(1)
    return title, body


def build(folder: str, name: str, title: str, desc: str, keep: int, since: str, hour: int) -> list[str]:
    cutoff = max(since, (datetime.now(TZ) - timedelta(days=keep)).strftime("%Y-%m-%d"))
    now = datetime.now(TZ)
    released = lambda day: day < now.strftime("%Y-%m-%d") or (day == now.strftime("%Y-%m-%d") and now.hour >= hour)
    # Web pages: every released issue stays online forever, so links in NetNewsWire never break.
    archive = sorted((p for p in (ROOT / folder).glob("????-??-??.html") if released(p.stem)), reverse=True)
    # Feed: only the last `keep` days, so the RSS file stays small.
    files = [p for p in archive if p.stem >= cutoff]
    # A run that failed leaves DATE.failed (with the log link) when no DATE.html was made:
    # publish a short warning item instead, so a missing day is never silent.
    failed = [p for p in (ROOT / folder).glob("????-??-??.failed")
              if p.stem >= cutoff and released(p.stem) and not (ROOT / folder / f"{p.stem}.html").exists()]
    files = sorted(files + failed, key=lambda p: p.stem, reverse=True)
    (SITE / folder).mkdir(parents=True, exist_ok=True)
    links = []
    for p in archive:
        page = p.read_text()
        (SITE / folder / p.name).write_text(page.replace("<head>", "<head>" + NOINDEX, 1))
        links.append((p.stem, f'<li><a href="{folder}/{p.name}">{html.escape(parts(page)[0])}</a></li>'))
    items = []
    for p in files:
        if p.suffix == ".failed":
            log = p.read_text().strip()
            t = f"⚠️ {title} {p.stem}: run failed"
            body = (f"<p><b>Today's run failed</b>, so there is no {html.escape(title)} for {p.stem}.</p>"
                    f'<p>Run log: <a href="{html.escape(log)}">{html.escape(log)}</a></p>'
                    "<p>Videos that were not summarized are retried on the next run, or listed there "
                    "if they are too old.</p>")
            url = log
            when = datetime.strptime(p.stem, "%Y-%m-%d").replace(hour=hour, tzinfo=TZ)
            items.append(
                f"<item><title>{html.escape(t)}</title><link>{html.escape(url)}</link>"
                f'<guid isPermaLink="false">{folder}-{p.stem}-failed</guid><pubDate>{format_datetime(when)}</pubDate>'
                f"<content:encoded><![CDATA[{body}]]></content:encoded></item>")
            links.append((p.stem, f'<li><a href="{html.escape(url)}">{html.escape(t)}</a></li>'))
            continue
        t, body = parts(p.read_text())
        url = f"{BASE}/{folder}/{p.name}"
        when = datetime.strptime(p.stem, "%Y-%m-%d").replace(hour=hour, tzinfo=TZ)
        items.append(
            f"<item><title>{html.escape(t)}</title><link>{url}</link>"
            f'<guid isPermaLink="false">{folder}-{p.stem}</guid><pubDate>{format_datetime(when)}</pubDate>'
            f"<content:encoded><![CDATA[{body.replace(']]>', ']]&gt;')}]]></content:encoded></item>")
    (SITE / name).write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
        f"<title>{html.escape(title)}</title><link>{BASE}/</link>"
        f'<atom:link href="{BASE}/{name}" rel="self" type="application/rss+xml"/>'
        f"<description>{html.escape(desc)}</description><language>en</language>"
        f"<lastBuildDate>{format_datetime(datetime.now(TZ))}</lastBuildDate>{''.join(items)}</channel></rss>\n")
    print(f"{name}: {len(items)} feed items, {len(archive)} archive pages")
    links = "".join(l for _, l in sorted(links, key=lambda x: x[0], reverse=True))
    return [f'<h2>{html.escape(title)}</h2><p>RSS: <a href="{name}">{BASE}/{name}</a> '
            f'(last {keep} days; all issues below)</p><ul>{links}</ul>']


def main() -> None:
    shutil.rmtree(SITE, ignore_errors=True)
    SITE.mkdir()
    sections = [s for f in FEEDS for s in build(*f)]
    alternates = "".join(f'<link rel="alternate" type="application/rss+xml" title="{html.escape(f[2])}" '
                         f'href="{BASE}/{f[1]}">' for f in FEEDS)
    (SITE / "index.html").write_text(
        f'<!doctype html><html><head><meta charset="utf-8">{NOINDEX}<meta name="viewport" content="width=device-width">'
        f'<title>YouTube digest</title>{alternates}</head>'
        '<body style="font-family:-apple-system,Helvetica,Arial,sans-serif;max-width:700px;margin:30px auto;padding:0 14px">'
        f'<h1>📺 Digests</h1>{"".join(sections)}</body></html>')
    (SITE / ".nojekyll").write_text("")


if __name__ == "__main__":
    main()
