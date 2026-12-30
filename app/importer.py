"""Spotify playlist imports.

An import makes a Navidrome playlist for the user straight away with every song already in the
library, then downloads the missing ones one after another (a few at a time, in playlist order)
and rewrites the playlist as each one arrives, so it fills up step by step in the right order.
It runs here, so it carries on when the app is closed.

The playlist is written with the user's own Subsonic token (sent by the app when the import is
started); the token is dropped once the import is finished.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import time
from urllib.parse import urlencode

import httpx

from . import catalog, db, downloader, libindex, navidrome
from .config import settings

log = logging.getLogger("musichub.importer")
IN_FLIGHT = 2          # downloads per import at once
SCAN_GRACE = 6 * 60    # how long a finished download may take to show up in Navidrome
_wake = asyncio.Event()
_http = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=8))

SCHEMA = """
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY, user TEXT NOT NULL, source_id TEXT NOT NULL, name TEXT, image TEXT,
    nd_playlist TEXT, cred TEXT, status TEXT NOT NULL,     -- running | done | failed | cancelled
    message TEXT, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS import_tracks (
    import_id INTEGER NOT NULL, pos INTEGER NOT NULL, spotify_id TEXT NOT NULL,
    title TEXT, artist TEXT, album TEXT, image TEXT, duration INTEGER,
    nd_id TEXT, download_id INTEGER, done_at REAL,
    state TEXT NOT NULL,                                     -- queued | downloading | ready | missing
    PRIMARY KEY (import_id, pos)
);
"""


def init() -> None:
    c = db.conn()
    c.executescript(SCHEMA)
    if "mode" not in {r[1] for r in c.execute("PRAGMA table_info(imports)")}:
        # replace: the playlist mirrors the source in order; append: songs are added as they arrive
        c.execute("ALTER TABLE imports ADD COLUMN mode TEXT NOT NULL DEFAULT 'replace'")


# ------------------------------------------------------------------ Spotify side
PLAYLIST_TTL = 15 * 60


PREVIEW_MAX = 100  # the embed page lists at most this many songs
_previews: dict[str, tuple[float, dict]] = {}


def parse_embed(page: str, source_id: str) -> dict:
    """The playlist in Spotify's embed page (no album names or covers per song)."""
    e = catalog.parse(page)
    tracks = [{
        "spotify_id": t["uri"].rsplit(":", 1)[-1], "title": t.get("title") or "",
        "artist": (t.get("subtitle") or "").replace("\u00a0", " "),
        "album": "", "image": "", "duration": int((t.get("duration") or 0) / 1000),
    } for t in e.get("trackList") or [] if (t.get("uri") or "").startswith("spotify:track:")]
    cover = ((e.get("coverArt") or {}).get("sources") or [{}])[0].get("url") or ""
    return {"id": source_id, "name": e.get("name") or e.get("title") or "Spotify playlist",
            "owner": e.get("subtitle") or "", "image": cover, "description": "", "tracks": tracks,
            "partial": len(e.get("trackList") or []) >= PREVIEW_MAX}


async def preview(source_id: str) -> dict:
    """Name, cover and songs from Spotify's public embed page (at most PREVIEW_MAX songs)."""
    old = _previews.get(source_id)
    if old and time.time() - old[0] < PLAYLIST_TTL:
        return copy.deepcopy(old[1])
    r = await _http.get(f"https://open.spotify.com/embed/playlist/{source_id}", timeout=8)
    r.raise_for_status()
    pl = parse_embed(r.text, source_id)
    if not pl["tracks"]:
        raise ValueError("Spotify shows no songs for this playlist")
    if len(_previews) >= 100:
        del _previews[min(_previews, key=lambda k: _previews[k][0])]
    _previews[source_id] = (time.time(), pl)
    return copy.deepcopy(pl)


async def playlist(source_id: str, fresh: bool = False) -> dict:
    if fresh:
        _previews.pop(source_id, None)
    return await preview(source_id)


