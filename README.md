# yt-digest

Every morning at 05:00 (Berlin): find new long-form videos from `channels.txt` → Gemini summarizes each one in English → saved as `digests/YYYY-MM-DD.html` + `.md`.
At 08:00 it is published as one item in the RSS feed (email is switched off). Videos longer than 45 minutes are listed with their link, not summarized.
Netflix: only trailers, teasers, first looks, clips and sneak peeks, always summarized last.
A manual **Run workflow** prepares (if needed) and sends immediately.

No transcripts, yt-dlp, cookies or Whisper.

## Option A: GitHub (cloud, recommended)

1. Get a Gemini API key at https://aistudio.google.com → *Get API key*.
2. Get a Gmail app password at https://myaccount.google.com/apppasswords (2-step verification must be on).
3. Create a **private** GitHub repo and upload this folder, including `.github/`.
4. Go to **Settings → Secrets and variables → Actions** and add `GEMINI_API_KEY`, `GMAIL_USER` and `GMAIL_APP_PASSWORD`.
5. Go to **Actions → YouTube digest → Run workflow** to test.

## Option B: your Mac

```bash
cd yt-digest
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env    # fill in the 3 values
.venv/bin/python digest.py --dry-run   # lists new videos, uses no Gemini quota
.venv/bin/python digest.py             # full run
```

To prepare at 05:00 and send at 08:00 daily, run `crontab -e` and add this line (replace the path):
```
0 5 * * * cd /path/to/yt-digest && .venv/bin/python digest.py prepare >> digest.log 2>&1
55 7 * * * cd /path/to/yt-digest && .venv/bin/python digest.py send --at 08:00 >> digest.log 2>&1
```
Cron skips the run if the Mac is asleep at that time.

## Settings (environment variables, all optional)

| Variable | Default | Meaning |
|---|---|---|
| `LOOKBACK_HOURS` | 48 | How far back to look for videos (duplicates are prevented by `state.json`) |
| `MAX_VIDEOS` | 20 | Most videos summarized per run. Any extra wait for the next run |
| `GEMINI_MODEL` / `GEMINI_FALLBACK_MODEL` / `GEMINI_FALLBACK_MODEL_2` / `GEMINI_FALLBACK_MODEL_3` | gemini-3.5-flash-lite / gemini-3.1-flash-lite / none / none | Main and up to three backups, tried in this order. The thinking level applies to all but the last |
| `MAIL_TO` | `ICLOUD_USER` secret on GitHub | Who receives the email |
| `MAXIMUM_YOUTUBE_VIDEO_LENGTH` | 45 | Minutes; longer videos are only listed |
| `CHARACTERS_PER_SUMMARY` | 2000 | Circa: Gemini is asked for about this many characters |
| `TRAILER_MIN_VOTES` | 1000 | IMDb votes; weekly titles with fewer rank lower, new seasons need this many |
| `TRAILER_SEASON_MIN_IMDB` | 8.0 | IMDb rating a series needs for its new season to appear (8.0 included) |

## Video lengths (YouTube Data API)

Videos longer than 45 minutes are detected with the free YouTube Data API v3.
Enable it once for the Google project of your Gemini key:
https://console.cloud.google.com/apis/library/youtube.googleapis.com → **Enable**.
If you use a separate key, add it as the `YOUTUBE_API_KEY` secret.

## Weekly films & series (Saturdays 09:00 Berlin)

`trailers.py` emails new and upcoming films and series (USA + Italy) with a short plot, cast,
release dates, where to watch and a trailer link. Data comes from TMDB; no videos are processed.
Needs a free TMDB key as the `TMDB_API_KEY` secret: https://www.themoviedb.org/settings/api
Test locally without sending: `python trailers.py --dry-run`

## RSS feed

Every daily digest is also published as one RSS item per day (same HTML as the email):
https://lucabenvenuti.github.io/yt/feed.xml — built by `feed.py` and `.github/workflows/feed.yml` (GitHub Pages).
The weekly films & series email is published the same way, one item per Saturday:
https://lucabenvenuti.github.io/yt/films.xml

If a daily or weekly run fails, the feed shows a "⚠️ … run failed" item with a link to the run log
instead of silently missing that day. Publishing to GitHub Pages is retried up to 3 times.

Old issues stay online: the feeds keep the last 30 days (daily) and 120 days (weekly), but every
issue's web page stays published and listed on https://lucabenvenuti.github.io/yt/, so links
never break. All pages ask search engines not to index them.

New videos are found with the YouTube Data API (`YOUTUBE_API_KEY`, about 45 of 10,000 free units a day);
the RSS feeds are only used as a backup. To rebuild today's digest by hand: Actions → YouTube digest →
Run workflow → tick "Rebuild today's digest from scratch".

Weekly films & series: films already out in the past 7 days (USA or Italy) appear once when first out
in cinemas or digitally and once more when first out on DVD/Blu-ray (25 entries max). Brand-new
series (15 max) plus up to 5 new seasons of series rated 8.0+ on IMDb.

Thinking level: main and backup 1 use thinking level "high" (change with a `GEMINI_THINKING` secret:
minimal, low, medium, high); backup 2 keeps its default. A model that rejects the setting keeps its
default. The line at the bottom of each issue shows the level used and the thinking tokens.

Each model gets 2 attempts per video (30 s apart), then the next model takes over. Change with a
`GEMINI_ATTEMPTS` secret.
