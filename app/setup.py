"""First start: the web page connects Music Hub to Navidrome, so nobody has to write secrets into a
file. A Navidrome admin signs in once; Music Hub makes an account of its own there, installs its
plugin, and keeps what it made up (account password, secrets) in its database. The admin's password
is used and forgotten. Values in the environment win, then nothing here is asked.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import time
from pathlib import Path

import httpx

from . import db, navidrome
from .config import settings

log = logging.getLogger("musichub.setup")
PLUGIN_FILE = Path(__file__).resolve().parent.parent / "plugin" / "musichub.ndp"
PLUGINS_DIR = Path(os.environ.get("PLUGINS_DIR", "/plugins"))  # Navidrome's plugins folder, when mounted here
KEEP = ("nd_url", "nd_user", "nd_pass", "ingest_secret", "session_secret")
_lock = asyncio.Lock()


class SetupError(Exception):
    pass


def _saved() -> dict:
    return json.loads(db.kv_get("setup", "{}") or "{}")


def apply() -> None:
    """At the start: what an earlier setup saved, wherever the environment says nothing."""
    saved = _saved()
    if not os.environ.get("SESSION_SECRET", "").strip() and "session_secret" not in saved:
        saved["session_secret"] = settings.session_secret  # sign-ins survive a restart
        db.kv_set("setup", json.dumps(saved))
    env = {"nd_url": "ND_URL", "nd_user": "ND_ADMIN_USER", "nd_pass": "ND_ADMIN_PASS",
           "ingest_secret": "INGEST_SECRET", "session_secret": "SESSION_SECRET"}
    for k in KEEP:
        if saved.get(k) and not os.environ.get(env[k], "").strip():
            setattr(settings, k, saved[k])


def _keep(**values) -> None:
    db.kv_set("setup", json.dumps({**_saved(), **values}))
    for k, v in values.items():
        setattr(settings, k, v)


def needed() -> bool:
    return not (settings.nd_user and settings.nd_pass)


def folder_ok() -> bool:
    d = settings.download_dir
    return d.is_dir() and os.access(d, os.W_OK)


async def _admin(url: str, user: str, password: str) -> dict:
    """Navidrome's answer to an admin's sign-in, with the token for its own API."""
    try:
        r = await navidrome._http.post(f"{url}/auth/login", json={"username": user, "password": password}, timeout=10)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise SetupError(f"Navidrome does not answer at {url} ({type(e).__name__}). In Docker, use the container's name, "
                         "for example http://navidrome:4533, and put both in the same network.")
    if r.status_code in (401, 403):
        raise SetupError("Wrong Navidrome user name or password")
    try:
        info = r.json()
        info["token"]
    except (ValueError, KeyError, TypeError):
        raise SetupError(f"There is something at {url}, but it does not look like Navidrome")
    if not info.get("isAdmin"):
        raise SetupError("This Navidrome account is not an admin")
    return info


async def connect(url: str, user: str, password: str) -> dict:
    """Step 1. Returns the admin's sign-in."""
    async with _lock:
        if not needed():
            raise SetupError("Music Hub is already set up")
        url = url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            url = "http://" + url
        info = await _admin(url, user, password)
        head = navidrome._bearer(info["token"])
        r = await navidrome._http.get(f"{url}/api/user", params={"_start": 0, "_end": 1000}, headers=head)
        r.raise_for_status()
        taken = {(u.get("userName") or "").lower() for u in r.json()}
        name = next(n for n in ["musichub"] + [f"musichub{i}" for i in range(2, 1000)] if n not in taken)
        mine = secrets.token_urlsafe(24)
        r = await navidrome._http.post(f"{url}/api/user", headers=head, json={
            "userName": name, "name": "Music Hub", "email": "", "password": mine, "isAdmin": False})
        if r.status_code >= 300:
            raise SetupError(f"Navidrome did not create the account for Music Hub ({r.status_code})")
        _keep(nd_url=url, nd_user=name, nd_pass=mine, ingest_secret=settings.ingest_secret or secrets.token_hex(32))
        log.info("set up with Navidrome at %s, account %s", url, name)
        return info


async def libraries() -> list[dict]:
    folders = (await navidrome.call("getMusicFolders")).get("musicFolders", {}).get("musicFolder") or []
    return [{"id": int(f["id"]), "name": f.get("name") or f"Library {f['id']}"} for f in folders]


def _place_plugin() -> str:
    """Put the plugin into Navidrome's folder: "ok", "no-folder" (not mounted) or "no-file"."""
    if not PLUGIN_FILE.is_file():
        return "no-file"
    if not PLUGINS_DIR.is_dir() or not os.access(PLUGINS_DIR, os.W_OK):
        return "no-folder"
    part = PLUGINS_DIR / ".musichub.part"
    shutil.copyfile(PLUGIN_FILE, part)
    part.replace(PLUGINS_DIR / "musichub.ndp")
    return "ok"


async def plugin(user: str, password: str, hub_url: str) -> dict:
    """Step 3: install, configure and switch on the plugin. {"state": ok | off | missing | failed}"""
    hub_url = hub_url.strip().rstrip("/")
    if not hub_url.startswith(("http://", "https://")):
        raise SetupError("The address starts with http:// or https://")
    async with _lock:
        info = await _admin(settings.nd_url, user, password)
        head = navidrome._bearer(info["token"])
        api = f"{settings.nd_url}/api/plugin"
        r = await navidrome._http.get(api, headers=head)
        if r.status_code == 404:
            return {"state": "off"}  # ND_PLUGINS_ENABLED is not set
        r.raise_for_status()
        placed = _place_plugin()
        (await navidrome._http.post(f"{api}/rescan", headers=head, timeout=60)).raise_for_status()
        r = await navidrome._http.get(f"{api}/musichub", headers=head)
        if r.status_code == 404:
            return {"state": "missing", "folder": placed}
        r.raise_for_status()
        if not settings.ingest_secret:
            _keep(ingest_secret=secrets.token_hex(32))
        try:
            config = json.loads(r.json().get("config") or "{}")
        except ValueError:
            config = {}
        config.update(hubUrl=hub_url, secret=settings.ingest_secret)
        # off and on again, so that a running one takes the new values
        for body in ({"enabled": False}, {"config": json.dumps(config), "allUsers": True}, {"enabled": True}):
            r = await navidrome._http.put(f"{api}/musichub", headers=head, json=body, timeout=60)
            if r.status_code >= 300:
                try:
                    why = r.json().get("message") or ""
                except ValueError:
                    why = r.text
                return {"state": "failed", "why": (why or f"HTTP {r.status_code}")[:300]}
        db.kv_set("plugin_seen", "0")
        return {"state": "ok"}


# ------------------------------------------------------------------ the legal notice
def legal_ok() -> bool:
    """Downloads are switched on by someone who has confirmed the notice, or in the environment."""
    return bool(db.kv_get("legal_ok"))


def accept_legal(user: str) -> None:
    db.kv_set("legal_ok", json.dumps({"by": user, "at": int(time.time())}))