async def find_in_library(artist: str, title: str) -> str | None:
    try:
        res = await navidrome.search(f"{db.primary_artist(artist)} {title}", songs=15, albums=0, artists=0)
    except Exception:
        return None
    hit = db.best_song(res.get("song") or [], artist, title)
    return hit["id"] if hit else None


async def match_all(tracks: list[dict]) -> list[str | None]:
    """Each track's library song, from the library index (one search per track as a fallback
    when the index cannot be built)."""
    try:
        out = []
        for t in tracks:
            hit = await libindex.find(t["artist"], t["title"])
            out.append(hit["id"] if hit else None)
        return out
    except Exception:
        log.exception("library index unavailable, searching one by one")
    sem = asyncio.Semaphore(8)

    async def one(t: dict) -> str | None:
        async with sem:
            return await find_in_library(t["artist"], t["title"])
    return await asyncio.gather(*(one(t) for t in tracks))


# ------------------------------------------------------------------ Navidrome as the user
def _user_params(cred: dict) -> list[tuple[str, str]]:
    return [("u", cred["u"]), ("t", cred["t"]), ("s", cred["s"]), ("v", "1.16.1"), ("c", "musichub"), ("f", "json")]


async def _as_user(cred: dict, endpoint: str, params: list[tuple[str, str]]) -> dict:
    # form POST (OpenSubsonic "formPost") keeps long song lists out of the URL
    r = await _http.post(f"{settings.nd_url}/rest/{endpoint}", content=urlencode(_user_params(cred) + params),
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
    r.raise_for_status()
    body = r.json().get("subsonic-response", {})
    if body.get("status") != "ok":
        raise navidrome.NavidromeError((body.get("error") or {}).get("message", "navidrome error"))
    return body


async def check_cred(cred: dict) -> bool:
    try:
        await _as_user(cred, "ping", [])
        return True
    except Exception:
        return False


_cred_ok: dict[str, tuple[float, tuple[str, bool]]] = {}


async def cred_user(cred: dict) -> tuple[str, bool] | None:
    """(user, admin) when Navidrome accepts this Subsonic token (remembered for 10 minutes)."""
    key = hashlib.sha256(json.dumps(cred, sort_keys=True).encode()).hexdigest()
    hit = _cred_ok.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        u = (await _as_user(cred, "getUser", [("username", cred["u"])])).get("user") or {}
    except navidrome.NavidromeError:
        return None
    except Exception as e:
        log.warning("could not check a Subsonic token with Navidrome: %s", e)
        return None
    if not u.get("username"):
        return None
    if len(_cred_ok) > 500:
        _cred_ok.clear()
    _cred_ok[key] = (time.time() + 600, (u["username"], bool(u.get("adminRole"))))
    return _cred_ok[key][1]


async def _write_playlist(imp: dict, ids: list[str]) -> None:
    cred = json.loads(imp["cred"] or "{}")
    params = [("playlistId", imp["nd_playlist"])] + [("songId", i) for i in ids]
    await _as_user(cred, "createPlaylist", params)  # with playlistId: replaces the song list, in order


# ------------------------------------------------------------------ starting + reading imports
async def start(user: str, cred: dict, source_id: str) -> dict:
    old = db.q1("SELECT id FROM imports WHERE user=? AND source_id=? AND status='running'", (user, source_id))
    if old:
        return get(old["id"], user)
    pl = await playlist(source_id)
    if not pl["tracks"]:
        raise ValueError("this playlist has no songs Music Hub can see")
    return await start_tracks(user, cred, source_id, pl["name"], pl["image"], pl["tracks"])


async def _create_playlist(cred: dict, name: str, ids: list[str]) -> str:
    body = await _as_user(cred, "createPlaylist", [("name", name)] + [("songId", i) for i in ids])
    nd_playlist = (body.get("playlist") or {}).get("id")
    if not nd_playlist:  # older servers answer without the playlist: look it up by name
        lists = (await _as_user(cred, "getPlaylists", [])).get("playlists", {}).get("playlist") or []
        mine = [p for p in lists if p.get("name") == name]
        nd_playlist = mine[-1]["id"] if mine else None
    if not nd_playlist:
        raise ValueError("Navidrome did not create the playlist")
    return nd_playlist


async def start_tracks(user: str, cred: dict, source_id: str, name: str, image: str, tracks: list[dict],
                       playlist_id: str | None = None) -> dict:
    """Import a list of Spotify tracks. Without playlist_id a new playlist mirrors them in order;
    with one, the songs are appended to that playlist as they arrive."""
    ids = await match_all(tracks)
    mode = "append" if playlist_id else "replace"
    if playlist_id:
        present = [i for i in ids if i]
        if present:
            await _as_user(cred, "updatePlaylist", [("playlistId", playlist_id)] + [("songIdToAdd", i) for i in present])
        nd_playlist = playlist_id
    else:
        nd_playlist = await _create_playlist(cred, name, [i for i in ids if i])
    now = time.time()
    missing = sum(1 for i in ids if not i)
    imp_id = db.ex("INSERT INTO imports(user,source_id,name,image,nd_playlist,cred,status,message,created,updated,mode) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (user, source_id, name, image, nd_playlist, json.dumps(cred),
                    "running" if missing else "done", f"{len(ids) - missing} of {len(ids)} already in the library",
                    now, now, mode))
    with db.tx() as c:
        for pos, (t, nd) in enumerate(zip(tracks, ids)):
            c.execute("INSERT INTO import_tracks(import_id,pos,spotify_id,title,artist,album,image,duration,nd_id,state) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (imp_id, pos, t["spotify_id"], t["title"], t["artist"], t.get("album") or "", t.get("image") or "",
                       t.get("duration") or 0, nd, "ready" if nd else "queued"))
    if not missing:
        db.ex("UPDATE imports SET cred=NULL WHERE id=?", (imp_id,))
    _wake.set()
    return get(imp_id, user)


