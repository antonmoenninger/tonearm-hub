"""Looking songs up in Deezer's public search.

`details` turns a download request (a Spotify or Deezer id) into what a downloader needs to find
and tag the songs: Spotify's public embed page and Deezer's API, neither of which needs a key.
"""
from __future__ import annotations

import html
import json
import logging
import re

import httpx

from . import db, deezer

log = logging.getLogger("musichub.catalog")
_http = httpx.AsyncClient(timeout=httpx.Timeout(12, connect=6), follow_redirects=True)
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


async def search(q: str, types: str = "track,album", limit: int = 12) -> tuple[dict, str]:
    """(results, "deezer")"""
    return await deezer.search(q, limit), "deezer"


async def embed(kind: str, ref: str) -> dict:
    """The entity in Spotify's public embed page (track, album or playlist)."""
    r = await _http.get(f"https://open.spotify.com/embed/{kind}/{ref}")
    r.raise_for_status()
    return parse(r.text)


def parse(page: str) -> dict:
    m = _NEXT_DATA.search(page)
    if not m:
        raise ValueError("Spotify's embed page has no data")
    return json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]


def _image(e: dict) -> str:
    imgs = (e.get("visualIdentity") or {}).get("image") or (e.get("coverArt") or {}).get("sources") or []
    return max(imgs, key=lambda i: i.get("maxWidth") or i.get("width") or 0).get("url", "") if imgs else ""


def _split(names: str) -> list[str]:
    return [a.strip() for a in re.split(r",\s+|;\s*", names.replace("\u00a0", " ")) if a.strip()]


def _song(title: str, artists: list[str], **kw) -> dict:
    return {"title": html.unescape(title or ""), "artists": artists, "album": "", "album_artist": "", "duration": 0,
            "track": 0, "disc": 0, "year": "", "cover": "", **{k: v for k, v in kw.items() if v}}


def _from_deezer(t: dict, album: dict | None = None) -> dict:
    al = album or t.get("album") or {}
    names = [c["name"] for c in t.get("contributors") or [] if c.get("name")] or [(t.get("artist") or {}).get("name", "")]
    return _song(t.get("title", ""), names, album=al.get("title"),
                 album_artist=(al.get("artist") or t.get("artist") or {}).get("name"), duration=int(t.get("duration") or 0),
                 track=t.get("track_position"), disc=t.get("disk_number"),
                 year=(t.get("release_date") or al.get("release_date") or "")[:4], cover=al.get("cover_xl") or al.get("cover_big"))


async def _enrich(s: dict) -> dict:
    """Spotify's page has no album for a song: take it from the same recording on Deezer."""
    try:
        found = await deezer.get("/search/track", q=f'artist:"{s["artists"][0]}" track:"{s["title"]}"', limit=8)
        for t in found:
            if (db.norm(t.get("title", "")) == db.norm(s["title"])
                    and db.norm((t.get("artist") or {}).get("name", "")) == db.norm(s["artists"][0])
                    and abs(int(t.get("duration") or 0) - s["duration"]) <= 3):
                d = _from_deezer(await deezer.one(f"/track/{t['id']}"))
                return {**s, **{k: d[k] for k in ("album", "album_artist", "track", "disc") if d[k]},
                        "year": s["year"] or d["year"], "cover": s["cover"] or d["cover"]}
    except Exception as e:
        log.info("no album for %s: %s", s["title"], e)
    return s


async def details(kind: str, ref: str, title: str = "", artist: str = "", image: str = "") -> list[dict]:
    """The songs behind a download request, with tags."""
    if ref.startswith(deezer.PREFIX):
        n = ref.removeprefix(deezer.PREFIX)
        if kind == "track":
            return [_from_deezer(await deezer.one(f"/track/{n}"))]
        al = await deezer.one(f"/album/{n}")
        return [_from_deezer(t, al) for t in await deezer.get(f"/album/{n}/tracks", limit=200)]
    try:
        e = await embed(kind, ref)
    except Exception as x:
        if kind != "track" or not (title and artist):
            raise
        log.info("Spotify page for %s: %s", ref, x)
        return [await _enrich(_song(title, _split(artist), cover=image))]
    year = ((e.get("releaseDate") or {}).get("isoString") or "")[:4]
    if kind == "track":
        return [await _enrich(_song(e.get("title") or title, [a["name"] for a in e.get("artists") or []] or _split(artist),
                                    duration=round((e.get("duration") or 0) / 1000), year=year, cover=_image(e) or image))]
    owner = _split(e.get("subtitle") or artist)[:1] or ["Unknown Artist"]
    return [_song(t.get("title"), _split(t.get("subtitle") or "") or owner, album=e.get("title") or e.get("name") or title,
                  album_artist=owner[0], duration=round((t.get("duration") or 0) / 1000), track=n, year=year,
                  cover=_image(e) or image)
            for n, t in enumerate(e.get("trackList") or [], 1)]
