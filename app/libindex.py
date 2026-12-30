"""The whole library by artist|title key, so a Spotify playlist of hundreds of songs is matched
with dictionary lookups instead of one Navidrome search per song. Built in pages, kept for a
few minutes, rebuilt in the background while the old one keeps answering."""
from __future__ import annotations

import asyncio
import logging
import time

from . import db, navidrome

log = logging.getLogger("musichub.libindex")
MAX_AGE = 300
PAGE = 1000

_index: dict[str, list[dict]] = {}
_built = 0.0
_lock = asyncio.Lock()
_task: asyncio.Task | None = None


async def _build() -> None:
    global _index, _built
    idx: dict[str, list[dict]] = {}
    offset = 0
    start = time.time()
    while True:
        b = await navidrome.call("search3", query="", songCount=PAGE, songOffset=offset, albumCount=0, artistCount=0)
        songs = (b.get("searchResult3") or {}).get("song") or []
        for s in songs:
            idx.setdefault(db.track_key(s.get("artist", ""), s.get("title", "")), []).append(
                {k: s.get(k) for k in ("id", "title", "artist", "album", "albumId", "artistId", "duration", "year", "track", "genre", "suffix", "bitRate")})
        if offset == 0 and not songs:
            raise RuntimeError("Navidrome lists no songs for an empty search")  # callers fall back
        if len(songs) < PAGE:
            break
        offset += PAGE
    _index, _built = idx, time.time()
    log.info("library index: %d songs in %.1fs", sum(map(len, idx.values())), time.time() - start)


async def _ensure() -> None:
    global _task
    if _built and time.time() - _built < MAX_AGE:
        return
    if _built:  # stale: answer from the old one, refresh in the background
        if _task is None or _task.done():
            _task = asyncio.create_task(_refresh())
        return
    async with _lock:
        if not _built:
            await _build()


async def _refresh() -> None:
    async with _lock:
        try:
            await _build()
        except Exception:
            log.exception("library index refresh")


def invalidate() -> None:
    """New songs arrived: the next lookup refreshes (the old index still answers meanwhile)."""
    global _built
    if _built:
        _built = 1.0


async def find(artist: str, title: str) -> dict | None:
    await _ensure()
    return db.best_song(_index.get(db.track_key(artist, title), []), artist, title)
