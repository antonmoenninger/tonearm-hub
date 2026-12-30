"""Download sources, their fallback, and the settings an admin changes. No network."""
import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app import catalog, db, downloader, importer, main, options, plex, ytdlp
from app.config import settings

SONG = {"title": "Take On Me", "artists": ["a-ha"], "album": "Hunting High and Low", "album_artist": "a-ha", "duration": 225,
        "track": 1, "disc": 1, "year": "1985", "cover": ""}


@pytest.fixture(autouse=True)
def clean():
    for t in ("downloads", "kv", "scan_queue"):
        db.ex(f"DELETE FROM {t}")
    options.apply()
    yield


def client(admin: bool) -> TestClient:
    c = TestClient(main.app)
    c.cookies.set(main.COOKIE, main.make_session("someone", admin))
    return c


@pytest.mark.parametrize("title,artists,secs,good", [
    ("Take On Me", ["a-ha"], 226, True),
    ("Take on Me (2015 Remaster)", ["A-ha"], 225, True),
    ("Take On Me (Live)", ["a-ha"], 225, False),
    ("Take On Me", ["a-ha"], 290, False),
    ("Take On Me", ["Some Cover Band"], 225, False),
    ("Take On Me (Karaoke Version)", ["a-ha Karaoke"], 225, False),
    ("The Sun Always Shines on T.V.", ["a-ha"], 225, False),
])
def test_matching(title, artists, secs, good):
    assert (ytdlp.score(SONG, title, artists, secs) > 0.55) == good


def test_a_live_take_is_found_when_asked_for():
    assert ytdlp.score({**SONG, "title": "Take On Me (Live)"}, "Take On Me (Live)", ["a-ha"], 225) > 0.55


async def _drain():
    for _ in range(50):
        await downloader._step()
        await asyncio.gather(*list(downloader._running.values()))
        if not db.q1("SELECT 1 FROM downloads WHERE status NOT IN ('done','failed')"):
            return


def _tone(folder: Path, fmt: str) -> Path:
    import imageio_ffmpeg
    raw = folder / ("raw.webm" if fmt == "opus" else "raw.m4a")
    codec = "libopus" if fmt == "opus" else "aac"
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i", "sine=d=1", "-c:a", codec, str(raw)], check=True)
    return raw


@pytest.mark.parametrize("fmt", ["opus", "m4a"])
def test_a_download(monkeypatch, fmt):
    settings.download_sources, settings.ytdlp_format = ("ytdlp",), fmt

    async def details(*a): return [SONG]
    async def find(s): return [(1.0, "vid", "a-ha – Take On Me")]
    async def run(video, folder, progress): return _tone(folder, fmt)
    monkeypatch.setattr(catalog, "details", details)
    monkeypatch.setattr(ytdlp, "find", find)
    monkeypatch.setattr(ytdlp, "_run", run)
    downloader.enqueue("u", "track", "spotifyid123", "Take On Me", "a-ha")
    asyncio.run(_drain())
    r = db.q1("SELECT * FROM downloads")
    assert (r["status"], r["source"]) == ("done", "ytdlp"), r["message"]
    files = json.loads(r["files"])
    assert files == [f"a-ha/Hunting High and Low/01 Take On Me.{fmt}"]
    f = downloader.settings.download_dir / files[0]
    assert downloader._tags(f) == ("a-ha", "Hunting High and Low")
    assert not list((settings.download_dir / ".incoming").glob("*"))
    assert db.q1("SELECT target FROM scan_queue")["target"].endswith("a-ha/Hunting High and Low")


def test_all_sources_fail_then_retry(monkeypatch):
    settings.download_sources = ("ytdlp",)

    async def details(*a): return [SONG]
    async def find(s): raise ytdlp.NotFound("not there")
    monkeypatch.setattr(catalog, "details", details)
    monkeypatch.setattr(ytdlp, "find", find)
    row = downloader.enqueue("u", "track", "id1234567890")
    asyncio.run(_drain())
    r = db.q1("SELECT * FROM downloads")
    assert r["status"] == "failed" and "not there" in r["message"]
    downloader.retry(row["id"])
    r = db.q1("SELECT * FROM downloads")
    assert r["status"] == "queued" and r["tried"] == ""


def test_downloads_are_off_until_switched_on():
    c = client(admin=True)
    body = {"kind": "track", "spotify_id": "4uLU6hMCjMI75M1A2tKUQC"}
    assert c.post("/api/downloads", json=body).status_code == 409
    assert c.put("/api/admin/settings", json={"download_sources": ["ytdlp"]}).status_code == 200
    assert c.post("/api/downloads", json=body).status_code == 200


def test_settings_are_for_admins_and_keep_secrets():
    assert client(admin=False).get("/api/admin/settings").status_code == 403
    assert client(admin=False).put("/api/admin/settings", json={}).status_code == 403
    assert client(admin=False).get("/api/admin/status").status_code == 403
    assert TestClient(main.app).get("/api/admin/settings").status_code == 401
    c = client(admin=True)
    r = c.put("/api/admin/settings", json={"plex_url": "http://plex:32400/", "plex_token": "very-secret"})
    assert "very-secret" not in r.text and r.json()["plex"]["plex_token"] == {"kind": "secret", "changed": True, "set": True}
    assert settings.plex_enabled and settings.plex_url == "http://plex:32400"
    c.put("/api/admin/settings", json={"plex_token": None})
    assert not settings.plex_enabled
    for bad in ({"nd_url": "http://evil"}, {"engine_url": "file:///x"}, {"download_sources": ["nope"]}, {"nd_download_prefix": "../x"},
                {"nd_library_id": "abc"}):
        assert c.put("/api/admin/settings", json=bad).status_code == 400, bad


def test_status_hides_tokens(monkeypatch):
    import httpx
    settings.plex_url, settings.plex_token = "http://plex", "tok"

    async def boom():
        req = httpx.Request("GET", "http://plex/accounts?X-Plex-Token=tok")
        httpx.Response(401, request=req).raise_for_status()
    async def none(*a, **k): return []
    monkeypatch.setattr(plex, "accounts", boom)
    monkeypatch.setattr(catalog.deezer, "get", none)
    r = client(admin=True).get("/api/admin/status")
    px = next(s for s in r.json()["services"] if s["id"] == "plex")
    assert px["state"] == "error" and "401" in px["detail"] and "tok" not in r.text.lower().replace("token", "")


def test_long_playlist(monkeypatch):
    async def preview(source_id):
        return {"id": source_id, "name": "P", "image": "", "tracks": [{"title": "x"}], "partial": True}
    monkeypatch.setattr(importer, "preview", preview)
    assert asyncio.run(importer.playlist("abc"))["partial"] is True