def _summary(r) -> dict:
    counts = {x["state"]: x["n"] for x in db.q(
        "SELECT state, COUNT(*) n FROM import_tracks WHERE import_id=? GROUP BY state", (r["id"],))}
    total = sum(counts.values())
    return {"id": r["id"], "name": r["name"], "image": r["image"], "source_id": r["source_id"],
            "playlist_id": r["nd_playlist"], "status": r["status"], "message": r["message"],
            "total": total, "ready": counts.get("ready", 0), "missing": counts.get("missing", 0),
            "downloading": counts.get("downloading", 0), "queued": counts.get("queued", 0),
            "created": r["created"], "updated": r["updated"]}


def get(imp_id: int, user: str) -> dict:
    r = db.q1("SELECT * FROM imports WHERE id=? AND user=?", (imp_id, user))
    if not r:
        raise KeyError(imp_id)
    out = _summary(r)
    out["tracks"] = [dict(t) for t in db.q(
        "SELECT pos, spotify_id, title, artist, album, image, duration, nd_id, state FROM import_tracks "
        "WHERE import_id=? ORDER BY pos", (imp_id,))]
    return out


def listing(user: str) -> list[dict]:
    return [_summary(r) for r in db.q("SELECT * FROM imports WHERE user=? ORDER BY id DESC LIMIT 30", (user,))]


def cancel(imp_id: int, user: str) -> None:
    db.ex("UPDATE imports SET status='cancelled', cred=NULL, updated=? WHERE id=? AND user=? AND status='running'",
          (time.time(), imp_id, user))


