# yt-digest

Every morning: find new long-form videos from `channels.txt` → Gemini watches each one and summarizes it in English → email + `digests/YYYY-MM-DD.md`.

No transcripts, yt-dlp, cookies, Whisper or YouTube API key.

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

To run it daily at 09:00, run `crontab -e` and add this line (replace the path):
```
0 9 * * * cd /path/to/yt-digest && .venv/bin/python digest.py >> digest.log 2>&1
```
Cron skips the run if the Mac is asleep at that time.

## Settings (environment variables, all optional)

| Variable | Default | Meaning |
|---|---|---|
| `LOOKBACK_HOURS` | 48 | How far back to look for videos (duplicates are prevented by `state.json`) |
| `MAX_VIDEOS` | 20 | Most videos summarized per run. Any extra wait for the next run |
| `GEMINI_MODEL` / `GEMINI_FALLBACK_MODEL` | gemini-2.5-flash / gemini-2.5-flash-lite | Change these if Google retires a model |
| `MAIL_TO` | `GMAIL_USER` | Who receives the email |
