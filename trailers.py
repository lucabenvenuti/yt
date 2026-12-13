"""Weekly films & series digest (Saturdays): TMDB -> short plots -> HTML email.

New and upcoming films (cinema/digital, USA + Italy) and new series on streaming, with plot,
genres, cast, release dates, where to watch and a trailer link. No video is processed.

  python trailers.py            # build and send
  python trailers.py --dry-run  # only list what would be included (no Gemini, no email)
"""
from __future__ import annotations

import gzip, html, io, json, os, sys, time, urllib.error, urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path

import digest as d  # reuses .env loading, http_get, send_email, styles, Gemini model list

STATE = d.ROOT / "trailers_state.json"
OUT = d.ROOT / "trailers"
DRY = "--dry-run" in sys.argv
REGIONS = ("US", "IT")
DAYS_BACK, DAYS_AHEAD = 7, 14                      # window around today for releases
MAX_MOVIES = int(os.getenv("TRAILER_MAX_MOVIES", "25"))
MAX_SERIES = int(os.getenv("TRAILER_MAX_SERIES", "15"))
MIN_VOTES = int(os.getenv("TRAILER_MIN_VOTES", "1000"))  # fewer IMDb votes rank below well-voted titles
SKIP_TV_GENRES = {10763, 10764, 10766, 10767}      # news, reality, soap, talk shows
DATE_TYPES = {2: "limited cinema", 3: "cinema", 4: "digital", 5: "DVD/Blu-ray"}
FLAG = {"US": "🇺🇸 USA", "IT": "🇮🇹 Italy"}
PROMPT = """For each film or series below, write in ENGLISH (translate if the source text is Italian):
- "plot": the premise in 2-3 sentences, no spoilers. Use only the given overview; if it is empty, write "No plot published yet."
- "verdict": one short sentence on who will probably enjoy it, based only on premise, genres, cast and creators.
  You have not seen it: do not invent facts or reviews.
Return only JSON: {"<key>": {"plot": "...", "verdict": "..."}}.
Items:
"""


def tmdb(path: str, **params) -> dict:
    key = os.environ["TMDB_API_KEY"].strip()
    headers = {"Accept": "application/json"}
    if key.startswith("eyJ"):                       # v4 "API Read Access Token"
        headers["Authorization"] = f"Bearer {key}"
    else:                                           # v3 "API Key"
        params["api_key"] = key
    url = f"https://api.themoviedb.org/3/{path}?" + urllib.parse.urlencode(params)
    return json.loads(d.http_get(url, headers=headers))


def discover(today: date, seen: dict) -> tuple[list, list]:
    a = (today - timedelta(days=DAYS_BACK)).isoformat()
    movies, series = {}, {}
    for r in REGIONS:
        for page in (1, 2):
            for m in tmdb("discover/movie", region=r, page=page, sort_by="popularity.desc", include_adult="false",
                          with_release_type="2|3|4", **{"release_date.gte": a,
                          "release_date.lte": (today + timedelta(days=DAYS_AHEAD)).isoformat()})["results"]:
                movies.setdefault(m["id"], m)
            for t in tmdb("discover/tv", watch_region=r, page=page, sort_by="popularity.desc", include_adult="false",
                          with_watch_monetization_types="flatrate", **{"first_air_date.gte": a,
                          "first_air_date.lte": (today + timedelta(days=7)).isoformat()})["results"]:
                if not SKIP_TV_GENRES & set(t.get("genre_ids", [])):
                    series.setdefault(t["id"], t)
    pick = lambda pool, kind, n: [x for x in sorted(pool.values(), key=lambda x: -x.get("popularity", 0))
                                  if f"{kind}:{x['id']}" not in seen][:n]
    return pick(movies, "movie", MAX_MOVIES), pick(series, "tv", MAX_SERIES)


def details(kind: str, id_: int) -> dict:
    extra = "credits,videos,watch/providers,external_ids" + (",release_dates" if kind == "movie" else "")
    x = tmdb(f"{kind}/{id_}", language="en-US", append_to_response=extra, include_video_language="en,it,null")
    if not x.get("overview"):
        x["overview"] = tmdb(f"{kind}/{id_}", language="it-IT").get("overview", "")
    return x