# ------------------------------------------------------------------ the loop
async def _advance(imp: dict) -> None:
    tracks = [dict(t) for t in db.q("SELECT * FROM import_tracks WHERE import_id=? ORDER BY pos", (imp["id"],))]
    now = time.time()
    newly_ready = False
    arrived: list[str] = []
    for t in tracks:
        if t["state"] != "downloading":
            continue
        row = db.q1("SELECT status, updated FROM downloads WHERE id=?", (t["download_id"],))
        if row is None or row["status"] == "failed":
            db.ex("UPDATE import_tracks SET state='missing' WHERE import_id=? AND pos=?", (imp["id"], t["pos"]))
            t["state"] = "missing"
        elif row["status"] == "done":
            nd = await find_in_library(t["artist"], t["title"])
            if nd:
                db.ex("UPDATE import_tracks SET state='ready', nd_id=? WHERE import_id=? AND pos=?", (nd, imp["id"], t["pos"]))
                t.update(state="ready", nd_id=nd)
                newly_ready = True
                arrived.append(nd)
            elif now - (row["updated"] or now) > SCAN_GRACE:
                db.ex("UPDATE import_tracks SET state='missing' WHERE import_id=? AND pos=?", (imp["id"], t["pos"]))
                t["state"] = "missing"
    # start the next downloads, in playlist order
    in_flight = sum(1 for t in tracks if t["state"] == "downloading")
    for t in tracks:
        if in_flight >= IN_FLIGHT:
            break
        if t["state"] != "queued":
            continue
        # it may have arrived meanwhile (another import, a manual download)
        nd = await find_in_library(t["artist"], t["title"])
        if nd:
            db.ex("UPDATE import_tracks SET state='ready', nd_id=? WHERE import_id=? AND pos=?", (nd, imp["id"], t["pos"]))
            t.update(state="ready", nd_id=nd)
            newly_ready = True
            arrived.append(nd)
            continue
        try:
            d = downloader.enqueue(imp["user"], "track", t["spotify_id"], t["title"], t["artist"], t["image"])
        except ValueError:  # downloads are switched off: the playlist has what the library has
            db.ex("UPDATE import_tracks SET state='missing' WHERE import_id=? AND pos=?", (imp["id"], t["pos"]))
            t["state"] = "missing"
            continue
        db.ex("UPDATE import_tracks SET state='downloading', download_id=? WHERE import_id=? AND pos=?",
              (d["id"], imp["id"], t["pos"]))
        t["state"] = "downloading"
        in_flight += 1
    if newly_ready and imp.get("mode") == "append":
        cred = json.loads(imp["cred"] or "{}")
        await _as_user(cred, "updatePlaylist", [("playlistId", imp["nd_playlist"])] + [("songIdToAdd", i) for i in arrived])
    elif newly_ready:
        await _write_playlist(imp, [t["nd_id"] for t in tracks if t["state"] == "ready" and t["nd_id"]])
    ready = sum(1 for t in tracks if t["state"] == "ready")
    left = sum(1 for t in tracks if t["state"] in ("queued", "downloading"))
    missing = sum(1 for t in tracks if t["state"] == "missing")
    msg = f"{ready} of {len(tracks)} in the playlist" + (f", {missing} not found" if missing else "")
    if left == 0:
        db.ex("UPDATE imports SET status='done', cred=NULL, message=?, updated=? WHERE id=?", (msg, now, imp["id"]))
    else:
        db.ex("UPDATE imports SET message=?, updated=? WHERE id=?", (msg, now, imp["id"]))


async def run_forever() -> None:
    from . import suggestions  # noqa: avoid an import cycle at module load
    last_auto = 0.0
    while True:
        if time.time() - last_auto > 3600:
            last_auto = time.time()
            try:
                await suggestions.auto_run()
            except Exception:
                log.exception("auto discoveries")
        for imp in [dict(r) for r in db.q("SELECT * FROM imports WHERE status='running' ORDER BY id")]:
            try:
                await _advance(imp)
            except navidrome.NavidromeError as e:
                log.warning("import %s: %s", imp["id"], e)
                db.ex("UPDATE imports SET status='failed', cred=NULL, message=?, updated=? WHERE id=?",
                      (f"Navidrome: {e}", time.time(), imp["id"]))
            except Exception:
                log.exception("import %s", imp["id"])
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), timeout=8)
        except asyncio.TimeoutError:
            pass


def cred_from_headers(headers) -> dict | None:
    u, t, s = (headers.get(f"x-subsonic-{k}") for k in ("u", "t", "s"))
    return {"u": u, "t": t, "s": s} if u and t and s else None

