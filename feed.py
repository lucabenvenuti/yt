"""Build the RSS feed + small website for GitHub Pages from digests/*.html.

One feed item per day, with the same HTML as the email. Output goes to site/.
  python feed.py
"""
from __future__ import annotations

import html, re, shutil
from datetime import datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
BASE = "https://lucabenvenuti.github.io/yt"
TZ = ZoneInfo("Europe/Berlin")
KEEP_DAYS = 30
FEED_SINCE = "2026-11-27"          # first day published in the feed


def parts(page: str) -> tuple[str, str]:
    """(title, body inside the wrapper div) of a digest HTML file."""
    title = html.unescape(re.search(r"<title>(.*?)</title>", page, re.S).group(1))
    body = re.search(r"<body[^>]*>(.*)</body>", page, re.S).group(1)
    return title, body


def main() -> None:
    cutoff = max(FEED_SINCE, (datetime.now(TZ) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d"))
    days = sorted((p for p in (ROOT / "digests").glob("????-??-??.html") if p.stem >= cutoff), reverse=True)

    shutil.rmtree(SITE, ignore_errors=True)
    (SITE / "digests").mkdir(parents=True)
    items, links = [], []
    for p in days:
        page = p.read_text()
        shutil.copy(p, SITE / "digests" / p.name)
        title, body = parts(page)
        url = f"{BASE}/digests/{p.name}"
        when = datetime.strptime(p.stem, "%Y-%m-%d").replace(hour=6, tzinfo=TZ)
        items.append(
            f"<item><title>{html.escape(title)}</title><link>{url}</link>"
            f'<guid isPermaLink="false">yt-digest-{p.stem}</guid><pubDate>{format_datetime(when)}</pubDate>'
            f"<content:encoded><![CDATA[{body.replace(']]>', ']]&gt;')}]]></content:encoded></item>")
        links.append(f'<li><a href="digests/{p.name}">{html.escape(title)}</a></li>')

    now = format_datetime(datetime.now(TZ))
    (SITE / "feed.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
        f"<title>YouTube digest</title><link>{BASE}/</link>"
        f'<atom:link href="{BASE}/feed.xml" rel="self" type="application/rss+xml"/>'
        "<description>Daily summaries of new videos from my YouTube channels</description>"
        f"<language>en</language><lastBuildDate>{now}</lastBuildDate>{''.join(items)}</channel></rss>\n")
    (SITE / "index.html").write_text(
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f'<title>YouTube digest</title><link rel="alternate" type="application/rss+xml" href="{BASE}/feed.xml">'
        '</head><body style="font-family:-apple-system,Helvetica,Arial,sans-serif;max-width:700px;margin:30px auto;padding:0 14px">'
        f'<h1>📺 YouTube digest</h1><p>RSS: <a href="feed.xml">{BASE}/feed.xml</a></p><ul>{"".join(links)}</ul></body></html>')
    (SITE / ".nojekyll").write_text("")
    print(f"Feed built with {len(items)} days: {', '.join(p.stem for p in days)}")


if __name__ == "__main__":
    main()
