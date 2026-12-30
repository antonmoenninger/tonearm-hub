"""Server settings an admin can change in the web UI. They are kept in the database and win over
the environment; clearing one brings the environment's value back. Secrets are never sent out,
only whether they are set. What signs people in (ND_URL, SESSION_SECRET) stays in the environment.
"""
from __future__ import annotations

import ipaddress
import json
from dataclasses import fields

from . import db
from .config import SOURCES, Settings, settings

# key: kind (text | url | secret | bool | list | sources | choice:a,b)
FIELDS: dict[str, dict[str, str]] = {
    "general": {"public_name": "text", "engine_url": "url"},
    "downloads": {"download_sources": "sources", "ytdlp_format": "choice:opus,m4a", "ytdlp_auto_update": "bool",
                  "nd_library_id": "int", "nd_download_prefix": "text"},
    "plex": {"plex_url": "url", "plex_token": "secret", "plex_section": "text", "plex_download_path": "text"},
    "sonos": {"hub_lan_url": "url", "sonos_hosts": "list", "sonos_subnet": "text"},
}
KINDS = {k: kind for group in FIELDS.values() for k, kind in group.items()}
_from_env = {f.name: getattr(settings, f.name) for f in fields(Settings)}


def _saved() -> dict:
    return json.loads(db.kv_get("settings", "{}") or "{}")


def apply() -> None:
    saved = _saved()
    for k in KINDS:
        v = saved.get(k, _from_env[k])
        setattr(settings, k, tuple(v) if isinstance(v, list) else v)


def _clean(key: str, v):
    kind = KINDS[key]
    if kind == "bool":
        return bool(v)
    if kind == "int":
        return int(v)
    if kind in ("list", "sources"):
        items = [str(x).strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()]
        if kind == "sources" and (set(items) - set(SOURCES) or len(set(items)) != len(items)):
            raise ValueError(f"unknown download source in {items}")
        return items
    v = str(v).strip()
    if kind == "url" and v and not v.startswith(("http://", "https://")):
        raise ValueError(f"{key}: an address starts with http:// or https://")
    if kind.startswith("choice:") and v not in kind.removeprefix("choice:").split(","):
        raise ValueError(f"{key}: not one of the choices")
    if key == "sonos_subnet" and v:
        ipaddress.ip_network(v, strict=False)
    if key == "nd_download_prefix":
        v = v.strip("/")
        if ".." in v.split("/"):
            raise ValueError(f"{key}: must be a folder in the library")
    return v.rstrip("/") if kind == "url" else v


def save(changes: dict) -> None:
    """New values by key; None goes back to the environment's value."""
    saved = _saved()
    for k, v in changes.items():
        if k not in KINDS:
            raise ValueError(f"unknown setting {k}")
        if v is None:
            saved.pop(k, None)
        else:
            saved[k] = _clean(k, v)
    db.kv_set("settings", json.dumps(saved))
    apply()


def listing() -> dict:
    saved = _saved()

    def show(k: str) -> dict:
        v = getattr(settings, k)
        d = {"kind": KINDS[k], "changed": k in saved}
        return {**d, "set": bool(v)} if KINDS[k] == "secret" else {**d, "value": list(v) if isinstance(v, tuple) else v}
    return {g: {k: show(k) for k in ks} for g, ks in FIELDS.items()}
