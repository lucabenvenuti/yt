# yt-digest

Two RSS feeds, built automatically on GitHub Actions and published on GitHub Pages:

| Feed | URL | When |
|---|---|---|
| **Daily YouTube digest**: English summaries of new videos from 42 channels | https://lucabenvenuti.github.io/yt/feed.xml | Every day, 08:00 Berlin |
| **Weekly films & series**: films and series out this week in the USA and Italy | https://lucabenvenuti.github.io/yt/films.xml | Saturdays, ~09:00 Berlin |

Archive of every issue: https://lucabenvenuti.github.io/yt/. Read with NetNewsWire (iCloud account).
Email delivery is switched off (since 30 Nov 2026); the code still sends email if `GMAIL_USER` is set.

## Daily digest (`digest.py`, `.github/workflows/digest.yml`)

**Schedule (Berlin time).** GitHub cron is UTC, so every step has a winter and a summer entry; the
wrong-season one stops itself after a few seconds.

| Time | Step |
|---|---|
| 05:00 | `digest.py prepare`: find videos, summarize, save `digests/DATE.md` + `.html` |
| ~07:35 → 08:00 | `digest.py send --at 08:00`: waits until 08:00, marks the day released |
| 08:00 / 08:05 | `feed.py` rebuilds the site (after the send run, plus a backup run at 08:05) |

**Finding videos**
- Channels: `channels.txt` (URL + `# name`; lines starting with `#` are disabled).
- New videos come from the **YouTube Data API** (`playlistItems`, playlist `UULF…` = long-form uploads only,
  so no Shorts or livestreams; about 42 of 10,000 free units a day). The RSS feeds are only a backup:
  YouTube often answers them with 503 when called from GitHub's servers.
- Lookback 48 h; `state.json` prevents duplicates. Video lengths come from the API (`videos` endpoint).
- Videos longer than `MAXIMUM_YOUTUBE_VIDEO_LENGTH` (45 min) are listed with their link, not summarized.
- **Netflix** (`UCWOA1ZGywLbqmigxE4Qlvuw`): only titles with trailer / teaser / first look / clip / sneak peek,
  no recaps; always summarized **last**, also when postponed, so a quota shortage cuts Netflix first.
- At most 20 videos per run. Extra ones are postponed to the next run. If a video would be too old for
  tomorrow's 48 h window (older than ~22 h), it goes in the **"⏭ Skipped for good"** box with its link instead.

**Summaries**
- Gemini watches the YouTube video itself (no transcripts, no yt-dlp, no cookies), at low media resolution.
- Length scales with the video: `CHARACTERS_PER_SUMMARY` (2,000) per **20 minutes**, rounded to 100, kept
  between **400 and 4,500** (hard-coded). Unknown length → 2,000. Answers under min(300, target/3) count as failed.
- Format: thesis line, bulleted key points with bold labels, optional "Recommendations". Always English.
- Models: tried in order main → backup 1 → backup 2 → backup 3. Each model gets `GEMINI_ATTEMPTS` tries per
  video (30 s apart), then the next one takes over. A model whose daily quota runs out is skipped for the rest of
  the run. Thinking level `GEMINI_THINKING` applies to every model except the last (the safety net); a model that
  rejects it is retried without it.
- A video no model could do is retried on the next 3 runs (or listed in "Skipped for good" if too old).

**Bottom of each issue:** "Problems" (feed errors by channel name, Gemini errors with reason and count) and the
**Models** line, e.g. `Models: 3/8 videos with gemini-helium (thinking high, ~3.2k thinking tokens per video) · …`.

## Weekly films & series (`trailers.py`, `.github/workflows/trailers.yml`)

Data from TMDB (free key) + IMDb ratings from IMDb's free daily dataset. One Gemini request per week writes a
short English plot and a "First impression" line per title.
- **Films**: out in the past 7 days in the USA or Italy, once at the first cinema/digital release and once more
  at the first DVD/Blu-ray release (both count toward 25 entries). No reissues of films older than a year.
- **Series**: brand-new series premiering in the past 7 or next 7 days (15 max), plus new seasons out this week
  of series rated ≥ `TRAILER_SEASON_MIN_IMDB` (8.0) with ≥ `TRAILER_MIN_VOTES` (1,000) votes (5 max, extra).
- Order: films first, then series. Within each: ≥ 1,000 IMDb votes by rating, then fewer votes by rating, then
  unrated by release date. "In this issue" box at the top, same order, no links.
- `trailers_state.json` stores what was shown (180 days), per release: `movie:ID:release`, `movie:ID:disc`,
  `tv:ID`, `tv:ID:sN`.

## Feeds and site (`feed.py`, `.github/workflows/feed.yml`)

- Built into `site/` and deployed to GitHub Pages; deployment is retried up to 3 times.
- Daily items appear from 08:00, weekly from 09:00. Feeds keep 30 days (daily) / 120 days (weekly); every
  issue's page stays online forever and is listed on the index. All pages are `noindex`.
