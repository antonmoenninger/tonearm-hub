"""Music Hub: the server behind Tonearm. Search + downloads, combined Navidrome/Plex stats, Connect,
Sonos, a Subsonic proxy, and a web page with the server's settings."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import secrets
import hashlib
import hmac
import logging
import os
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from . import (catalog, connect, db, downloader, importer, libindex, lyrics, navidrome, options, plex, proxy, sonos, sonos_calib,
               setup, stats, suggestions, ytdlp)
from .config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs carry tokens/credentials
log = logging.getLogger("musichub")
STATIC = Path(__file__).resolve().parent.parent / "static"
COOKIE = "musichub_session"
SESSION_DAYS = 30


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.conn()
    setup.apply()
    options.apply()
    importer.init()
    tasks = [asyncio.create_task(c()) for c in (downloader.run_forever, plex.plex_loop, plex.enrich_loop,
                                                importer.run_forever, sonos.run_forever, ytdlp.update_loop)]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Music Hub", lifespan=lifespan, docs_url=None, redoc_url=None)
app.include_router(proxy.router)


# ------------------------------------------------------------------ sessions
def _sign(data: str) -> str:
    return hmac.new(settings.session_secret.encode(), data.encode(), hashlib.sha256).hexdigest()


def make_session(user: str, admin: bool = False) -> str:
    payload = f"{user}|{int(admin)}|{int(time.time()) + SESSION_DAYS * 86400}"
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + _sign(payload)


def read_session_full(token: str | None) -> tuple[str, bool] | None:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    try:
        payload = base64.urlsafe_b64decode(b64.encode()).decode()
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(payload)):
        return None
    parts = payload.split("|")
    user, exp = "|".join(parts[:-2] if len(parts) > 2 else parts[:-1]), parts[-1]
    admin = len(parts) > 2 and parts[-2] == "1"
    return (user, admin) if int(exp) > time.time() else None


def read_session(token: str | None) -> str | None:
    s = read_session_full(token)
    return s[0] if s else None


def _set_session(response: Response, headers, scheme: str, user: str, admin: bool) -> None:
    secure = headers.get("x-forwarded-proto", scheme) == "https"
    response.set_cookie(COOKIE, make_session(user, admin), max_age=SESSION_DAYS * 86400,
                        httponly=True, samesite="lax", secure=secure)


async def _session_of(conn: HTTPConnection) -> tuple[tuple[str, bool] | None, bool]:
    """((user, admin) or None, whether the caller needs a new cookie). Tonearm never keeps the
    password, so it cannot sign in again when its cookie runs out: it sends its Subsonic token
    with every call, and a token Navidrome accepts counts as signed in."""
    s = read_session_full(conn.cookies.get(COOKIE))
    if s:
        return s, False
    cred = importer.cred_from_headers(conn.headers)
    s = await importer.cred_user(cred) if cred else None
    return s, s is not None


async def _session(request: Request, response: Response) -> tuple[str, bool]:
    s, renew = await _session_of(request)
    if not s:
        raise HTTPException(401, "sign in first")
    if renew:
        _set_session(response, request.headers, request.url.scheme, *s)
    return s


def current_user(s: tuple[str, bool] = Depends(_session)) -> str:
    return s[0]


def admin_user(s: tuple[str, bool] = Depends(_session)) -> str:
    if not s[1]:
        raise HTTPException(403, "for Navidrome admins only")
    return s[0]


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login")
async def login(body: LoginBody, response: Response, request: Request):
    info = await navidrome.native_login(body.username, body.password)
    if not info:
        raise HTTPException(401, "Wrong Navidrome user name or password")
    user = info.get("username") or body.username  # Navidrome's own spelling of the name
    admin = bool(info.get("isAdmin"))
    if admin:
        try:
            await navidrome.list_users(info["token"])  # remember the user list for the accounts page
        except Exception as e:
            log.warning("could not list Navidrome users: %s", e)
    _set_session(response, request.headers, request.url.scheme, user, admin)
    # Navidrome's own token goes back to the caller (who just proved the password), for the few
    # things only its native API does, like playlist covers; the Hub does not keep it
    return {"user": user, "admin": admin, "nd_token": info.get("token", "")}


@app.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/me")
async def me(session: tuple[str, bool] = Depends(_session)):
    user, admin = session
    return {"user": user, "name": settings.public_name, "spotify": False, "plex": settings.plex_enabled, "admin": admin,
            "downloads": bool(settings.sources)}


# ------------------------------------------------------------------ first start (setup.py)
class SetupBody(BaseModel):
    nd_url: str = Field(max_length=300)
    username: str
    password: str


class PluginBody(BaseModel):
    username: str
    password: str
    hub_url: str = Field(max_length=300)


@app.get("/api/setup")
async def setup_state():
    return {"needed": setup.needed(), **({"nd_url": settings.nd_url} if setup.needed() else {})}


@app.post("/api/setup")
async def setup_connect(body: SetupBody, response: Response, request: Request):
    """Open to everyone, but only until Music Hub has its Navidrome."""
    try:
        info = await setup.connect(body.nd_url, body.username, body.password)
    except setup.SetupError as e:
        raise HTTPException(400, str(e))
    user = info.get("username") or body.username
    await navidrome.list_users(info["token"])
    _set_session(response, request.headers, request.url.scheme, user, True)
    return {"user": user, "account": settings.nd_user}


@app.get("/api/setup/folder")
async def setup_folder(user: str = Depends(admin_user)):
    return {"libraries": await setup.libraries(), "folder_ok": setup.folder_ok(), "path": str(settings.download_dir),
            "nd_library_id": settings.nd_library_id, "nd_download_prefix": settings.nd_download_prefix}


@app.post("/api/setup/plugin")
async def setup_plugin(body: PluginBody, user: str = Depends(admin_user)):
    try:
        return await setup.plugin(body.username, body.password, body.hub_url)
    except setup.SetupError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, _plain(e))


@app.get("/api/setup/musichub.ndp")
async def setup_plugin_file(user: str = Depends(admin_user)):
    if not setup.PLUGIN_FILE.is_file():
        raise HTTPException(404, "this Music Hub was built without the plugin")
    return FileResponse(setup.PLUGIN_FILE, media_type="application/octet-stream", filename="musichub.ndp")


@app.get("/api/admin/legal")
async def legal(user: str = Depends(admin_user)):
    return {"ok": setup.legal_ok()}


@app.post("/api/admin/legal")
async def legal_accept(user: str = Depends(admin_user)):
    setup.accept_legal(user)
    log.info("legal notice confirmed by %s", user)
    return {"ok": True}


# ------------------------------------------------------------------ server settings (admins)
@app.get("/api/admin/settings")
async def get_settings(user: str = Depends(admin_user)):
    return options.listing()


@app.put("/api/admin/settings")
async def put_settings(changes: dict, user: str = Depends(admin_user)):
    try:
        wanted = options._clean("download_sources", changes.get("download_sources") or [])
        if set(wanted) - set(settings.download_sources) and not setup.legal_ok():
            raise HTTPException(409, "Confirm the legal notice first")
        options.save(changes)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    log.info("settings changed by %s: %s", user, ", ".join(changes))  # names only, values may be secret
    return options.listing()


def _plain(e: Exception) -> str:
    # httpx names the address it called, and those carry tokens
    return re.sub(r"\s+for url '.*", "", (str(e) or type(e).__name__).split("\nFor more")[0])[:200]


async def _check(name: str, on: bool, look) -> dict:
    if not on:
        return {"id": name, "state": "off", "detail": ""}
    try:
        return {"id": name, "state": "ok", "detail": await asyncio.wait_for(look(), 8) or ""}
    except asyncio.TimeoutError:
        return {"id": name, "state": "error", "detail": "no answer"}
    except Exception as e:
        return {"id": name, "state": "error", "detail": _plain(e)}


@app.get("/api/admin/status")
async def server_status(user: str = Depends(admin_user)):
    """What Music Hub is connected to, and whether it answers."""
    async def nd():
        return f"Version {(await navidrome.call('ping')).get('serverVersion') or '?'}"

    async def engine():
        r = await proxy._http.get(f"{settings.engine_url}/health", timeout=6)
        r.raise_for_status()

    async def yt():
        v = ytdlp.version()
        if not v:
            raise RuntimeError("yt-dlp is not installed")
        return f"yt-dlp {v}"

    async def px():
        return f"{len(await plex.accounts())} accounts"

    async def dz():
        await catalog.deezer.get("/search/track", q="music", limit=1)

    async def plugin():
        ago = time.time() - float(db.kv_get("plugin_seen", "0") or 0)
        if ago > 900:
            raise RuntimeError("has not called yet" if ago > 1e9 else f"last seen {int(ago / 60)} minutes ago")

    async def speakers():
        return f"{len(sonos._speakers)} speakers"
    free = shutil.disk_usage(settings.download_dir).free if settings.download_dir.is_dir() else None
    counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM downloads GROUP BY status")}
    return {
        "services": await asyncio.gather(
            _check("navidrome", True, nd), _check("plugin", bool(settings.ingest_secret), plugin),
            _check("engine", bool(settings.engine_url), engine), _check("deezer", True, dz),
            _check("ytdlp", "ytdlp" in settings.download_sources, yt),
            _check("plex", settings.plex_enabled, px), _check("sonos", sonos.enabled(), speakers)),
        "ytdlp": await ytdlp.status(), "downloads": counts, "free_bytes": free,
        "folder_ok": os.access(settings.download_dir, os.W_OK),
    }


@app.post("/api/admin/ytdlp/update")
async def update_ytdlp(user: str = Depends(admin_user)):
    try:
        return {"version": await ytdlp.update()}
    except Exception as e:
        raise HTTPException(502, str(e)[:300])


# ------------------------------------------------------------------ search + downloads
@app.get("/api/search")
async def search(q: str, user: str = Depends(current_user)):
    q = q.strip()
    if len(q) < 2:
        return {"library": {}, "spotify": {}, "spotify_error": None, "source": "spotify"}

    async def sp():
        try:
            res, source = await catalog.search(q, "track,album,playlist", 12)
            return res, None, source
        except Exception as e:
            return {}, str(e), "deezer"

    lib, (spot, err, source) = await asyncio.gather(navidrome.search(q, songs=25, albums=10, artists=6), sp())
    have = {db.track_key(s.get("artist", ""), s.get("title", "")) for s in lib.get("song") or []}
    have_albums = {(db.norm(a.get("artist", "")), db.norm(a.get("name", ""))) for a in lib.get("album") or []}
    try:
        await libindex.find("", "")  # builds the index once (later lookups are in memory)
        indexed = True
    except Exception:
        log.exception("library index unavailable for search")
        indexed = False
    for t in spot.get("tracks") or []:
        # Spotify understands typos and half-remembered titles better than Navidrome's search:
        # each of its songs that the library has comes with that library song (the whole
        # library through the index, not only what Navidrome found for the query)
        hit = await libindex.find(t.get("artists", ""), t.get("name", "")) if indexed else None
        t["library_song"] = hit
        t["in_library"] = hit is not None or db.track_key(t.get("artists", ""), t.get("name", "")) in have
        t["download"] = downloader.existing(t["spotify_id"])
    for a in spot.get("albums") or []:
        a["in_library"] = (db.norm(db.primary_artist(a.get("artists", ""))), db.norm(a.get("name", ""))) in have_albums
        a["download"] = downloader.existing(a["id"])
    return {"library": lib, "spotify": spot, "spotify_error": err, "source": source}


class DownloadBody(BaseModel):
    kind: str = Field(pattern="^(track|album)$")
    spotify_id: str = Field(pattern=r"^([A-Za-z0-9]{10,40}|deezer:[0-9]{1,20})$")
    title: str = ""
    artist: str = ""
    image: str = ""
    priority: bool = False  # someone wants to play it now


@app.post("/api/downloads")
async def add_download(body: DownloadBody, user: str = Depends(current_user)):
    try:
        return downloader.enqueue(user, body.kind, body.spotify_id, body.title, body.artist, body.image,
                                  priority=body.priority)
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.get("/api/downloads/{row_id}")
async def get_download(row_id: int, user: str = Depends(current_user)):
    """One download; once a song is done and Navidrome has scanned it, "song" is its Subsonic entry."""
    r = db.q1("SELECT * FROM downloads WHERE id=?", (row_id,))
    if not r:
        raise HTTPException(404, "no such download")
    row = dict(r)
    row["song"] = None
    if row["status"] == "done" and row["kind"] == "track":
        try:
            res = await navidrome.search(f"{db.primary_artist(row['artist'] or '')} {row['title'] or ''}",
                                         songs=15, albums=0, artists=0)
            hit = db.best_song(res.get("song") or [], row["artist"] or "", row["title"] or "")
        except Exception:
            hit = None
        if hit:
            row["song"] = hit
            if row.get("nd_id") != hit["id"]:
                db.ex("UPDATE downloads SET nd_id=? WHERE id=?", (hit["id"], row_id))
                row["nd_id"] = hit["id"]
    return row


@app.get("/api/downloads")
async def list_downloads(user: str = Depends(current_user)):
    return [dict(r) for r in db.q("SELECT * FROM downloads ORDER BY id DESC LIMIT 60")]


@app.post("/api/downloads/{row_id}/retry")
async def retry_download(row_id: int, user: str = Depends(current_user)):
    downloader.retry(row_id)
    return {"ok": True}


# ------------------------------------------------------------------ Spotify playlist imports
_PL_ID = r"^[A-Za-z0-9]{10,40}$"


@app.get("/api/spotify/playlist/{source_id}")
async def spotify_playlist(source_id: str, user: str = Depends(current_user)):
    """A Spotify playlist with each song marked if it is already in the library."""
    if not re.match(_PL_ID, source_id):
        raise HTTPException(400, "not a Spotify playlist id")
    try:
        pl = await importer.playlist(source_id)
    except Exception as e:
        raise HTTPException(503, f"could not read this playlist right now ({e})")
    for t, nd in zip(pl["tracks"], await importer.match_all(pl["tracks"])):
        t["nd_id"] = nd
    return pl


@app.get("/api/spotify/playlist/{source_id}/preview")
async def spotify_playlist_preview(source_id: str, match: bool = False, user: str = Depends(current_user)):
    """The playlist to show at once (its first 100 songs when "partial");
    match=true also marks the songs already in the library."""
    if not re.match(_PL_ID, source_id):
        raise HTTPException(400, "not a Spotify playlist id")
    try:
        pl = await importer.preview(source_id)
    except Exception as e:
        raise HTTPException(503, f"no preview for this playlist ({e})")
    if match:
        for t, nd in zip(pl["tracks"], await importer.match_all(pl["tracks"])):
            t["nd_id"] = nd
    return pl


class ImportBody(BaseModel):
    source_id: str = Field(pattern=_PL_ID)


@app.post("/api/imports")
async def start_import(body: ImportBody, request: Request, user: str = Depends(current_user)):
    """Needs the caller's Subsonic token (X-Subsonic-U/T/S): the playlist is created as them."""
    cred = importer.cred_from_headers(request.headers)
    if not cred or cred["u"].strip().lower() != user.strip().lower():
        raise HTTPException(400, "send your own Subsonic credentials (X-Subsonic-U/T/S) to import")
    if not await importer.check_cred(cred):
        raise HTTPException(401, "Navidrome rejected those credentials")
    try:
        return await importer.start(user, cred, body.source_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("import")
        raise HTTPException(503, str(e))


@app.get("/api/imports")
async def list_imports(user: str = Depends(current_user)):
    return importer.listing(user)


@app.get("/api/imports/{imp_id}")
async def get_import(imp_id: int, user: str = Depends(current_user)):
    try:
        return importer.get(imp_id, user)
    except KeyError:
        raise HTTPException(404)


@app.post("/api/imports/{imp_id}/cancel")
async def cancel_import(imp_id: int, user: str = Depends(current_user)):
    importer.cancel(imp_id, user)
    return {"ok": True}


# ------------------------------------------------------------------ songs to get (suggestions)
def _own_cred(request: Request, user: str) -> dict:
    cred = importer.cred_from_headers(request.headers)
    if not cred or cred["u"].strip().lower() != user.strip().lower():
        raise HTTPException(400, "send your own Subsonic credentials (X-Subsonic-U/T/S)")
    return cred


@app.get("/api/suggestions")
async def get_suggestions(request: Request, n: int = 30, fresh: bool = False, user: str = Depends(current_user)):
    try:
        return await suggestions.suggestions(user, _own_cred(request, user), max(1, min(n, 80)), fresh)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(503, str(e))


class SuggestionDownloadBody(BaseModel):
    spotify_ids: list[str] = Field(min_length=1, max_length=80)


@app.post("/api/suggestions/download")
async def download_suggestions(body: SuggestionDownloadBody, request: Request, user: str = Depends(current_user)):
    cred = _own_cred(request, user)
    if not await importer.check_cred(cred):
        raise HTTPException(401, "Navidrome rejected those credentials")
    try:
        return await suggestions.download(user, cred, body.spotify_ids)
    except ValueError as e:
        raise HTTPException(400, str(e))


class AutoBody(BaseModel):
    per_week: int = Field(ge=0, le=50)


@app.get("/api/suggestions/auto")
async def get_auto(user: str = Depends(current_user)):
    return suggestions.auto_get(user)


@app.put("/api/suggestions/auto")
async def set_auto(body: AutoBody, request: Request, user: str = Depends(current_user)):
    cred = _own_cred(request, user)
    if body.per_week and not await importer.check_cred(cred):
        raise HTTPException(401, "Navidrome rejected those credentials")
    return suggestions.auto_set(user, cred, body.per_week)


# ------------------------------------------------------------------ stats
@app.get("/api/stats")
async def get_stats(period: str = "month", source: str = "all", year: int | None = None,
                    user: str = Depends(current_user)):
    start, end = stats.period(period, year)
    return await asyncio.to_thread(stats.summary, user, start, end, None if source == "all" else source)


@app.get("/api/recent")
async def get_recent(user: str = Depends(current_user)):
    return stats.recent(user)


@app.get("/api/years")
async def get_years(user: str = Depends(current_user)):
    return stats.years(user)


@app.get("/api/rewind")
async def get_rewind(year: int, user: str = Depends(current_user)):
    data = await asyncio.to_thread(stats.rewind, user, year)
    for a in data.get("top_artists") or []:
        if not a.get("artist_id"):
            try:
                a["artist_id"] = await navidrome.artist_id(a["name"])
            except Exception:
                pass
    return data


def _cover_ids(data: dict) -> set[str]:
    ids: set[str] = set()
    for key in ("top_tracks", "top_albums"):
        ids |= {x["album_id"] for x in data.get(key) or [] if x.get("album_id")}
    ids |= {"ar-" + x["artist_id"] for x in data.get("top_artists") or [] if x.get("artist_id")}
    ids |= {x["album_id"] for x in (data.get("soundtrack") or {}).values() if x.get("album_id")}
    oldest = (data.get("musical_age") or {}).get("oldest") or {}
    if oldest.get("album_id"):
        ids.add(oldest["album_id"])
    return ids


class ShareBody(BaseModel):
    year: int


@app.post("/api/rewind/share")
async def share_rewind(body: ShareBody, user: str = Depends(current_user)):
    """Freeze this Rewind into a public, read-only snapshot (no music, no login needed)."""
    data = await get_rewind(body.year, user)
    if data.get("empty"):
        raise HTTPException(404, "no plays that year")
    data.pop("soundtrack", None)  # the library is not streamed to the public
    old = db.q1("SELECT token FROM shares WHERE user=? AND year=?", (user, body.year))
    token = old["token"] if old else secrets.token_urlsafe(9)
    db.ex("INSERT OR REPLACE INTO shares(token,user,year,data,created) VALUES(?,?,?,?,?)",
          (token, user, body.year, json.dumps({**data, "user": user}), time.time()))
    return {"token": token, "path": f"/r/{token}"}


@app.delete("/api/rewind/share/{token}")
async def unshare_rewind(token: str, user: str = Depends(current_user)):
    db.ex("DELETE FROM shares WHERE token=? AND user=?", (token, user))
    return {"ok": True}


def _share(token: str) -> dict:
    r = db.q1("SELECT data FROM shares WHERE token=?", (token,))
    if not r:
        raise HTTPException(404, "This Rewind is no longer shared")
    return json.loads(r["data"])


@app.get("/api/public/rewind/{token}")
async def public_rewind(token: str):
    return _share(token)


@app.get("/api/public/cover/{token}")
async def public_cover(token: str, id: str, size: int = 300):
    if id not in _cover_ids(_share(token)):
        raise HTTPException(404)
    return await _cover(id, size)


# ------------------------------------------------------------------ accounts (admins)
@app.get("/api/admin/accounts")
async def admin_accounts(user: str = Depends(admin_user)):
    if settings.plex_enabled:
        try:
            await plex.accounts()
        except Exception as e:
            log.warning("plex accounts: %s", e)
    stats_by = {r["account"]: dict(r) for r in db.q(
        "SELECT account, COUNT(*) plays, MAX(ts) last_ts FROM plays WHERE source='plex' GROUP BY account")}
    plex_rows = []
    for r in db.q("SELECT account, plex_name, nd_user FROM plex_links ORDER BY account"):
        st = stats_by.get(r["account"], {})
        if not r["plex_name"] and not st:
            continue  # Plex's nameless system account
        plex_rows.append({"account": r["account"], "name": r["plex_name"] or f"Account {r['account']}",
                          "nd_user": r["nd_user"], "plays": st.get("plays", 0), "last_ts": st.get("last_ts")})
    plex_rows.sort(key=lambda x: -x["plays"])
    nd_plays = {r["user"]: r["n"] for r in db.q("SELECT user, COUNT(*) n FROM plays WHERE source='navidrome' GROUP BY user")}
    users = [{"userName": r["user_name"], "name": r["name"], "isAdmin": bool(r["is_admin"]), "lastLogin": r["last_login"],
              "plays": nd_plays.get(r["user_name"], 0)}
             for r in db.q("SELECT * FROM nd_users ORDER BY lower(user_name)") if r["user_name"] != settings.nd_user]
    return {"plex": plex_rows, "nd_users": users}


class LinkBody(BaseModel):
    nd_user: str | None = None


@app.put("/api/admin/accounts/{account}")
async def admin_link(account: str, body: LinkBody, user: str = Depends(admin_user)):
    if body.nd_user and not db.q1("SELECT 1 FROM nd_users WHERE user_name=?", (body.nd_user,)):
        raise HTTPException(404, "unknown Navidrome user")
    moved = db.link_plex(account, body.nd_user)
    return {"ok": True, "moved_plays": moved}


class NewUserBody(BaseModel):
    username: str = Field(min_length=2, max_length=40, pattern=r"^[\w.\-äöüÄÖÜß ]+$")
    name: str = ""
    password: str = Field(min_length=6)
    admin_password: str
    link_account: str | None = None


@app.post("/api/admin/nd-users")
async def admin_create_user(body: NewUserBody, user: str = Depends(admin_user)):
    """Create a Navidrome account (needs the admin's password, used for this request only)."""
    info = await navidrome.native_login(user, body.admin_password)
    if not info or not info.get("isAdmin"):
        raise HTTPException(403, "The admin password is wrong")
    username, name = body.username.strip(), body.name.strip() or body.username.strip()
    try:
        await navidrome.create_user(info["token"], username, name, body.password)  # answers with just {"id"}
    except navidrome.NavidromeError as e:
        raise HTTPException(400, f"Navidrome: {e}")
    await navidrome.list_users(info["token"])
    if body.link_account:
        db.link_plex(body.link_account, username)
    return {"userName": username, "name": name, "linked": body.link_account}


@app.get("/api/sync-status")
async def sync_status(user: str = Depends(current_user)):
    r = db.q1("SELECT SUM(resolved=0) todo, SUM(resolved=1) matched, SUM(resolved=2) unmatched FROM tracks")
    src = {x["source"]: x["n"] for x in db.q("SELECT source, COUNT(*) n FROM plays WHERE user=? GROUP BY source", (user,))}
    return {"tracks": dict(r), "plays": src}


async def _cover(id: str, size: int) -> Response:
    r = await navidrome.raw("getCoverArt", id=id, size=min(size, 1200))
    if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
        raise HTTPException(404)
    return Response(r.content, media_type=r.headers["content-type"],
                    headers={"Cache-Control": "public, max-age=86400"})


# ------------------------------------------------------------------ plugin ingest
class Scrobble(BaseModel):
    id: str
    ts: int


class IngestBody(BaseModel):
    user: str
    scrobbles: list[Scrobble]


def _plugin_auth(authorization: str) -> None:
    if not settings.ingest_secret or not hmac.compare_digest(authorization, f"Bearer {settings.ingest_secret}"):
        raise HTTPException(401, "bad ingest secret")
    db.kv_set("plugin_seen", int(time.time()))


@app.post("/api/plugin/scan-queue")
async def scan_queue(authorization: str = Header("")):
    """The Navidrome plugin collects folders to scan (it holds the admin rights)."""
    _plugin_auth(authorization)
    return {"targets": downloader.pop_scans()}


@app.post("/api/plugin/star-queue")
async def star_queue(authorization: str = Header("")):
    """Songs the plugin should heart, per user (stars must be set as that user)."""
    _plugin_auth(authorization)
    return {"stars": downloader.pop_stars()}


@app.get("/api/plugin/plays")
async def export_plays(after: int = 0, limit: int = 5000, authorization: str = Header("")):
    """Play history (Navidrome + Plex) for the Tonearm recommendation engine, by row id."""
    _plugin_auth(authorization)
    rows = db.q("SELECT p.id, p.source, p.user, p.ts, p.artist, p.title, p.track_key, "
                "COALESCE(CASE WHEN p.source='navidrome' THEN NULLIF(p.ext_id,'') END, t.nd_id) AS nd_id "
                "FROM plays p LEFT JOIN tracks t ON t.track_key = p.track_key WHERE p.id > ? ORDER BY p.id LIMIT ?",
                (after, max(1, min(limit, 10000))))
    return {"plays": [dict(r) for r in rows]}


# ------------------------------------------------------------------ Tonearm engine pass-through
# Playlist covers: Navidrome's native API, called with the listener's own Navidrome token so
# Navidrome itself checks the playlist is theirs. The renewed token comes back in the header.
_ND_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@app.api_route("/api/playlists/{pid}/image", methods=["POST", "DELETE"])
async def playlist_image(pid: str, request: Request, user: str = Depends(current_user)):
    if not _ND_ID.match(pid):
        raise HTTPException(400, "bad playlist id")
    token = request.headers.get("x-nd-authorization", "")
    if not token:
        raise HTTPException(401, "Navidrome token missing")
    body = await request.body() if request.method == "POST" else b""
    if len(body) > 12 << 20:
        raise HTTPException(413, "image larger than 12 MB")
    headers = {"X-ND-Authorization": token}
    if request.method == "POST":
        headers["Content-Type"] = request.headers.get("content-type", "")
    r = await proxy._http.request(request.method, f"{settings.nd_url}/api/playlist/{pid}/image",
                                  content=body or None, headers=headers, timeout=60)
    renewed = {"X-ND-Authorization": r.headers["x-nd-authorization"]} if "x-nd-authorization" in r.headers else {}
    if r.status_code >= 400:
        detail = {401: "Navidrome token expired", 403: "only the playlist's owner can change its cover",
                  404: "playlist not found"}.get(r.status_code, r.text.strip()[:200] or f"Navidrome answered {r.status_code}")
        return Response(json.dumps({"detail": detail}), status_code=r.status_code, media_type="application/json", headers=renewed)
    log.info("playlist %s cover %s by %s", pid, "set" if request.method == "POST" else "reset", user)
    return Response(json.dumps({"ok": True}), media_type="application/json", headers=renewed)


# ------------------------------------------------------------------ lyrics
@app.get("/api/lyrics/{song_id}")
async def song_lyrics(song_id: str, internet: bool = True, user: str = Depends(current_user)):
    """The song's lyrics: Navidrome's timed ones, else LRCLIB's (found once, kept for everyone);
    internet=false: only Navidrome's."""
    if not _ND_ID.match(song_id):
        raise HTTPException(400, "bad song id")
    return await lyrics.for_song(song_id, internet=internet)


# ------------------------------------------------------------------ playlist share links
# A link anyone can open: the playlist's name, cover and songs (no music, like a Rewind share).
# Music Hub reads it as its service user, which sees only public playlists: Tonearm makes a
# playlist public before asking for its link, and the page stops working when it is private again.
async def _public_playlist(pid: str) -> dict:
    try:
        return (await navidrome.call("getPlaylist", id=pid)).get("playlist") or {}
    except Exception:
        raise HTTPException(404, "This playlist is no longer shared")


@app.post("/api/playlists/{pid}/share")
async def share_playlist(pid: str, request: Request, user: str = Depends(current_user)):
    if not _ND_ID.match(pid):
        raise HTTPException(400, "bad playlist id")
    pl = await _public_playlist(pid)
    if (pl.get("owner") or "").lower() != user.lower() and not pl.get("public"):
        raise HTTPException(403, "only shared playlists can get a link")
    old = db.q1("SELECT token FROM playlist_shares WHERE pid=?", (pid,))
    token = old["token"] if old else secrets.token_urlsafe(9)
    if not old:
        db.ex("INSERT INTO playlist_shares(token,pid,user,created) VALUES(?,?,?,?)", (token, pid, user, time.time()))
    base = str(request.base_url).rstrip("/")
    return {"token": token, "path": f"/p/{token}", "url": f"{base}/p/{token}"}


def _shared_pid(token: str) -> str:
    r = db.q1("SELECT pid FROM playlist_shares WHERE token=?", (token,))
    if not r:
        raise HTTPException(404, "This playlist is no longer shared")
    return r["pid"]


@app.get("/api/public/playlist/{token}")
async def public_playlist(token: str):
    pl = await _public_playlist(_shared_pid(token))
    if not pl.get("public"):
        raise HTTPException(404, "This playlist is no longer shared")
    return {
        "name": pl.get("name") or "", "owner": pl.get("owner") or "", "comment": pl.get("comment") or "",
        "cover": pl.get("coverArt") or "", "duration": pl.get("duration") or 0,
        "songs": [{"title": e.get("title") or "", "artist": e.get("artist") or "", "album": e.get("album") or "",
                   "duration": e.get("duration") or 0, "cover": e.get("albumId") or e.get("coverArt") or ""}
                  for e in pl.get("entry") or []],
    }


@app.get("/api/public/playlist/{token}/cover")
async def public_playlist_cover(token: str, id: str, size: int = 300):
    pl = await _public_playlist(_shared_pid(token))
    ok = {pl.get("coverArt")} | {e.get("albumId") for e in pl.get("entry") or []} | {e.get("coverArt") for e in pl.get("entry") or []}
    if not pl.get("public") or id not in ok - {None, ""}:
        raise HTTPException(404)
    return await _cover(id, size)


# ------------------------------------------------------------------ collaborative playlists
# The owner switches it on from Tonearm (with their own Subsonic token in the headers); the
# playlist is public so others see it, and anyone signed in may then add songs, written as the
# owner. Music Hub remembers who added what.
class CollabBody(BaseModel):
    on: bool


class CollabAddBody(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)


def _collab(pid: str):
    return db.q1("SELECT pid, owner, cred FROM playlist_collab WHERE pid=?", (pid,))


@app.post("/api/playlists/{pid}/collab")
async def set_collab(pid: str, body: CollabBody, request: Request, user: str = Depends(current_user)):
    if not _ND_ID.match(pid):
        raise HTTPException(400, "bad playlist id")
    cred = _own_cred(request, user)
    try:
        pl = (await importer._as_user(cred, "getPlaylist", [("id", pid)])).get("playlist") or {}
    except Exception:
        raise HTTPException(404, "playlist not found")
    if (pl.get("owner") or "").lower() != user.lower():
        raise HTTPException(403, "only the playlist's owner can make it collaborative")
    if body.on:
        if not pl.get("public"):
            await importer._as_user(cred, "updatePlaylist", [("playlistId", pid), ("public", "true")])
        db.ex("INSERT OR REPLACE INTO playlist_collab(pid,owner,cred,created) VALUES(?,?,?,?)",
              (pid, pl.get("owner") or user, json.dumps(cred), time.time()))
    else:
        db.ex("DELETE FROM playlist_collab WHERE pid=?", (pid,))
    log.info("playlist %s collaborative %s by %s", pid, body.on, user)
    return {"ok": True, "collaborative": body.on}


@app.get("/api/playlists/collab")
async def list_collab(user: str = Depends(current_user)):
    """Every collaborative playlist on the server, with who owns it."""
    return {"playlists": [{"id": r["pid"], "owner": r["owner"]} for r in db.q("SELECT pid, owner FROM playlist_collab")]}


@app.get("/api/playlists/{pid}/collab")
async def collab_info(pid: str, user: str = Depends(current_user)):
    """Whether a playlist is collaborative, and who added which song (song id → user)."""
    r = _collab(pid)
    if not r:
        return {"collaborative": False, "added_by": {}}
    adds = db.q("SELECT song, user FROM playlist_collab_adds WHERE pid=? ORDER BY ts", (pid,))
    return {"collaborative": True, "owner": r["owner"], "added_by": {a["song"]: a["user"] for a in adds}}


@app.post("/api/playlists/{pid}/collab/add")
async def collab_add(pid: str, body: CollabAddBody, user: str = Depends(current_user)):
    r = _collab(pid)
    if not r:
        raise HTTPException(404, "this playlist is not collaborative")
    if any(not _ND_ID.match(i) for i in body.ids):
        raise HTTPException(400, "bad song id")
    cred = json.loads(r["cred"])
    try:
        await importer._as_user(cred, "updatePlaylist", [("playlistId", pid)] + [("songIdToAdd", i) for i in body.ids])
    except navidrome.NavidromeError as e:
        if await importer.check_cred(cred):
            raise HTTPException(503, f"Navidrome did not add the songs: {e}")
        # the owner changed their password: the kept token is useless, so it goes
        db.ex("DELETE FROM playlist_collab WHERE pid=?", (pid,))
        raise HTTPException(409, "the owner's sign-in changed; ask them to switch collaboration on again")
    now = time.time()
    with db.tx() as c:
        c.executemany("INSERT INTO playlist_collab_adds(pid,song,user,ts) VALUES(?,?,?,?)", [(pid, i, user, now) for i in body.ids])
    log.info("playlist %s: %d song(s) added by %s", pid, len(body.ids), user)
    return {"ok": True}


# ------------------------------------------------------------------ Tonearm Connect
@app.websocket("/api/connect")
async def connect_ws(ws: WebSocket):
    s, _ = await _session_of(ws)
    if not s:
        await ws.close(code=4401)
        return
    await connect.serve(ws, s[0])


# Sonos speakers fetch the songs Music Hub put on their queue here (signed links, see sonos.py)
@app.api_route("/sonos/stream/{name}", methods=["GET", "HEAD"], include_in_schema=False)
async def sonos_stream(name: str, request: Request, u: str = "", k: str = ""):
    sid = name.rsplit(".", 1)[0]
    if not sonos.check("s", sid, u, k):
        raise HTTPException(404)
    head = request.method == "HEAD"
    status, headers, body = await sonos.stream(sid, u, request.headers.get("range"), head=head)
    if body is None:
        raise HTTPException(502, "Navidrome did not stream the song")
    if head:
        return Response(status_code=status, headers=headers)
    return StreamingResponse(body, status_code=status, headers=headers)


# A Sonos in an exact-sync group plays the group's live stream from here (sonos_live.py)
@app.get("/sonos/live/{uid}/{k}.mp3", include_in_schema=False)
async def sonos_live_stream(uid: str, k: str):
    sp = sonos.speaker(uid)
    if sp is None or not sp.live_check(k) or sp.live is None:
        raise HTTPException(404)
    live = sp.live
    q = live.listen()

    async def body():
        try:
            while live.running:
                try:
                    # Starlette takes bytes (or str): a bytearray ended every listener at once
                    yield bytes(await asyncio.wait_for(q.get(), 5))
                except asyncio.TimeoutError:
                    return
        finally:
            live.unlisten(q)
    return StreamingResponse(body(), media_type="audio/mpeg", headers={"icy-name": "Tonearm group", "Cache-Control": "no-cache"})


# A member's microphone recording for a Sonos calibration (sonos.py asked for it by a one-time
# token): raw s16le mono 48 kHz, X-Start = Music Hub's clock (ms) at its first sample; or
# X-Decline when it cannot record now
@app.post("/api/sonos/calibrate/{tok}", include_in_schema=False)
async def sonos_calibrate_upload(tok: str, request: Request, x_start: float = Header(0), x_decline: str = Header("")):
    if x_decline:  # the device cannot record now: the next one is asked at once
        return {"ok": sonos_calib.deliver(tok, b"", 0)}
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > 4_000_000:
            raise HTTPException(413)
    if not x_start or not sonos_calib.deliver(tok, bytes(body), x_start):
        raise HTTPException(404)
    return {"ok": True}


@app.get("/sonos/art/{cover}", include_in_schema=False)
async def sonos_art(cover: str, u: str = "", k: str = ""):
    if not sonos.check("a", cover, u, k):
        raise HTTPException(404)
    r = await navidrome.raw("getCoverArt", id=cover, size=600)
    if r.status_code != 200:
        raise HTTPException(404)
    return Response(r.content, media_type=r.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "public, max-age=86400"})