def facts(kind: str, x: dict) -> dict:
    credits = x.get("credits", {})
    if kind == "movie":
        by = ("Director", [c["name"] for c in credits.get("crew", []) if c.get("job") == "Director"][:2])
        first = x.get("release_date", "")
    else:
        by = ("Created by", [c["name"] for c in x.get("created_by", [])][:2])
        first = x.get("first_air_date", "")
    dates = {}
    for rr in x.get("release_dates", {}).get("results", []):
        if rr["iso_3166_1"] in REGIONS:
            best = {}
            for rd in rr["release_dates"]:
                t, day = rd["type"], rd["release_date"][:10]
                if t in DATE_TYPES and (t not in best or day < best[t]):
                    best[t] = day
            dates[rr["iso_3166_1"]] = dict(sorted(best.items()))
    prov = x.get("watch/providers", {}).get("results", {})
    videos = [v for v in x.get("videos", {}).get("results", [])
              if v.get("site") == "YouTube" and v.get("type") in ("Trailer", "Teaser")]
    videos.sort(key=lambda v: (v["type"] != "Trailer", not v.get("official"), v.get("iso_639_1") != "en"))
    return {
        "key": f"{kind}:{x['id']}", "kind": kind, "id": x["id"],
        "title": x.get("title") or x.get("name") or "?",
        "original": x.get("original_title") or x.get("original_name") or "",
        "year": first[:4], "first": first,
        "genres": [g["name"] for g in x.get("genres", [])],
        "cast": [c["name"] for c in credits.get("cast", [])[:4]],
        "by": by, "runtime": x.get("runtime"), "seasons": x.get("number_of_seasons"),
        "networks": [n["name"] for n in x.get("networks", [])][:2],
        "dates": dates,
        "providers": {r: [p["provider_name"] for p in prov.get(r, {}).get("flatrate", [])][:4] for r in REGIONS},
        "trailer": videos[0]["key"] if videos else None,
        "poster": x.get("poster_path"),
        "overview": x.get("overview", ""),
        "rating": x.get("vote_average") if x.get("vote_count", 0) >= 50 else None,
        "imdb_id": x.get("imdb_id") or x.get("external_ids", {}).get("imdb_id"),
        "imdb": None,
    }


def imdb_ratings(ids: set[str]) -> tuple[dict, str | None]:
    """IMDb ratings from IMDb's free daily dataset: {tt-id: (rating, votes)}."""
    if not ids:
        return {}, None
    try:
        raw = d.http_get("https://datasets.imdbws.com/title.ratings.tsv.gz")
        out = {}
        with gzip.open(io.BytesIO(raw), "rt") as f:
            for line in f:
                tid, rating, votes = line.rstrip("\n").split("\t")
                if tid in ids:
                    out[tid] = (float(rating), int(votes))
        return out, None
    except Exception as e:
        return {}, f"IMDb ratings unavailable ({e})"


def fvotes(n: int) -> str:
    return f"{n / 1_000_000:.1f}M" if n >= 1_000_000 else f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def enrich(items: list) -> tuple[dict, str | None]:
    """One Gemini call for the whole week: short English plot + one-line verdict per item."""
    from google import genai
    from google.genai import types
    client = genai.Client(http_options=types.HttpOptions(timeout=300_000))
    payload = [{k: i[k] for k in ("key", "title", "original", "year", "genres", "cast", "overview")}
               | {"by": i["by"][1]} for i in items]
    last = None
    for model in d.MODELS:
        for attempt in range(2):
            try:
                r = client.models.generate_content(
                    model=model, contents=PROMPT + json.dumps(payload, ensure_ascii=False),
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.3))
                return json.loads(r.text), None, model
            except Exception as e:
                last = f"{model}: {e}"
                time.sleep(20)
    return {}, last, None


# ---------- rendering ----------
def fdate(s: str) -> str:
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%-d %b %Y")
    except ValueError:
        return s


def lines(i: dict) -> list[tuple[str, str]]:
    """(label, value) detail rows, shared by HTML and text."""
    rows = []
    if i["cast"]:
        rows.append(("Cast", ", ".join(i["cast"])))
    if i["by"][1]:
        rows.append((i["by"][0], ", ".join(i["by"][1])))
    for r in REGIONS:
        parts = [f"{DATE_TYPES[t]} {fdate(day)}" for t, day in i["dates"].get(r, {}).items()]
        if i["providers"][r]:
            parts.append("on " + ", ".join(i["providers"][r]))
        if parts:
            rows.append((FLAG[r], " · ".join(parts)))
    if i["kind"] == "tv" and i["first"]:
        rows.append(("Premiere", fdate(i["first"]) + (f" ({', '.join(i['networks'])})" if i["networks"] else "")))
    return rows


