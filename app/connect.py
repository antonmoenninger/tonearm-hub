"""Tonearm Connect: a WebSocket relay so any Tonearm can be the speaker and any the remote.

Devices meet here instead of on the LAN, so it works across networks. Music Hub only relays:
it keeps who is online and their last state, and checks who may command whom.

Client → server
  {"type": "hello", "device": {"id", "name", "kind", "shared", "mic"}}   first message
  {"type": "caps", "mic": bool}                                       the microphone setting changed
  {"type": "state", "state": {...}}          the device's player state (track, playing, …)
  {"type": "command", "to": <device id>, "cmd": {...}}
  {"type": "ping", "t0": <client ms>}        clock sync for multi-room playback
  {"type": "access", "device": id, "access": "me" | "everyone" | [user, …]}
                                             who may use a shared device (its owner only; an
                                             unclaimed Sonos is claimed by the first to set it)
Server → client
  {"type": "devices", "devices": [...]}      everyone this user can see, with their state
  {"type": "command", "from": {"device", "user"}, "cmd": {...}}
  {"type": "pong", "t0": <client ms>, "server": <server ms>}
  {"type": "people", "users": [...]}         the server's users, to choose from for access
  {"type": "error", "message": ...}

Visible to a user: their own devices, and shared devices (e.g. the living-room player) of
anyone on this server, unless the device's owner allowed only themselves or chosen people
(table device_access). Commands follow the same rule.

Music Hub adds devices of its own (Sonos speakers, sonos.py): their "socket" is an object that
handles the commands sent to it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect

from . import db

log = logging.getLogger("musichub.connect")

MAX_MESSAGE = 512 * 1024  # a queue of a few thousand songs fits


@dataclass(eq=False)
class Device:
    ws: WebSocket
    user: str
    id: str
    name: str = ""
    kind: str = "phone"
    shared: bool = False
    state: dict = field(default_factory=dict)
    since: float = field(default_factory=time.time)

    virtual: bool = False  # played by Music Hub itself (Sonos): no owner until someone claims it
    mic: bool = False  # lends its microphone to calibrate a Sonos in its group (sonos_calib.py)

    def owner(self) -> str:
        a = _access_of(self.id)
        return a[0] if a else ("" if self.virtual else self.user)

    def public(self) -> dict:
        a = _access_of(self.id)
        return {"id": self.id, "name": self.name, "kind": self.kind, "shared": self.shared,
                "user": self.user, "state": self.state, "since": self.since,
                "owner": self.owner(), "access": a[1] if a else "everyone"}


_devices: dict[str, Device] = {}
_lock = asyncio.Lock()


def _same(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


_access: dict[str, tuple[str, object]] | None = None  # device -> (owner, 'me' | 'everyone' | [users])


def _access_of(did: str) -> tuple[str, object] | None:
    global _access
    if _access is None:
        _access = {}
        try:
            for r in db.q("SELECT device, owner, access FROM device_access"):
                a = r["access"]
                _access[r["device"]] = (r["owner"], json.loads(a) if a.startswith("[") else a)
        except Exception as e:
            log.warning("connect: device access not loaded: %s", e)
    return _access.get(did)


def _visible(viewer: str, d: Device) -> bool:
    if _same(viewer, d.user):
        return True
    if not d.shared:
        return False
    a = _access_of(d.id)
    if not a or _same(viewer, a[0]):
        return True
    rule = a[1]
    if rule == "everyone":
        return True
    return isinstance(rule, list) and any(_same(viewer, u) for u in rule)


async def _set_access(user: str, did: str, rule) -> str | None:
    """Error message, or None when done."""
    d = _devices.get(did)
    if d is None or not d.shared:
        return "that device is not shared"
    owner = d.owner()
    if owner and not _same(owner, user):
        return f"only {owner} can change who uses {d.name}"
    if isinstance(rule, list):
        rule = sorted({str(u)[:60] for u in rule if str(u).strip() and not _same(str(u), user)})[:50]
    elif rule not in ("me", "everyone"):
        return "unknown access"
    owner = owner or user
    db.ex("INSERT OR REPLACE INTO device_access(device, owner, access) VALUES(?,?,?)",
          (did, owner, json.dumps(rule) if isinstance(rule, list) else rule))
    _access_of(did)
    _access[did] = (owner, rule)
    log.info("connect: %s set who uses %s: %s", user, d.name, rule)
    return None


def _people(viewer: str) -> list[str]:
    names = {r["user_name"] for r in db.q("SELECT user_name FROM nd_users")} | {d.user for d in _devices.values() if not d.virtual}
    from .config import settings
    return sorted((n for n in names if n and not _same(n, viewer) and not _same(n, settings.nd_user)), key=str.lower)


async def _send(d: Device, msg: dict) -> None:
    try:
        await d.ws.send_text(json.dumps(msg))
    except Exception:
        pass  # its own loop notices the closed socket


async def _broadcast_devices() -> None:
    """Everyone gets the list they may see (small: a household's devices)."""
    devs = list(_devices.values())
    for d in devs:
        await _send(d, {"type": "devices", "devices": [x.public() for x in devs if _visible(d.user, x)]})


async def _state_changed(src: Device) -> None:
    for d in list(_devices.values()):
        if d is not src and _visible(d.user, src):
            await _send(d, {"type": "state", "device": src.id, "state": src.state})


async def serve(ws: WebSocket, user: str) -> None:
    await ws.accept()
    me: Device | None = None
    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > MAX_MESSAGE:
                await _send(Device(ws, user, ""), {"type": "error", "message": "message too large"})
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "ping":
                await ws.send_text(json.dumps({"type": "pong", "t0": msg.get("t0"), "server": time.time() * 1000}))
                continue
            if kind == "hello":
                info = msg.get("device") or {}
                did = str(info.get("id") or "")[:64]
                if not did:
                    await ws.close(code=4400)
                    return
                async with _lock:
                    old = _devices.get(did)
                    if old and old.ws is not ws:
                        if not _same(old.user, user):
                            await _send(Device(ws, user, did), {"type": "error", "message": "device id in use"})
                            await ws.close(code=4409)
                            return
                        try:
                            await old.ws.close(code=4001)  # the same device reconnected
                        except Exception:
                            pass
                    me = Device(ws, user, did, name=str(info.get("name") or "Tonearm")[:60],
                                kind=str(info.get("kind") or "phone")[:20], shared=bool(info.get("shared")),
                                mic=bool(info.get("mic")))
                    _devices[did] = me
                log.info("connect: %s's %s (%s) online%s", user, me.name, did, " (shared)" if me.shared else "")
                await _broadcast_devices()
                try:
                    await ws.send_text(json.dumps({"type": "people", "users": _people(user)}))
                except Exception:
                    pass
                continue
            if me is None:
                continue  # hello first
            if kind == "caps":  # what the device can do changed (the microphone setting)
                me.mic = bool(msg.get("mic"))
                continue
            if kind == "state":
                me.state = msg.get("state") or {}
                await _state_changed(me)
            elif kind == "access":
                err = await _set_access(user, str(msg.get("device") or ""), msg.get("access"))
                if err:
                    await _send(me, {"type": "error", "message": err})
                else:
                    await _broadcast_devices()
            elif kind == "command":
                target = _devices.get(str(msg.get("to") or ""))
                if not target or not _visible(user, target):
                    await _send(me, {"type": "error", "message": "that device is not available"})
                    continue
                await _send(target, {"type": "command", "from": {"device": me.id, "user": user, "name": me.name},
                                     "cmd": msg.get("cmd") or {}})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.warning("connect: %s", e)
    finally:
        if me is not None:
            async with _lock:
                if _devices.get(me.id) is me:
                    del _devices[me.id]
            log.info("connect: %s's %s offline", user, me.name)
            await _broadcast_devices()


# ------------------------------------------------------------------ devices of Music Hub's own
async def add_virtual(dev: Device) -> None:
    """Add (or rename) a device Music Hub plays itself (a Sonos speaker)."""
    async with _lock:
        _devices[dev.id] = dev
    await _broadcast_devices()


async def remove_virtual(did: str) -> None:
    async with _lock:
        _devices.pop(did, None)
    await _broadcast_devices()


async def set_state(dev: Device, state: dict) -> None:
    dev.state = state
    await _state_changed(dev)


def device(did: str) -> Device | None:
    return _devices.get(did)


def microphones(user: str) -> list[Device]:
    """[user]'s online devices that lend their microphone."""
    return [d for d in _devices.values() if d.mic and not d.virtual and _same(d.user, user)]


async def command_from(dev: Device, to: str, cmd: dict) -> bool:
    target = _devices.get(to)
    if not target:
        return False
    await _send(target, {"type": "command", "from": {"device": dev.id, "user": dev.user, "name": dev.name}, "cmd": cmd})
    return True