# Clients reach the recommendation engine through the Hub, so one server address is enough.
# The engine checks the caller's Subsonic token itself; this only forwards.
@app.api_route("/engine/{path:path}", methods=["GET", "POST"], include_in_schema=False)
async def engine_proxy(path: str, request: Request):
    if not settings.engine_url:
        raise HTTPException(404, "no recommendation engine configured (ENGINE_URL)")
    headers = {k: v for k, v in request.headers.items()
               if k.lower().startswith("x-subsonic-") or k.lower() in ("content-type", "accept")}
    try:
        r = await proxy._http.request(request.method, f"{settings.engine_url}/{path}",
                                      params=list(request.query_params.multi_items()),
                                      content=await request.body(), headers=headers, timeout=60)
    except Exception as e:
        raise HTTPException(503, f"engine unreachable: {e}")
    return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


@app.post("/api/ingest/navidrome")
async def ingest(body: IngestBody, authorization: str = Header("")):
    _plugin_auth(authorization)
    return await _ingest(body.user, body.scrobbles)


class PlaysBody(BaseModel):
    scrobbles: list[Scrobble] = Field(default_factory=list, max_length=2000)


@app.post("/api/plays")
async def add_plays(body: PlaysBody, user: str = Depends(current_user)):
    """Plays a Tonearm app made without a connection, sent once it is back. Navidrome gets them
    too, but with their original (older) time they land behind the plugin's sync marker, so they
    are recorded here directly; (user, time, song) keeps them from counting twice."""
    return await _ingest(user, body.scrobbles)


