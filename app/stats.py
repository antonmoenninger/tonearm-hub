"""Listening statistics and the yearly Rewind, computed from the plays table."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from . import db

TZ = ZoneInfo("Europe/Berlin")
DEFAULT_LEN = 210  # seconds, when nobody knows a track's length

# a play's length: the source's own value, else the matched Navidrome track, else a typical song
DUR = f"COALESCE(p.duration, t.duration, {DEFAULT_LEN})"
BASE = "FROM plays p LEFT JOIN tracks t ON t.track_key = p.track_key"
# compilations: Plex only knows "Various Artists", the matched Navidrome track knows the real one
VA_SQL = "('various artists','verschiedene interpreten','various','va','diverse','sampler')"
ART = f"(CASE WHEN lower(p.artist) IN {VA_SQL} THEN COALESCE(NULLIF(t.artist,''), p.artist) ELSE p.artist END)"
NOT_VA = f" AND lower({ART}) NOT IN {VA_SQL}"


def _where(user: str, start: int, end: int, source: str | None) -> tuple[str, list]:
    sql = " WHERE p.user = ? AND p.ts >= ? AND p.ts < ?"
    args: list = [user, start, end]
    if source in ("navidrome", "plex"):
        sql += " AND p.source = ?"
        args.append(source)
    return sql, args


def period(name: str, year: int | None = None) -> tuple[int, int]:
    now = dt.datetime.now(TZ)
    if name == "year":
        y = year or now.year
        return (int(dt.datetime(y, 1, 1, tzinfo=TZ).timestamp()), int(dt.datetime(y + 1, 1, 1, tzinfo=TZ).timestamp()))
    days = {"week": 7, "month": 30, "quarter": 90}.get(name)
    end = int(now.timestamp()) + 1
    return (end - days * 86400, end) if days else (0, end)


def _top(user, start, end, source, group, label_cols, limit=10, extra=""):
    w, a = _where(user, start, end, source)
    return [dict(r) for r in db.q(
        f"SELECT {label_cols}, COUNT(*) plays, SUM({DUR}) secs {BASE}{w} AND {group} != ''{extra} "
        f"GROUP BY {group} ORDER BY plays DESC, secs DESC LIMIT ?", (*a, limit))]


def summary(user: str, start: int, end: int, source: str | None = None) -> dict:
    w, a = _where(user, start, end, source)
    tot = db.q1(f"SELECT COUNT(*) plays, COALESCE(SUM({DUR}),0) secs, COUNT(DISTINCT p.track_key) songs {BASE}{w}", a)
    n_artists = db.q1(f"SELECT COUNT(DISTINCT lower({ART})) n {BASE}{w}{NOT_VA}", a)["n"]
    by_source = {r["source"]: {"plays": r["plays"], "secs": r["secs"]} for r in db.q(
        f"SELECT p.source, COUNT(*) plays, SUM({DUR}) secs {BASE}{w} GROUP BY p.source", a)}
    hours = [0] * 24
    weekdays = [0] * 7
    daily: dict[str, int] = {}
    for r in db.q(f"SELECT p.ts, {DUR} d {BASE}{w}", a):
        t = dt.datetime.fromtimestamp(r["ts"], TZ)
        hours[t.hour] += r["d"]
        weekdays[t.weekday()] += r["d"]
        k = t.strftime("%Y-%m-%d")
        daily[k] = daily.get(k, 0) + r["d"]
    return {
        "plays": tot["plays"], "minutes": round(tot["secs"] / 60), "songs": tot["songs"], "artists": n_artists,
        "by_source": by_source,
        "top_artists": _top(user, start, end, source, f"lower({ART})", f"{ART} name, MAX(t.artist_id) artist_id",
                            extra=NOT_VA),
        "top_tracks": _top(user, start, end, source, "p.track_key",
                           f"p.title name, {ART} artist, MAX(t.album_id) album_id, MAX(t.nd_id) nd_id, "
                           "p.track_key track_key, MAX(t.duration) duration"),
        "top_albums": _top(user, start, end, source, "lower(p.album)",
                           "p.album name, p.artist artist, MAX(t.album_id) album_id"),
        "top_genres": _top(user, start, end, source, "COALESCE(t.genre,'')", "t.genre name", 8),
        "hours": [round(h / 60) for h in hours],
        "weekdays": [round(d / 60) for d in weekdays],
        "daily": [{"day": k, "minutes": round(v / 60)} for k, v in sorted(daily.items())],
    }


def recent(user: str, limit: int = 30) -> list[dict]:
    return [dict(r) for r in db.q(
        f"SELECT p.source, p.ts, {ART} artist, p.title, p.album, t.album_id {BASE} WHERE p.user=? ORDER BY p.ts DESC LIMIT ?",
        (user, limit))]


def years(user: str) -> list[int]:
    rows = db.q("SELECT DISTINCT CAST(strftime('%Y', ts, 'unixepoch') AS INTEGER) y FROM plays WHERE user=? ORDER BY y DESC",
                (user,))
    return [r["y"] for r in rows]


def _persona(hours: list[int]) -> dict:
    buckets = {"Frühaufsteher": range(5, 10), "Tagträumer": range(10, 17),
               "Abendrot-Hörer": range(17, 21), "Nachteule": list(range(21, 24)) + list(range(0, 5))}
    totals = {k: sum(hours[h] for h in v) for k, v in buckets.items()}
    name = max(totals, key=totals.get)
    blurbs = {
        "Frühaufsteher": "Deine Musik ist wach, bevor es alle anderen sind.",
        "Tagträumer": "Der Soundtrack zu deinem Tag, jeden Tag.",
        "Abendrot-Hörer": "Das Beste hebst du dir für den Sonnenuntergang auf.",
        "Nachteule": "Wenn die Stadt schläft, sind deine Kopfhörer auf.",
    }
    peak = max(range(24), key=lambda h: hours[h])
    return {"name": name, "blurb": blurbs[name], "peak_hour": peak}


def _part_of_day(hour: int) -> str:
    return "morning" if 5 <= hour < 12 else "afternoon" if hour < 17 else "evening" if hour < 22 else "night"


def _times(user: str, start: int, end: int, extra: str, args: tuple) -> list[int]:
    w, a = _where(user, start, end, None)
    return [r["ts"] for r in db.q(f"SELECT p.ts {BASE}{w}{extra} ORDER BY p.ts", (*a, *args))]


def _story(ts: list[int]) -> dict:
    """What a set of plays says: first time, favourite month and part of day, days, longest run of weeks."""
    if not ts:
        return {}
    local = [dt.datetime.fromtimestamp(t, TZ) for t in ts]
    months = [0] * 12
    parts: dict[str, int] = {}
    weeks: set[tuple[int, int]] = set()
    for d in local:
        months[d.month - 1] += 1
        parts[_part_of_day(d.hour)] = parts.get(_part_of_day(d.hour), 0) + 1
        weeks.add(d.isocalendar()[:2])
    run = best = 0
    prev = None
    for y, wk in sorted(weeks):
        cur = dt.date.fromisocalendar(y, wk, 1)
        run = run + 1 if prev and (cur - prev).days == 7 else 1
        best = max(best, run)
        prev = cur
    top_month = max(range(12), key=lambda m: months[m])
    return {
        "first_ts": ts[0], "plays": len(ts), "days": len({d.date() for d in local}),
        "top_month": top_month, "top_month_plays": months[top_month],
        "first_month_plays": months[local[0].month - 1],
        "part_of_day": max(parts, key=parts.get), "week_streak": best,
    }


def _time_machine(user: str, year: int) -> list[dict]:
    """Every earlier year with plays: its song, artist and minutes."""
    out = []
    for y in sorted(x for x in years(user) if x < year)[-8:]:
        start, end = period("year", y)
        w, a = _where(user, start, end, None)
        tot = db.q1(f"SELECT COUNT(*) plays, COALESCE(SUM({DUR}),0) secs {BASE}{w}", a)
        if not tot["plays"]:
            continue
        song = db.q1(f"SELECT p.title name, {ART} artist, MAX(t.album_id) album_id, MAX(t.nd_id) nd_id, MAX(t.duration) duration, "
                     f"COUNT(*) plays {BASE}{w} GROUP BY p.track_key ORDER BY plays DESC LIMIT 1", a)
        artist = db.q1(f"SELECT {ART} name, COUNT(*) plays, COUNT(DISTINCT p.track_key) songs {BASE}{w}{NOT_VA} "
                       f"GROUP BY lower({ART}) ORDER BY plays DESC LIMIT 1", a)
        out.append({"year": y, "minutes": round(tot["secs"] / 60), "plays": tot["plays"],
                    "song": dict(song) if song else None, "artist": dict(artist) if artist else None})
    return out


def rewind(user: str, year: int) -> dict:
    start, end = period("year", year)
    s = summary(user, start, end)
    if not s["plays"]:
        return {"year": year, "empty": True}
    w, a = _where(user, start, end, None)
    # artists heard for the very first time this year
    new_artists = db.q(
        f"SELECT {ART} name, COUNT(*) plays {BASE}{w}{NOT_VA} AND lower({ART}) NOT IN "
        f"(SELECT DISTINCT lower({ART}) {BASE} WHERE p.user=? AND p.ts < ?) "
        f"GROUP BY lower({ART}) ORDER BY plays DESC LIMIT 5", (*a, user, start))
    first = db.q1(f"SELECT p.title, p.artist, p.ts, t.album_id {BASE}{w} ORDER BY p.ts ASC LIMIT 1", a)
    busiest = max(s["daily"], key=lambda d: d["minutes"]) if s["daily"] else None
    # longest run of consecutive listening days
    days = sorted(dt.date.fromisoformat(d["day"]) for d in s["daily"])
    streak = best = 1 if days else 0
    for prev, cur in zip(days, days[1:]):
        streak = streak + 1 if (cur - prev).days == 1 else 1
        best = max(best, streak)
    months = [0] * 12
    for d in s["daily"]:
        months[int(d["day"][5:7]) - 1] += d["minutes"]
    top_track = s["top_tracks"][0] if s["top_tracks"] else None
    top_track_first = None
    if top_track:
        r = db.q1(f"SELECT MIN(p.ts) ts {BASE}{w} AND p.track_key = ?", (*a, top_track["track_key"]))
        top_track_first = r["ts"] if r else None
    persona = _persona(s["hours"])
    best_month = max(range(12), key=lambda m: months[m])
    age = _musical_age(user, start, end, year)
    top_genres = [g for g in s["top_genres"] if g["name"]][:5]
    new_artists = [dict(r) for r in new_artists]

    counts = db.q1(f"SELECT COUNT(DISTINCT NULLIF(t.genre,'')) genres, COUNT(DISTINCT NULLIF(lower(p.album),'')) albums {BASE}{w}", a)
    # how you listen: loyal (the same songs again and again) or exploring (songs new to you)
    per_song = db.q(f"SELECT p.track_key k, COUNT(*) n, MIN(p.ts) first {BASE}{w} GROUP BY p.track_key", a)
    heard_before = {r["k"] for r in db.q(
        "SELECT DISTINCT track_key k FROM plays WHERE user=? AND ts < ?", (user, start))}
    repeat_plays = sum(r["n"] for r in per_song if r["n"] >= 5)
    new_plays = sum(r["n"] for r in per_song if r["k"] not in heard_before)
    status = {"repeat_share": round(repeat_plays / s["plays"] * 100), "new_share": round(new_plays / s["plays"] * 100),
              "new_songs": sum(1 for r in per_song if r["k"] not in heard_before)}
    top_tracks = [{**t, "story": _story(_times(user, start, end, " AND p.track_key = ?", (t["track_key"],)))}
                  for t in s["top_tracks"][:5]]
    top_albums = [{**al, "story": _story(_times(user, start, end, " AND lower(p.album) = lower(?)", (al["name"],)))}
                  for al in s["top_albums"][:5]]
    top_artists = []
    for ar in s["top_artists"][:5]:
        x = f" AND lower({ART}) = lower(?)"
        song = db.q1(f"SELECT p.title name, COUNT(*) plays {BASE}{w}{x} GROUP BY p.track_key ORDER BY plays DESC LIMIT 1", (*a, ar["name"]))
        n = db.q1(f"SELECT COUNT(DISTINCT p.track_key) songs {BASE}{w}{x}", (*a, ar["name"]))
        top_artists.append({**ar, "story": {**_story(_times(user, start, end, x, (ar["name"],))),
                                            "songs": n["songs"] if n else 0, "top_song": dict(song) if song else None,
                                            "share": round((ar.get("secs") or 0) / max(1, s["minutes"] * 60) * 100)}})
    playlist_ids = [r["nd_id"] for r in db.q(
        f"SELECT MAX(t.nd_id) nd_id, COUNT(*) plays {BASE}{w} AND t.nd_id IS NOT NULL "
        f"GROUP BY p.track_key ORDER BY plays DESC LIMIT 50", a)]
    machine = _time_machine(user, year)
    # the wall of covers the song countdown flies through: the year's songs, most played first
    wall = [r["album_id"] for r in db.q(
        f"SELECT t.album_id, COUNT(*) plays {BASE}{w} AND t.album_id IS NOT NULL AND t.album_id != '' "
        f"GROUP BY t.album_id ORDER BY plays DESC LIMIT 90", a)]
    first_song = db.q1(f"SELECT p.title, {ART} artist, t.nd_id, t.duration, t.album_id {BASE}{w} AND t.nd_id IS NOT NULL "
                       "ORDER BY p.ts ASC LIMIT 1", a)

    # one song from the library behind each slide; no song is used twice
    def picks(extra: str = "", args: tuple = (), n: int = 8) -> list[dict]:
        return [dict(r) for r in db.q(
            f"SELECT p.title, {ART} artist, t.nd_id, t.duration, t.album_id, COUNT(*) plays {BASE}{w} "
            f"AND t.nd_id IS NOT NULL {extra} GROUP BY p.track_key ORDER BY plays DESC LIMIT ?", (*a, *args, n))]

    tops = picks(n=40)
    artists = s["top_artists"]
    exact = [(f"song-{i + 1}", t) for i, t in enumerate(tops[:5])] + \
        [(f"year-{m['year']}", m["song"]) for m in machine if m.get("song") and m["song"].get("nd_id")]
    if first_song:
        exact.insert(0, ("first-song", dict(first_song)))
    wants: list[tuple[str, list[dict]]] = [  # most telling slides choose first
        ("top-song", tops[:1]),
        ("top-artist", picks(f" AND lower({ART}) = lower(?)", (artists[0]["name"],)) if artists else []),
        ("genre", picks(" AND t.genre = ?", (top_genres[0]["name"],)) if top_genres else []),
        ("musical-age", picks(" AND t.year >= ? AND t.year < ?", (age["era"], age["era"] + 10)) if age.get("era") else []),
        ("discoveries", picks(f" AND lower({ART}) = lower(?)", (new_artists[0]["name"],)) if new_artists else []),
        ("persona", picks(" AND CAST(strftime('%H', p.ts, 'unixepoch', 'localtime') AS INTEGER) = ?", (persona["peak_hour"],))),
        ("months", picks(" AND CAST(strftime('%m', p.ts, 'unixepoch', 'localtime') AS INTEGER) = ?", (best_month + 1,))),
        ("top-songs", tops[1:5]),
        ("top-artists", picks(f" AND lower({ART}) = lower(?)", (artists[1]["name"],)) if len(artists) > 1 else []),
        ("albums", picks(" AND lower(p.album) = lower(?)", (s["top_albums"][0]["name"],)) if s["top_albums"] else []),
        ("status", []), ("songs", []), ("time-machine", []),
        ("intro", []), ("minutes", []), ("sources", []), ("summary", []),
    ]
    # rows you can tap (genres, albums, artists) play their own most played song, repeats allowed
    for i, g in enumerate(top_genres[:5]):
        exact += [(f"genre-{i + 1}", p) for p in picks(" AND t.genre = ?", (g["name"],), n=1)]
    for i, al in enumerate(s["top_albums"][:5]):
        exact += [(f"album-{i + 1}", p) for p in picks(" AND lower(p.album) = lower(?)", (al["name"],), n=1)]
    for i, ar in enumerate(artists[:5]):
        exact += [(f"artist-{i + 1}", p) for p in picks(f" AND lower({ART}) = lower(?)", (ar["name"],), n=1)]
    used: set[str] = set()
    soundtrack: dict[str, dict] = {}
    keys = ("title", "artist", "nd_id", "duration", "album_id")
    for slide, t in exact:  # slides about one song play that song
        soundtrack[slide] = {k: t.get(k) for k in keys}
        soundtrack[slide]["title"] = t.get("title") or t.get("name")
        used.add(t["nd_id"])
    for slide, cands in wants:
        for t in [*cands, *tops]:  # fall back to any other top song not heard yet
            if t["nd_id"] not in used:
                used.add(t["nd_id"])
                soundtrack[slide] = {k: t[k] for k in keys}
                break

    return {
        "year": year, "empty": False,
        "minutes": s["minutes"], "plays": s["plays"], "songs": s["songs"], "artists": s["artists"],
        "days_listened": len(days), "streak": best,
        "top_artists": top_artists, "top_tracks": top_tracks, "top_albums": top_albums,
        "genres_count": counts["genres"], "albums_count": counts["albums"], "status": status,
        "time_machine": machine, "playlist_ids": playlist_ids, "wall": wall,
        "top_genres": top_genres, "persona": persona, "hours": s["hours"], "months": months, "best_month": best_month,
        "busiest_day": busiest, "first_play": dict(first) if first else None,
        "new_artists": new_artists, "by_source": s["by_source"],
        "top_track_first_ts": top_track_first, "musical_age": age,
        "soundtrack": soundtrack,
    }


# Listening age: people tend to love the music of their late teens most ("reminiscence bump").
# Like Spotify, the age comes from the era you play *more than listeners in general*: each
# five-year window of release dates is compared with a typical listener, who mostly plays recent
# music (their share of a release year falls by e every 9 years back). The window that stands out
# most (weighted by how much of your listening it holds, at least 6 %) is your era, seen from 17.
BUMP_AGE = 17
TYPICAL_DECAY = 9.0
MIN_SHARE = 0.06


def _typical_share(y0: int, y1: int, year: int) -> float:
    import math
    w = lambda y: math.exp(-(year - y) / TYPICAL_DECAY)
    total = sum(w(y) for y in range(1900, year + 1))
    return sum(w(y) for y in range(y0, y1 + 1)) / total


def _era_name(center: int) -> str:
    part = center % 10
    return f"{'early' if part <= 3 else 'mid' if part <= 6 else 'late'} {center // 10 * 10 % 100:02d}s"


def _musical_age(user: str, start: int, end: int, year: int, detail: bool = True) -> dict:
    w, a = _where(user, start, end, None)
    rows = db.q(f"SELECT t.year y, COUNT(*) n {BASE}{w} AND t.year > 1900 AND t.year <= ? GROUP BY t.year ORDER BY t.year",
                (*a, year))
    total = sum(r["n"] for r in rows)
    if total < 20:
        return {}
    import math
    by_year = {r["y"]: r["n"] for r in rows}
    lo, hi = rows[0]["y"], rows[-1]["y"]
    best_start, best_score, best = lo, -1.0, 0
    most_start, most = lo, -1
    for y0 in range(lo, max(lo, hi - 4) + 1):
        n = sum(by_year.get(y, 0) for y in range(y0, y0 + 5))
        if n > most:
            most_start, most = y0, n
        share = n / total
        if share < MIN_SHARE:
            continue
        lift = share / max(1e-9, _typical_share(y0, y0 + 4, year))
        score = share * math.log(max(lift, 1.0))
        if score > best_score:
            best_start, best_score, best = y0, score, n
    if best_score <= 0:  # nothing stands out: the window played most
        best_start, best = most_start, most
    center = best_start + 2
    acc, median = 0, rows[-1]["y"]
    for r in rows:
        acc += r["n"]
        if acc >= total / 2:
            median = r["y"]
            break
    age = max(10, min(99, year - center + BUMP_AGE))
    out = {"age": age, "center_year": center, "era_name": _era_name(center), "median_year": median,
           "era": center // 10 * 10, "window_share": round(best / total * 100)}
    if not detail:
        return out
    decades: dict[int, int] = {}
    for r in rows:
        d = r["y"] // 10 * 10
        decades[d] = decades.get(d, 0) + r["n"]
    oldest = db.q1(f"SELECT p.title, {ART} artist, t.year, t.album_id {BASE}{w} AND t.year > 1900 "
                   "ORDER BY t.year ASC, p.ts ASC LIMIT 1", a)
    ps, pe = period("year", year - 1)
    before = _musical_age(user, ps, pe, year - 1, detail=False)
    return {
        **out, "coverage": round(total / max(1, _count(w, a)) * 100),
        "decades": [{"decade": d, "plays": n} for d, n in sorted(decades.items())],
        "oldest": dict(oldest) if oldest else None,
        "last_year": before.get("age"),
    }


def _count(w: str, a: list) -> int:
    return db.q1(f"SELECT COUNT(*) n {BASE}{w}", a)["n"]