def render(day: str, movies: list, series: list, extra: dict, problems: list,
           model: str | None = None) -> tuple[str, str, str]:
    ST, e = d.ST, lambda s: html.escape(str(s or ""))
    subject = f"🎬 Weekly films & series · {fdate(day)} · {len(movies)} films · {len(series)} series"
    box = lambda inner: f'<div style="{ST["box"]}">{inner}</div>'
    parts = [f'<h1 style="{ST["h1"]}">🎬 Films &amp; series of the week</h1>'
             f'<p style="{ST["sub"]}">{datetime.strptime(day, "%Y-%m-%d"):%A %d %B %Y} · new and upcoming in the USA and Italy</p>']
    text = [subject, ""]

    def card(i):
        x = extra.get(i["key"], {})
        plot = x.get("plot") or i["overview"] or "No plot published yet."
        link = f"https://youtu.be/{i['trailer']}" if i["trailer"] else f"https://www.themoviedb.org/{i['kind']}/{i['id']}"
        meta = " · ".join(filter(None, [i["year"], ", ".join(i["genres"][:3]),
                                        f"{i['runtime']} min" if i["runtime"] else "",
                                        f"{i['seasons']} season{'s' if (i['seasons'] or 0) > 1 else ''}" if i["seasons"] else "",
                                        f"IMDb ★ {i['imdb'][0]:.1f}/10 ({fvotes(i['imdb'][1])} votes)" if i["imdb"] else "",
                                        f"TMDB ★ {i['rating']:.1f}/10" if i["rating"] else ""]))
        orig = f' <span style="{ST["muted"]}">({e(i["original"])})</span>' if i["original"] and i["original"] != i["title"] else ""
        poster = (f'<a href="{link}"><img style="{ST["thumb"]}width:92px;" width="92" alt="" '
                  f'src="https://image.tmdb.org/t/p/w185{i["poster"]}"></a>') if i["poster"] else ""
        rows = "".join(f'<li style="{ST["li"]}"><b>{e(k)}:</b> {e(v)}</li>' for k, v in lines(i))
        verdict = f'<p style="{ST["p"]}"><b>First impression:</b> <i>{e(x["verdict"])}</i></p>' if x.get("verdict") else ""
        links = (f'<a style="{ST["a"]}" href="https://youtu.be/{i["trailer"]}">▶ Trailer</a> · ' if i["trailer"] else "") + \
                (f'<a style="{ST["a"]}" href="https://www.imdb.com/title/{i["imdb_id"]}/">IMDb</a> · ' if i["imdb_id"] else "") + \
                f'<a style="{ST["a"]}" href="https://www.themoviedb.org/{i["kind"]}/{i["id"]}">Details</a>'
        parts.append(box(f'{poster}<div style="{ST["ch"]}">{"Film" if i["kind"] == "movie" else "Series"}</div>'
                         f'<h2 style="{ST["h2"]}"><a style="{ST["h2a"]}" href="{link}">{e(i["title"])}</a>{orig}</h2>'
                         f'<div style="{ST["meta"]}">{e(meta)}</div><p style="{ST["p"]}">{e(plot)}</p>'
                         f'<ul style="{ST["ul"]}">{rows}</ul>{verdict}<div style="{ST["meta"]}">{links}</div>'
                         f'<div style="clear:both"></div>'))
        text.extend([f"• {i['title']} ({meta})", f"  {plot}"] + [f"  {k}: {v}" for k, v in lines(i)]
                    + ([f"  First impression: {x['verdict']}"] if x.get("verdict") else [])
                    + [f"  {link}", ""])

    # "In this issue": titles + IMDb rating in the same order as the cards (see rank()), no links.
    best_first = lambda group: group
    rate = lambda i: f"IMDb ★ {i['imdb'][0]:.1f}" if i["imdb"] else "no IMDb rating yet"
    toc = []
    for title, group in (("🎬 Films", movies), ("📺 Series", series)):
        if group:
            toc.append(f'<p style="{ST["p"]}margin-top:6px;"><b>{title}</b></p><ul style="{ST["ul"]}">' + "".join(
                f'<li style="{ST["li"]}">{e(i["title"])} <span style="{ST["muted"]}">· {rate(i)}</span></li>'
                for i in best_first(group)) + "</ul>")
            text.append(f"IN THIS ISSUE — {title.split(' ', 1)[1].upper()}")
            text.extend(f"  {i['title']} · {rate(i)}" for i in best_first(group))
            text.append("")
    if toc:
        parts.append(box(f'<h3 style="{ST["h3"]}">In this issue</h3>' + "".join(toc)))

    for title, group in (("🎬 Films", movies), ("📺 Series", series)):
        if group:
            parts.append(f'<h3 style="{ST["h3"]}margin:22px 0 10px;font-size:20px;">{title}</h3>')
            text.append(title.upper())
            for i in group:
                card(i)
    if not movies and not series:
        parts.append(box("Nothing new this week."))
    if problems:
        parts.append(box(f'<h3 style="{ST["h3"]}">Problems</h3><div style="{ST["muted"]}">'
                         + d.md_to_html("\n".join(f"- {p}" for p in problems)) + "</div>"))
        text += ["PROBLEMS"] + [f"- {p}" for p in problems]
    if model:
        parts.append(f'<p style="{ST["muted"]}">Plots and first impressions written by {e(model)}.</p>')
        text.append(f"Plots and first impressions written by {model}.")
    parts.append(f'<p style="{ST["muted"]}">Data from TMDB. This product uses the TMDB API but is not endorsed or certified by TMDB.</p>')
    page = (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(subject)}</title></head><body style="{ST["body"]}"><div style="{ST["wrap"]}">{"".join(parts)}</div></body></html>')
    return subject, "\n".join(text), page


