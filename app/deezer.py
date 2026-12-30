"""Deezer's public search API.

Ids are "deezer:<n>" so the downloader can tell them from Spotify's.
"""
from __future__ import annotations

import asyncio
import collections
import time

import httpx

_http = httpx.AsyncClient(base_url="https://api.deezer.com", timeout=httpx.Timeout(15, connect=6))
PREFIX = "deezer:"


def url(kind: str, ref: str) -> str:
    return f"https://www.deezer.com/{kind}/{ref.removeprefix(PREFIX)}"


# Deezer answers about 50 requests in 5 seconds per address
_LIMIT, _WINDOW = 40, 5.0
_sent: collections.deque[float] = collections.deque(maxlen=_LIMIT)


async def _turn() -> None:
    """Wait until another request fits into the window."""
    now = time.monotonic()
    at = max(now, _sent[0] + _WINDOW) if len(_sent) == _LIMIT else now
    _sent.append(at)
    if at > now:
        await asyncio.sleep(at - now)


async def one(path: str, **params) -> dict:
    for last in (False, True):
        await _turn()
        r = await _http.get(path, params=params)
        r.raise_for_status()
        body = r.json()
        if "error" not in body:
            return body
        if body["error"].get("code") != 4 or last:  # 4 = quota: something else here uses it too
            raise httpx.HTTPError(f"Deezer: {body['error'].get('message', body['error'])}")
        await asyncio.sleep(_WINDOW)
    raise AssertionError


async def get(path: str, **params) -> list[dict]:
    return (await one(path, **params)).get("data") or []


async def search(q: str, limit: int = 12) -> dict:
    tracks, albums = await asyncio.gather(get("/search/track", q=q, limit=limit),
                                          get("/search/album", q=q, limit=limit))
    return {
        "tracks": [{
            "spotify_id": f"{PREFIX}{t['id']}",
            "name": t.get("title") or "",
            "artists": (t.get("artist") or {}).get("name", ""),
            "album_name": (t.get("album") or {}).get("title", ""),
            "images": (t.get("album") or {}).get("cover_medium", ""),
            "duration_ms": int(t.get("duration") or 0) * 1000,
            "explicit": bool(t.get("explicit_lyrics")),
        } for t in tracks],
        "albums": [{
            "id": f"{PREFIX}{a['id']}",
            "name": a.get("title") or "",
            "artists": (a.get("artist") or {}).get("name", ""),
            "total_tracks": a.get("nb_tracks"),
            "images": a.get("cover_medium", ""),
        } for a in albums],
    }