async def _ingest(user: str, scrobbles) -> dict:
    added = 0
    for s in scrobbles:
        song = await navidrome.get_song(s.id)
        if not song:
            continue
        ts = s.ts // 1000 if s.ts > 10**11 else s.ts  # accept ms or s
        artist = song.get("artist") or ""
        if db.add_play("navidrome", user, ts, artist, song.get("album") or "", song.get("title") or "",
                       song.get("duration"), s.id):
            added += 1
        db.ex("UPDATE tracks SET nd_id=?, album_id=?, artist_id=?, genre=?, duration=?, year=?, resolved=1 "
              "WHERE track_key=? AND resolved != 1",
              (song.get("id"), song.get("albumId"), song.get("artistId"), song.get("genre"), song.get("duration"),
               song.get("year"), db.track_key(artist, song.get("title") or "")))
    return {"added": added, "received": len(scrobbles)}


@app.get("/api/health")
async def health():
    return {"ok": True}


# ------------------------------------------------------------------ web app
@app.middleware("http")
async def asset_caching(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/assets/"):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"  # Vite file names carry a hash
    return resp


(STATIC / "assets").mkdir(parents=True, exist_ok=True)
app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
async def spa(path: str):
    f = (STATIC / path).resolve()
    if path and f.is_file() and STATIC.resolve() in f.parents:  # favicon etc. from Vite's public/
        return FileResponse(f)
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})
