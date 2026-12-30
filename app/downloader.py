"""The download queue: Spotify (or Deezer) songs and albums from the configured sources, imported
into the library folder. When a source fails, the next one gets its turn (settings.sources)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from pathlib import Path

import mutagen

from . import catalog, db, deezer, libindex, plex, ytdlp
from .config import settings

log = logging.getLogger("musichub.downloader")
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_wake = asyncio.Event()


def _safe(name: str, fallback: str) -> str:
    name = _BAD.sub("_", (name or "").strip()).strip(". ")
    return (name or fallback)[:120]


def spotify_url(kind: str, spotify_id: str) -> str:
    if spotify_id.startswith(deezer.PREFIX):
        return deezer.url(kind, spotify_id)
    return f"https://open.spotify.com/{kind}/{spotify_id}"


def existing(spotify_id: str) -> dict | None:
    r = db.q1("SELECT * FROM downloads WHERE spotify_id=? AND status!='failed' ORDER BY id DESC LIMIT 1",
              (spotify_id,))
    return dict(r) if r else None


# at most this many downloads run at once; "play it now" requests skip the line
MAX_ACTIVE = 3


def enqueue(user: str, kind: str, spotify_id: str, title: str = "", artist: str = "", image: str = "",
            priority: bool = False) -> dict:
    if kind not in ("track", "album"):
        raise ValueError("kind must be track or album")
    hit = existing(spotify_id)
    if not hit and not settings.sources:
        raise ValueError("Downloads are switched off on this server")
    if hit:
        if priority and not hit.get("priority") and hit["status"] == "queued":
            _update(hit["id"], priority=1)
            hit["priority"] = 1
            _wake.set()
        return hit
    now = time.time()
    row_id = db.ex(
        "INSERT INTO downloads(user,kind,spotify_id,url,title,artist,image,status,priority,created,updated) "
        "VALUES(?,?,?,?,?,?,?,'queued',?,?,?)",
        (user, kind, spotify_id, spotify_url(kind, spotify_id), title, artist, image, int(priority), now, now))
    _wake.set()
    return dict(db.q1("SELECT * FROM downloads WHERE id=?", (row_id,)))


def _update(row_id: int, **fields) -> None:
    fields["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    db.ex(f"UPDATE downloads SET {cols} WHERE id=?", (*fields.values(), row_id))


def _tags(path: Path) -> tuple[str, str]:
    try:
        f = mutagen.File(path, easy=True)
        tags = f.tags if f is not None and f.tags is not None else {}
        artist = (tags.get("albumartist") or tags.get("artist") or [""])[0]
        album = (tags.get("album") or [""])[0]
        return artist, album
    except Exception:  # unreadable tags -> fall back to the filename
        return "", ""


def _incoming(row: dict) -> Path:
    p = settings.download_dir / ".incoming" / str(row["id"])
    p.mkdir(parents=True, exist_ok=True)
    return p




async def _place(row: dict, tmps: list[Path]) -> list[str]:
    """Move finished files to <Artist>/<Album>/ and have Navidrome and Plex look there."""
    final: list[str] = []
    folders: set[str] = set()
    for tmp in tmps:
        artist, album = _tags(tmp)
        artist = _safe(artist or row.get("artist") or "", "Unknown Artist")
        album = _safe(album or "Singles", "Singles")
        dest_dir = settings.download_dir / artist / album
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / tmp.name
        await asyncio.to_thread(shutil.move, str(tmp), str(dest))
        dest.chmod(0o644)
        final.append(str(dest.relative_to(settings.download_dir)))
        folders.add(f"{artist}/{album}")
    shutil.rmtree(_incoming(row), ignore_errors=True)
    for folder in sorted(folders):
        queue_scan(f"{settings.nd_download_prefix}/{folder}")
        await plex.scan_folder(folder)
    return final


def queue_scan(rel_folder: str) -> None:
    """Scans need a Navidrome admin, so the Music Hub Sync plugin runs them for us."""
    target = f"{settings.nd_library_id}:{rel_folder.strip('/')}"
    db.ex("INSERT OR IGNORE INTO scan_queue(target, added) VALUES(?, ?)", (target, time.time()))


def pop_scans() -> list[str]:
    with db.tx() as c:
        rows = [r["target"] for r in c.execute("SELECT target FROM scan_queue ORDER BY added").fetchall()]
        c.execute("DELETE FROM scan_queue")
    return rows


def pop_stars() -> dict[str, list[str]]:
    """Songs waiting to be hearted, grouped by Navidrome user (filled by the Plex sync)."""
    with db.tx() as c:
        rows = c.execute("SELECT user, nd_id FROM star_queue ORDER BY added").fetchall()
        c.execute("DELETE FROM star_queue")
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["user"], []).append(r["nd_id"])
    return out


def _fail(row: dict, message: str) -> None:
    """This source did not manage it: on to the next one, or give up."""
    tried = [x for x in (row.get("tried") or "").split(",") if x]
    if row.get("source") and row["source"] not in tried:
        tried.append(row["source"])
    left = [s for s in settings.sources if s not in tried]
    message = message[:300]
    log.info("download %s (%s): %s", row["id"], row.get("source"), message)
    _update(row["id"], status="queued" if left else "failed", tried=",".join(tried), job_id=None, message=message)


def _done(row: dict, files: list[str]) -> None:
    _update(row["id"], status="done", message=f"{len(files)} file(s) added", files=json.dumps(files))
    libindex.invalidate()


_running: dict[int, asyncio.Task] = {}


async def _with_ytdlp(row: dict) -> None:
    try:
        songs = await catalog.details(row["kind"], row["spotify_id"], row["title"] or "", row["artist"] or "", row["image"] or "")
        if not songs:
            raise ytdlp.NotFound("nothing in this album")
        tmps, missing = [], []
        for n, s in enumerate(songs, 1):
            def say(text: str, n: int = n) -> None:
                _update(row["id"], message=text if len(songs) == 1 else f"{n} of {len(songs)}: {text}")
            folder = _incoming(row) / str(n)  # equal titles on one album must not overwrite each other
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir()
            try:
                tmps.append(await ytdlp.fetch(s, folder, say))
            except ytdlp.NotFound as e:
                if len(songs) == 1:
                    raise
                missing.append(str(e))
        if not tmps:
            raise ytdlp.NotFound(missing[0])
        _update(row["id"], status="importing", message="adding it to the library")
        _done(row, await _place(row, tmps))
        if missing:
            _update(row["id"], message=f"{len(tmps)} of {len(songs)} songs added, the others were not found")
    except Exception as e:
        shutil.rmtree(_incoming(row), ignore_errors=True)
        _fail(row, str(e) or type(e).__name__)
    finally:
        _running.pop(row["id"], None)
        _wake.set()


async def _start(row: dict) -> None:
    tried = (row.get("tried") or "").split(",")
    source = next((s for s in settings.sources if s not in tried), None)
    if source is None:
        _update(row["id"], status="failed", message=row.get("message") or "Downloads are switched off on this server")
        return
    row["source"] = source
    _update(row["id"], status="downloading", source=source, message="starting")
    _running[row["id"]] = asyncio.create_task(_with_ytdlp(row))


async def _step() -> bool:
    """Advance every unfinished download once. Returns True while work remains."""
    rows = [dict(r) for r in db.q("SELECT * FROM downloads WHERE status IN ('queued','downloading','importing') "
                                  "ORDER BY priority DESC, id")]
    active = sum(1 for r in rows if r["status"] != "queued")
    for row in rows:
        if row["id"] in _running or row["status"] != "queued":
            continue
        if active >= MAX_ACTIVE and not row["priority"]:
            continue  # waits its turn
        active += 1
        await _start(row)
    return bool(rows)


def retry(row_id: int) -> None:
    db.ex("UPDATE downloads SET status='queued', job_id=NULL, tried='', message='retrying' WHERE id=? AND status='failed'", (row_id,))
    _wake.set()


async def run_forever() -> None:
    # anything cut off by a restart starts over
    db.ex("UPDATE downloads SET status='queued' WHERE status IN ('downloading','importing')")
    while True:
        try:
            busy = await _step()
        except Exception:
            log.exception("download queue")
            busy = True
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), timeout=3 if busy else 30)
        except asyncio.TimeoutError:
            pass


def local_file(row: dict) -> Path | None:
    files = json.loads(row.get("files") or "[]")
    return settings.download_dir / files[0] if files else None


async def wait_done(row_id: int, timeout: float) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        r = dict(db.q1("SELECT * FROM downloads WHERE id=?", (row_id,)))
        if r["status"] in ("done", "failed"):
            return r
        await asyncio.sleep(1.5)
    return dict(db.q1("SELECT * FROM downloads WHERE id=?", (row_id,)))
