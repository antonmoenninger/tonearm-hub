"""Download source "ytdlp": the song on YouTube Music (matched by artist, title and length),
fetched with yt-dlp and tagged here. Lossy (Opus or AAC, as YouTube has it; never re-encoded).

yt-dlp runs as a separate process, from DATA_DIR/ytdlp when a newer version was installed there
(YouTube changes often, and an image is only as new as its last build).
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import importlib.metadata
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Callable

import httpx

from . import db
from .config import settings

log = logging.getLogger("musichub.ytdlp")
_http = httpx.AsyncClient(timeout=httpx.Timeout(20, connect=6), follow_redirects=True)
# another version of the song, unless that is what was asked for
_VERSION = re.compile(r"\b(live|karaoke|cover|covered|tribute|remix|instrumental|sped up|speed up|slowed|reverb|nightcore|"
                      r"acoustic|unplugged|demo|8d|reprise|in the style of|made famous|playback|a cappella|acapella|mashup|medley)\b", re.I)
UPDATE_EVERY = 7 * 86400


class NotFound(Exception):
    pass


# ------------------------------------------------------------------ matching
def score(want: dict, title: str, artists: list[str], duration: int | None, album: str = "") -> float:
    """How surely this is the wanted recording: 0 = not it, about 1 = surely."""
    asked = " ".join([want["title"], *want["artists"]])
    if set(x.lower() for x in _VERSION.findall(" ".join([title, *artists]))) - set(x.lower() for x in _VERSION.findall(asked)):
        return 0
    a, b = db.norm(want["title"]), db.norm(title)
    t = 1.0 if a == b else difflib.SequenceMatcher(None, a, b).ratio()
    if t < 0.8 or not a:
        return 0
    mine = [db.norm(x) for x in want["artists"] if db.norm(x)]
    theirs = [db.norm(x) for x in artists]
    if not any(m == x or (len(m) > 3 and m in x) or (len(x) > 3 and x in m) for m in mine for x in theirs if x):
        return 0
    lead = 0.1 if mine and mine[0] in theirs else 0.0
    if want.get("duration") and duration:
        off = abs(duration - want["duration"])
        if off > max(6, want["duration"] * 0.03):
            return 0  # an edit, an intro, a live take
        length = 0.3 - 0.03 * off
    else:
        length = 0.0  # unknown: the name has to do
    same = 0.05 if album and db.norm(album) == db.norm(want.get("album") or "") else 0.0
    return 0.55 * t + lead + length + same


def _search(want: dict) -> list[tuple[float, str, str]]:
    from ytmusicapi import YTMusic
    q = f"{want['artists'][0]} {want['title']}"
    out = []
    for r in YTMusic().search(q, filter="songs", limit=20):
        if r.get("videoId"):
            names = [a["name"] for a in r.get("artists") or []]
            s = score(want, r.get("title") or "", names, r.get("duration_seconds"), (r.get("album") or {}).get("name") or "")
            out.append((s, r["videoId"], f"{', '.join(names)} – {r.get('title')}"))
    return sorted((x for x in out if x[0] > 0.55), reverse=True)


async def find(want: dict) -> list[tuple[float, str, str]]:
    hits = await asyncio.to_thread(_search, want)
    if not hits:
        raise NotFound(f"“{want['title']}” by {', '.join(want['artists'])} is not on YouTube Music in this version")
    return hits


# ------------------------------------------------------------------ yt-dlp itself
def _own() -> Path:
    return settings.data_dir / "ytdlp"


def _env() -> dict:
    env = dict(os.environ)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"  # deno, which yt-dlp runs
    env["DENO_DIR"] = str(settings.data_dir / "deno")
    if _own().is_dir():
        env["PYTHONPATH"] = str(_own())
    return env


def version() -> str:
    try:
        dists = importlib.metadata.distributions(path=[str(_own())]) if _own().is_dir() else []
        own = next((d.version for d in dists if (d.metadata["Name"] or "").lower() == "yt-dlp"), None)
        return own or importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return ""


async def update() -> str:
    """Install the latest yt-dlp release beside the one in the image."""
    new, old = settings.data_dir / "ytdlp.new", settings.data_dir / "ytdlp.old"
    shutil.rmtree(new, ignore_errors=True)
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pip", "install", "--quiet", "--no-cache-dir", "--disable-pip-version-check", "--target", str(new),
        "yt-dlp", "yt-dlp-ejs", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), 180)
    except asyncio.TimeoutError:
        p.kill()
        raise RuntimeError("updating yt-dlp took too long")
    if p.returncode:
        raise RuntimeError(f"pip: {out.decode(errors='replace')[-200:]}")
    shutil.rmtree(old, ignore_errors=True)
    if _own().exists():
        _own().rename(old)
    new.rename(_own())
    shutil.rmtree(old, ignore_errors=True)
    db.kv_set("ytdlp_updated", int(time.time()))
    log.info("yt-dlp is now %s", version())
    return version()


async def update_loop() -> None:
    while True:
        await asyncio.sleep(120)
        due = time.time() - float(db.kv_get("ytdlp_updated", "0") or 0) > UPDATE_EVERY
        if "ytdlp" in settings.download_sources and settings.ytdlp_auto_update and due:
            try:
                await update()
            except Exception as e:
                log.warning("yt-dlp update: %s", e)
        await asyncio.sleep(3600)


def _explain(err: str) -> str:
    line = next((x for x in reversed(err.splitlines()) if "ERROR" in x), err.strip()[-200:])
    if "not a bot" in line:
        return ("YouTube asks this server to sign in (usual for VPN and data centre addresses). "
                "Use another connection, or put your own cookies in DATA_DIR/youtube-cookies.txt")
    return line.replace("ERROR: ", "")[:240]


async def _run(video: str, folder: Path, progress: Callable[[str], None]) -> Path:
    want = "bestaudio[ext=m4a]/bestaudio" if settings.ytdlp_format == "m4a" else "bestaudio[acodec=opus]/bestaudio"
    args = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--newline", "--no-part", "--fixup", "never",
            "--socket-timeout", "20", "--retries", "3", "-f", want, "-o", str(folder / "raw.%(ext)s"),
            "--progress-template", "download:PCT %(progress._percent_str)s"]
    cookies = settings.data_dir / "youtube-cookies.txt"
    if cookies.is_file():
        args += ["--cookies", str(cookies)]
    p = await asyncio.create_subprocess_exec(*args, "--", f"https://music.youtube.com/watch?v={video}", env=_env(),
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def out():
        async for line in p.stdout:
            if line.startswith(b"PCT"):
                progress(line[3:].decode().strip())
    try:
        _, err = await asyncio.wait_for(asyncio.gather(out(), p.stderr.read()), 300)
        await p.wait()
    except asyncio.TimeoutError:
        raise RuntimeError("YouTube took too long")
    finally:
        if p.returncode is None:
            p.kill()
    raw = next(folder.glob("raw.*"), None)
    if p.returncode or not raw:
        raise RuntimeError(_explain(err.decode(errors="replace")))
    return raw


async def _remux(raw: Path) -> Path:
    """The same audio in a file players know (.opus instead of .webm), without re-encoding."""
    import imageio_ffmpeg
    dest = raw.with_name("song.m4a" if raw.suffix in (".m4a", ".mp4") else "song.opus")
    p = await asyncio.create_subprocess_exec(imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", "-i", str(raw), "-vn", "-map_metadata",
                                             "-1", "-c:a", "copy", str(dest), stderr=asyncio.subprocess.PIPE)
    _, err = await p.communicate()
    if p.returncode:
        raise RuntimeError(f"ffmpeg: {err.decode(errors='replace')[-200:]}")
    raw.unlink()
    return dest


def tag(path: Path, s: dict, cover: bytes | None) -> None:
    from mutagen.flac import Picture
    from mutagen.mp4 import MP4, MP4Cover
    from mutagen.oggopus import OggOpus
    png = bool(cover) and cover.startswith(b"\x89PNG")
    if path.suffix == ".m4a":
        f = MP4(path)
        f["\xa9nam"], f["\xa9ART"] = [s["title"]], [", ".join(s["artists"])]
        f["\xa9alb"], f["aART"] = [s["album"] or s["title"]], [s["album_artist"] or s["artists"][0]]
        if s["year"]:
            f["\xa9day"] = [s["year"]]
        if s["track"]:
            f["trkn"] = [(int(s["track"]), 0)]
        if s["disc"]:
            f["disk"] = [(int(s["disc"]), 0)]
        if cover:
            f["covr"] = [MP4Cover(cover, MP4Cover.FORMAT_PNG if png else MP4Cover.FORMAT_JPEG)]
    else:
        f = OggOpus(path)
        f["title"], f["artist"] = s["title"], ", ".join(s["artists"])
        f["album"], f["albumartist"] = s["album"] or s["title"], s["album_artist"] or s["artists"][0]
        for k, v in (("date", s["year"]), ("tracknumber", s["track"]), ("discnumber", s["disc"])):
            if v:
                f[k] = str(v)
        if cover:
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, "image/png" if png else "image/jpeg", cover
            f["metadata_block_picture"] = base64.b64encode(pic.write()).decode()
    f.save()


async def _cover(url: str) -> bytes | None:
    if not url:
        return None
    try:
        r = await _http.get(url)
        return r.content if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") else None
    except httpx.HTTPError:
        return None


async def fetch(s: dict, folder: Path, progress: Callable[[str], None]) -> Path:
    """One song into `folder`, tagged. Tries the best matches in turn."""
    progress("looking for it on YouTube Music")
    hits = await find(s)
    last: Exception | None = None
    for sc, video, name in hits[:3]:
        try:
            raw = await _run(video, folder, progress)
        except RuntimeError as e:
            last = e
            if "sign in" in str(e):
                break  # the same for every video
            continue
        log.info("%s: %s (%.2f)", s["title"], name, sc)
        path = await _remux(raw)
        await asyncio.to_thread(tag, path, s, await _cover(s["cover"]))
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s["title"]).strip(". ")[:110] or "song"
        dest = path.with_name(f"{int(s['track']):02d} {name}{path.suffix}" if s["track"] else f"{name}{path.suffix}")
        return path.rename(dest)
    raise last or NotFound(s["title"])


async def status() -> dict:
    return {"version": version(), "updated": int(float(db.kv_get("ytdlp_updated", "0") or 0)) or None,
            "cookies": (settings.data_dir / "youtube-cookies.txt").is_file()}
