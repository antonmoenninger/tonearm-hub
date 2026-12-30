"""Download sources, their fallback, and the settings an admin changes. No network."""
import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app import catalog, db, downloader, importer, main, navidrome, options, plex, setup, ytdlp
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
    for v in (["ytdlp"], "ytdlp"):  # not before someone has confirmed the legal notice
        assert c.put("/api/admin/settings", json={"download_sources": v}).status_code == 409
    assert client(admin=False).post("/api/admin/legal").status_code == 403
    assert c.post("/api/admin/legal").status_code == 200
    assert c.put("/api/admin/settings", json={"download_sources": ["ytdlp"]}).status_code == 200
    assert c.post("/api/downloads", json=body).status_code == 200


def test_first_start(monkeypatch, tmp_path):
    """A fresh Music Hub gets its Navidrome from the page, once; a restart remembers it."""
    import httpx
    made, puts, plugins = [], [], {"on": False}

    def nd(req):
        p, body = req.url.path, json.loads(req.content or b"{}")
        if p == "/auth/login":
            if body["password"] != "right":
                return httpx.Response(401, json={})
            return httpx.Response(200, json={"token": "t", "isAdmin": body["username"] == "boss", "username": body["username"]})
        if p == "/api/user" and req.method == "POST":
            made.append(body)
            return httpx.Response(200, json={"id": "1"})
        if p == "/api/user":
            return httpx.Response(200, json=[{"userName": "boss", "isAdmin": True}, {"userName": "MusicHub"}])
        if p.startswith("/api/plugin"):
            if not plugins["on"]:
                return httpx.Response(404)
            if p.endswith("/musichub") and not (tmp_path / "musichub.ndp").exists():
                return httpx.Response(404)
            if req.method == "PUT":
                puts.append(body)
            return httpx.Response(200, json={"config": '{"intervalMinutes": 5}'})
        return httpx.Response(404)

    keys = ("nd_url", "nd_user", "nd_pass", "ingest_secret", "session_secret")
    before = {k: getattr(settings, k) for k in keys}
    monkeypatch.setattr(navidrome, "_http", httpx.AsyncClient(transport=httpx.MockTransport(nd)))
    monkeypatch.setattr(setup, "PLUGINS_DIR", tmp_path)
    monkeypatch.setattr(setup, "PLUGIN_FILE", tmp_path / "source")
    try:
        settings.nd_user = settings.nd_pass = settings.ingest_secret = ""
        c = TestClient(main.app)
        assert c.get("/api/setup").json()["needed"]
        body = {"nd_url": "navidrome:4533/", "username": "boss", "password": "right"}
        assert "Wrong" in c.post("/api/setup", json={**body, "password": "no"}).json()["detail"]
        assert "not an admin" in c.post("/api/setup", json={**body, "username": "guest"}).json()["detail"]
        assert not made and settings.nd_user == ""
        assert c.post("/api/setup", json=body).json() == {"user": "boss", "account": "musichub2"}
        assert made[0]["isAdmin"] is False and made[0]["password"] == settings.nd_pass and settings.nd_url == "http://navidrome:4533"
        assert c.get("/api/me").json()["user"] == "boss"
        assert c.get("/api/setup").json() == {"needed": False}
        assert c.post("/api/setup", json=body).status_code == 400  # only once
        assert "right" not in db.kv_get("setup")

        ask = {"username": "boss", "password": "right", "hub_url": "http://musichub:8095"}
        assert client(admin=False).post("/api/setup/plugin", json=ask).status_code == 403
        assert c.post("/api/setup/plugin", json=ask).json() == {"state": "off"}
        plugins["on"] = True
        assert c.post("/api/setup/plugin", json=ask).json()["state"] == "missing"
        (tmp_path / "source").write_bytes(b"plugin")
        assert c.post("/api/setup/plugin", json=ask).json() == {"state": "ok"}
        assert json.loads(puts[1]["config"]) == {"intervalMinutes": 5, "hubUrl": "http://musichub:8095", "secret": settings.ingest_secret}

        kept = {k: getattr(settings, k) for k in keys}
        settings.nd_url, settings.nd_user, settings.nd_pass, settings.ingest_secret = "x", "", "", ""
        monkeypatch.delenv("ND_URL", raising=False)
        setup.apply()
        assert {k: getattr(settings, k) for k in keys} == kept
        settings.nd_user = "from-env"
        monkeypatch.setenv("ND_ADMIN_USER", "from-env")
        setup.apply()
        assert settings.nd_user == "from-env"
    finally:
        db.ex("DELETE FROM kv WHERE k='setup'")
        for k, v in before.items():
            setattr(settings, k, v)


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