- A run that fails without a digest writes `DATE.failed` (run-log link); the feed then shows a
  "⚠️ … run failed" item. (The 05:00 run doesn't write it, since 08:00 retries.)

## GitHub secrets

Keys (never in the repo): `GEMINI_API_KEY`, `YOUTUBE_API_KEY` (YouTube Data API v3 only), `TMDB_API_KEY`.

Settings — current values as set by the owner (GitHub can't show them; update this table when they change):

| Secret | Current value | Code default if missing/empty | Meaning |
|---|---|---|---|
| `GEMINI_MODEL` | `gemini-helium` | gemini-3.5-flash-lite | Main model |
| `GEMINI_FALLBACK_MODEL` | `gemini-4-hydrogen` | gemini-3.1-flash-lite | Backup 1 |
| `GEMINI_FALLBACK_MODEL_2` | `gemini-3.8-flash` | none | Backup 2 |
| `GEMINI_FALLBACK_MODEL_3` | `gemini-3.5-flash-lite` | none | Backup 3 (safety net, no thinking level) |
| `GEMINI_THINKING` | `high` | high | minimal / low / medium / high |
| `GEMINI_ATTEMPTS` | `1` (since 26 Dec) | 2 | Tries per model per video |
| `CHARACTERS_PER_SUMMARY` | `2000` | 2000 | Circa, per 20 minutes of video |
| `MAXIMUM_YOUTUBE_VIDEO_LENGTH` | `45` | 45 | Minutes |
| `TRAILER_MIN_VOTES` | `1000` | 1000 | IMDb votes |
| `TRAILER_SEASON_MIN_IMDB` | `8.0` | 8.0 | IMDb rating, inclusive |

Numbers accept `8,0`, `1.000`, `1,000`; empty or invalid values use the default. Code-only defaults (not passed by
the workflows): `LOOKBACK_HOURS` 48, `MAX_VIDEOS` 20, `PAUSE_SECONDS` 60, `TRAILER_MAX_MOVIES` 25,
`TRAILER_MAX_SERIES` 15, `TRAILER_MAX_SEASONS` 5, `DIGEST_TZ` Europe/Berlin.

Gemini free-tier limits seen on 22 Dec 2026 (requests/min · tokens/min · requests/day): 3.5 and 3.1 Flash Lite
15 · 250K · 500; 3/3.6/3.8 Flash and 4 Hydrogen 5 · 250K · 20. Helium and Hydrogen are experimental and were
often overloaded (503) in the mornings of 25–26 Dec.

## Operating

- **Manual run**: Actions → YouTube digest → Run workflow. It prepares (if needed) and **publishes immediately**.
  Tick "Rebuild today's digest from scratch" to redo today (re-summarizes, uses Gemini quota).
- **Don't use "Re-run"** on a failed run: it uses the old code. Use "Run workflow".
- Test locally: `.venv/bin/python digest.py --dry-run` and `.venv/bin/python trailers.py --dry-run`
  (list only, no Gemini, no publishing). Keys go in `.env` (see `.env.example`, never committed).
- In GitHub logs, any text equal to a secret's value is masked: with `GEMINI_THINKING=high`, "high demand" shows
  as "*** demand".

## Notes for an assistant working on this repo

- Local clone: `/Users/Shared/test/yt-digest` (Mac). Python with `google-genai` is in `.venv/`. `.env` holds the keys.
- **This Mac blocks youtube.com in `/etc/hosts`** (on purpose): anything that fetches YouTube must run on GitHub
  or be tested offline with fakes. TMDB, IMDb, Gemini and the YouTube *API* work from the Mac.
- GitHub login is in the macOS keychain (`git credential fill` gives a token for the GitHub API: runs, logs,
  secret names). Commit as `Luca Benvenuti <5907850+lucabenvenuti@users.noreply.github.com>`; never publish
  personal email addresses (the repo is public). Always `git pull --rebase --autostash` before committing.
- Ask before starting a workflow run (manual runs publish immediately) and before running anything that uses
  Gemini quota. Commit and push only when asked. When adding a setting, also pass the secret in the workflow `env`.
- Owner preferences: concise answers; for new ideas give pros/cons and ask questions first; RSS only (no email);
  publishing stays at 08:00 (daily) and ~09:00 Saturday (weekly); free tiers only.
- History in short: the original app (transcripts via yt-dlp) failed because YouTube blocks transcript fetching
  from servers. Emails were replaced by RSS on 30 Nov. Discovery moved from RSS to the YouTube Data API on 22 Dec
  after 35 of 42 feeds returned 503. The first digest (24 Nov) exists only as `.md`.
- Postponed ideas: DVD/Blu-ray watchlist alerts, podcast summaries, news-site digests, "Out this week" re-listing.