def rank(group: list, today: date) -> list:
    """IMDb best first: titles with >= MIN_VOTES votes, then rated titles with fewer votes,
    then unrated titles by release date."""
    def key(i):
        if not i["imdb"]:
            return (2, window_event(i, today) or "9999", 0)
        return (0 if i["imdb"][1] >= MIN_VOTES else 1, "", -i["imdb"][0])
    return sorted(group, key=key)


def window_event(i: dict, today: date) -> str | None:
    """Earliest US/IT release (cinema, digital, disc) or series premiere inside this week's window."""
    a, b = (today - timedelta(days=DAYS_BACK)).isoformat(), (today + timedelta(days=DAYS_AHEAD)).isoformat()
    ds = [day for r in REGIONS for day in i["dates"].get(r, {}).values()] + ([i["first"]] if i["kind"] == "tv" else [])
    ds = sorted(x for x in ds if x and a <= x <= b)
    return ds[0] if ds else None


def is_new(i: dict, today: date) -> bool:
    """Skip re-releases of old titles: first release within the last year and an event in the window."""
    return bool(i["first"]) and i["first"] >= (today - timedelta(days=365)).isoformat() and bool(window_event(i, today))


def main() -> int:
    if not os.getenv("TMDB_API_KEY"):
        print("TMDB_API_KEY is missing. Get a free key at https://www.themoviedb.org/settings/api")
        return 1
    seen = json.loads(STATE.read_text()) if STATE.exists() else {}
    today = datetime.now(d.TZ).date()
    problems = []
    try:
        movies, series = discover(today, seen)
    except urllib.error.HTTPError as e:
        print(f"TMDB error {e.code}: {e.read()[:300]!r}")
        return 1
    items = []
    for kind, group in (("movie", movies), ("tv", series)):
        for x in group:
            try:
                items.append(facts(kind, details(kind, x["id"])))
            except Exception as ex:
                problems.append(f"TMDB details failed for {x.get('title') or x.get('name')}: {ex}")
    items = [i for i in items if is_new(i, today)]
    ratings, err = imdb_ratings({i["imdb_id"] for i in items if i["imdb_id"]})
    if err:
        problems.append(err)
    for i in items:
        i["imdb"] = ratings.get(i["imdb_id"])
    movies = rank([i for i in items if i["kind"] == "movie"], today)   # films first, then series
    series = rank([i for i in items if i["kind"] == "tv"], today)
    print(f"{len(movies)} films, {len(series)} series")
    if DRY:
        for i in movies + series:
            print(f"  {i['kind']:5} {window_event(i, today)}  {i['title']}  | " + " | ".join(f"{k}: {v}" for k, v in lines(i)))
        return 0

    extra, err, model = enrich(items) if items else ({}, None, None)
    if err:
        problems.append(f"Short plots/verdicts unavailable, showing TMDB plots ({err})")
    day = today.isoformat()
    subject, text, page = render(day, movies, series, extra, problems, model)
    OUT.mkdir(exist_ok=True)
    (OUT / f"{day}.html").write_text(page)
    d.send_email(subject, text, page)
    for i in items:
        seen[i["key"]] = day
    keep = (today - timedelta(days=180)).isoformat()
    STATE.write_text(json.dumps({k: v for k, v in seen.items() if v >= keep}, indent=1, sort_keys=True))
    print(f"Sent: {subject}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
