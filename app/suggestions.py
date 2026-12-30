"""Songs to get: what the listener would like that is not in the library yet.

The Tonearm engine ranks them (what public playlists put next to the listener's favourites); here
each one is matched to a Spotify (else Deezer) track, so it can be downloaded with one tap,
or automatically: a number per week into the listener's "Tonearm Discoveries" playlist.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx

from . import catalog, db, downloader, importer
from .config import settings

log = logging.getLogger("musichub.suggestions")
_http = httpx.AsyncClient(timeout=httpx.Timeout(90, connect=8))
_cache: dict[str, tuple[float, list[dict]]] = {}
PLAYLIST = "Tonearm Discoveries"


async def _engine_outside(cred: dict, n: int) -> list[dict]:
    if not settings.engine_url:
        raise RuntimeError("no recommendation engine configured (ENGINE_URL)")
    r = await _http.get(f"{settings.engine_url}/v1/outside", params={"n": n},
                        headers={"X-Subsonic-U": cred["u"], "X-Subsonic-T": cred["t"], "X-Subsonic-S": cred["s"]})
    r.raise_for_status()
    return r.json().get("suggestions") or []


async def _spotify(s: dict) -> dict | None:
    want_a, want_t = db.norm(db.primary_artist(s["artist"])), db.norm(s["title"])
    for q in (f'track:"{s["title"]}" artist:"{s["artist"]}"', f'{s["artist"]} {s["title"]}'):
        try:
            res, _ = await catalog.search(q, "track", 5)
        except Exception:
            continue
        for t in res.get("tracks") or []:
            if db.norm(db.primary_artist(t.get("artists", ""))) == want_a and db.norm(t.get("name", "")) == want_t:
                return t
        for t in res.get("tracks") or []:  # same artist, title a little different ("- Remastered")
            if db.norm(db.primary_artist(t.get("artists", ""))) == want_a and want_t in db.norm(t.get("name", "")):
                return t
    return None


def _remember(user: str, items: list[dict]) -> None:
    """The engine offers other songs every time, so keep what a page may still be showing."""
    new = {s["spotify_id"]: s for s in items}
    old = {k: v for k, v in _offered(user).items() if k not in new}
    db.kv_set(f"offered:{user}", json.dumps(dict([*old.items(), *new.items()][-300:])))


def _offered(user: str) -> dict[str, dict]:
    return json.loads(db.kv_get(f"offered:{user}") or "{}")


async def suggestions(user: str, cred: dict, n: int = 30, fresh: bool = False) -> list[dict]:
    hit = _cache.get(user)
    if hit and not fresh and time.time() - hit[0] < 6 * 3600:
        out = hit[1]
    else:
        raw = await _engine_outside(cred, n + 15)
        sem = asyncio.Semaphore(6)

        async def one(s: dict):
            async with sem:
                return s, await _spotify(s)
        out = []
        for s, t in await asyncio.gather(*(one(s) for s in raw)):
            if t:
                out.append({**s, "spotify_id": t["spotify_id"], "name": t.get("name"), "artists": t.get("artists"),
                            "album_name": t.get("album_name"), "images": t.get("images"),
                            "duration_ms": t.get("duration_ms")})
        _cache[user] = (time.time(), out)
        _remember(user, out)
    for s in out:
        s["download"] = downloader.existing(s["spotify_id"])
    return out[:n]


def _as_tracks(items: list[dict]) -> list[dict]:
    return [{"spotify_id": s["spotify_id"], "title": s.get("name") or s["title"], "artist": s.get("artists") or s["artist"],
             "album": s.get("album_name") or "", "image": s.get("images") or "",
             "duration": int((s.get("duration_ms") or 0) / 1000)} for s in items]


async def _discoveries_playlist(user: str, cred: dict) -> str:
    """The listener's "Tonearm Discoveries" playlist (created once, reused)."""
    key = f"discoveries:{user}"
    pid = db.kv_get(key)
    if pid:
        try:
            await importer._as_user(cred, "getPlaylist", [("id", pid)])
            return pid
        except Exception:
            pass  # deleted meanwhile
    pid = await importer._create_playlist(cred, PLAYLIST, [])
    db.kv_set(key, pid)
    return pid


async def download(user: str, cred: dict, spotify_ids: list[str]) -> dict:
    """Get these suggestions into the library and into the Discoveries playlist."""
    offered = _offered(user)
    items = [offered[i] for i in dict.fromkeys(spotify_ids) if i in offered]
    if not items:
        raise ValueError("nothing to download")
    pid = await _discoveries_playlist(user, cred)
    return await importer.start_tracks(user, cred, f"discoveries-{int(time.time())}", PLAYLIST, "", _as_tracks(items), playlist_id=pid)


# ------------------------------------------------------------------ automatic, weekly
def auto_get(user: str) -> dict:
    raw = db.kv_get(f"auto:{user}")
    d = json.loads(raw) if raw else {}
    return {"per_week": d.get("per_week", 0), "last": d.get("last")}


def auto_set(user: str, cred: dict, per_week: int) -> dict:
    d = json.loads(db.kv_get(f"auto:{user}") or "{}")
    d.update(per_week=max(0, min(per_week, 50)), cred=cred if per_week else None)
    db.kv_set(f"auto:{user}", json.dumps(d))
    return auto_get(user)


async def auto_run() -> None:
    for r in db.q("SELECT k, v FROM kv WHERE k LIKE 'auto:%'"):
        user = r["k"][5:]
        d = json.loads(r["v"])
        if not d.get("per_week") or not d.get("cred") or time.time() - (d.get("last") or 0) < 7 * 86400:
            continue
        cred = d["cred"]
        if not await importer.check_cred(cred):
            log.warning("auto discoveries for %s: stored credentials no longer work", user)
            continue
        fresh = [s for s in await suggestions(user, cred, 60, fresh=True) if not s.get("download")]
        pick = fresh[: d["per_week"]]
        if pick:
            pid = await _discoveries_playlist(user, cred)
            await importer.start_tracks(user, cred, f"auto-{int(time.time())}", PLAYLIST, "", _as_tracks(pick), playlist_id=pid)
            log.info("auto discoveries for %s: %d songs", user, len(pick))
        d["last"] = time.time()
        db.kv_set(r["k"], json.dumps(d))
