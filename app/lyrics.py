"""Lyrics for every client from one place: Navidrome's (tags or .lrc next to the file) when it has
timed ones, else LRCLIB (lrclib.net, free, no account), looked up once per song and kept.

Answer: {"synced": bool, "source": "navidrome"|"lrclib"|"", "lines": [{"start": ms|None, "text": str}]}
"""
from __future__ import annotations

import json
import logging
import re
import time

import httpx

from . import db, navidrome

log = logging.getLogger("musichub.lyrics")
_http = httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), headers={"User-Agent": "MusicHub (self-hosted music server)"})
MISS_TTL = 7 * 86400  # a song LRCLIB did not know is asked again after a week
_STAMP = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")


def parse_lrc(lrc: str) -> list[dict]:
    out = []
    for raw in lrc.splitlines():
        ms = list(_STAMP.finditer(raw))
        if not ms:
            continue
        text = raw[ms[-1].end():].strip()
        for m in ms:
            sec = float(m.group(2).replace(":", "."))
            out.append({"start": int(round((int(m.group(1)) * 60 + sec) * 1000)), "text": text})
    out.sort(key=lambda x: x["start"])
    return out


def _from_lrclib(j: dict) -> dict | None:
    if j.get("instrumental"):
        return {"synced": False, "source": "lrclib", "lines": [{"start": None, "text": "♪ Instrumental"}]}
    if (j.get("syncedLyrics") or "").strip():
        return {"synced": True, "source": "lrclib", "lines": parse_lrc(j["syncedLyrics"])}
    if (j.get("plainLyrics") or "").strip():
        return {"synced": False, "source": "lrclib", "lines": [{"start": None, "text": l.rstrip()} for l in j["plainLyrics"].splitlines()]}
    return None


async def _lrclib(artist: str, title: str, album: str, duration: int) -> dict | None:
    params = {"artist_name": artist, "track_name": title}
    if album:
        params["album_name"] = album
    if duration:
        params["duration"] = str(duration)
    r = await _http.get("https://lrclib.net/api/get", params=params)
    if r.status_code == 200:
        return _from_lrclib(r.json())
    if r.status_code != 404:
        r.raise_for_status()
    # no exact match (other album, other length): the closest search result, timed first
    r = await _http.get("https://lrclib.net/api/search", params={"artist_name": artist, "track_name": title})
    r.raise_for_status()
    fit = [x for x in r.json() if not duration or x.get("duration") is None or abs(x["duration"] - duration) <= 4]
    fit.sort(key=lambda x: not (x.get("syncedLyrics") or "").strip())
    return _from_lrclib(fit[0]) if fit else None


async def for_song(song_id: str, internet: bool = True) -> dict:
    hit = db.q1("SELECT data, ts FROM lyrics WHERE id=?", (song_id,)) if internet else None
    if hit:
        data = json.loads(hit["data"])
        if data.get("lines") or time.time() - hit["ts"] < MISS_TTL:
            return data
    own: dict | None = None
    try:
        b = await navidrome.call("getLyricsBySongId", id=song_id)
        lists = (b.get("lyricsList") or {}).get("structuredLyrics") or []
        if lists:
            best = next((l for l in lists if l.get("synced")), lists[0])
            own = {"synced": bool(best.get("synced")), "source": "navidrome",
                   "lines": [{"start": l.get("start") if best.get("synced") else None, "text": l.get("value") or ""}
                             for l in best.get("line") or []]}
    except Exception:
        pass
    if own and own["synced"] or not internet:
        return own or {"synced": False, "source": "", "lines": []}  # Navidrome's own: not stored (it may change with the files)
    other = None
    try:
        s = (await navidrome.call("getSong", id=song_id)).get("song") or {}
        other = await _lrclib(db.primary_artist(s.get("artist") or ""), s.get("title") or "", s.get("album") or "", int(s.get("duration") or 0))
    except Exception as e:
        log.info("lrclib %s: %s", song_id, e)
        if own:
            return own
        return {"synced": False, "source": "", "lines": []}  # LRCLIB unreachable: not stored, ask again next time
    best = other if other and (other["synced"] or not own) else own
    result = best or {"synced": False, "source": "", "lines": []}
    if not own:
        db.ex("INSERT OR REPLACE INTO lyrics(id,data,ts) VALUES(?,?,?)", (song_id, json.dumps(result), time.time()))
    return result
