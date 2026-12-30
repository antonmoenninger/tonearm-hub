"""Sonos speakers as Tonearm Connect devices: "play in the living room" from any Tonearm.

Each Sonos group (its coordinator) shows up in Connect as a shared speaker. Tonearm sends it the
queue like to any device; Music Hub fills the speaker's own queue with stream links it serves
itself (/sonos/stream/…, from Navidrome), so the Sonos plays on by itself, also when no app is
open. Music Hub watches the speaker and scrobbles to Navidrome as the listener, so Sonos plays
count in their stats like any other.

Found by SONOS_HOSTS (addresses) and/or SONOS_SUBNET (scanned for port 1400); the speakers must
reach HUB_LAN_URL (Music Hub on the LAN, e.g. http://192.168.1.10:8095). Control is plain
UPnP/SOAP on port 1400.

In a multi-room group of Tonearms a Sonos follows roughly (it seeks when it is off by more
than a second): Sonos buffers on its own and cannot be steered finer.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import re
import time
from urllib.parse import quote, urlparse
from xml.etree import ElementTree as ET

import httpx

from . import connect, importer, navidrome, sonos_calib, sonos_live
from .config import settings

log = logging.getLogger("musichub.sonos")
_http = httpx.AsyncClient(timeout=httpx.Timeout(6, connect=1.5))

AVT = ("MediaRenderer/AVTransport/Control", "urn:schemas-upnp-org:service:AVTransport:1")
RC = ("MediaRenderer/RenderingControl/Control", "urn:schemas-upnp-org:service:RenderingControl:1")
ZGT = ("ZoneGroupTopology/Control", "urn:schemas-upnp-org:service:ZoneGroupTopology:1")

QUEUE_AHEAD = 300  # songs put on the speaker's queue from the playing one on


class SonosError(Exception):
    pass


def enabled() -> bool:
    return bool(settings.hub_lan_url and (settings.sonos_hosts or settings.sonos_subnet))


# ------------------------------------------------------------------ UPnP
async def soap(ip: str, svc: tuple[str, str], action: str, **args) -> dict:
    body = "".join(f"<{k}>{html.escape(str(v), quote=False)}</{k}>" for k, v in args.items())
    env = ('<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
           's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
           f'<u:{action} xmlns:u="{svc[1]}">{body}</u:{action}></s:Body></s:Envelope>')
    r = await _http.post(f"http://{ip}:1400/{svc[0]}", content=env.encode(),
                         headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{svc[1]}#{action}"'})
    if r.status_code != 200:
        code = re.search(r"<errorCode>(\d+)</errorCode>", r.text)
        raise SonosError(f"{action}: HTTP {r.status_code}" + (f", UPnP error {code.group(1)}" if code else ""))
    resp = ET.fromstring(r.content).find(f".//{{{svc[1]}}}{action}Response")
    return {c.tag: (c.text or "") for c in resp} if resp is not None else {}


def _hms(ms: int) -> str:
    s = max(0, ms // 1000)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def _ms(hms: str) -> int:
    try:
        h, m, s = (hms or "0:0:0").split(":")
        return int((int(h) * 3600 + int(m) * 60 + float(s)) * 1000)
    except ValueError:
        return 0


# ------------------------------------------------------------------ links the speaker fetches
def _sig(*parts: str) -> str:
    return hmac.new(settings.session_secret.encode(), "|".join(("sonos",) + parts).encode(), hashlib.sha256).hexdigest()[:32]


def check(kind: str, item: str, user: str, k: str) -> bool:
    return hmac.compare_digest(k, _sig(kind, item, user))


_creds: dict[str, dict] = {}  # listener (lower case) -> their Subsonic token, from Tonearm


def creds_of(user: str) -> dict | None:
    return _creds.get(user.lower())


def _ext(song: dict) -> tuple[str, str, bool]:
    """(extension, mime type, transcode): Sonos plays FLAC/ALAC up to 24 bit / 48 kHz; above
    that (and odd formats) it gets MP3 320."""
    suffix = (song.get("suffix") or "").lower()
    rate = song.get("samplingRate") or 0
    if suffix in ("mp3",):
        return "mp3", "audio/mpeg", False
    if suffix in ("m4a", "aac", "mp4") and rate <= 48000:
        return "m4a", "audio/mp4", False
    if suffix in ("flac",) and rate <= 48000:
        return "flac", "audio/flac", False
    if suffix in ("wav",) and rate <= 48000:
        return "wav", "audio/wav", False
    if suffix in ("ogg", "oga") and rate <= 48000:
        return "ogg", "application/ogg", False
    return "mp3", "audio/mpeg", True


def stream_url(song: dict, user: str) -> str:
    ext = _ext(song)[0]
    sid = song["id"]
    return f"{settings.hub_lan_url}/sonos/stream/{quote(sid)}.{ext}?u={quote(user)}&k={_sig('s', sid, user)}"


def art_url(cover: str, user: str) -> str:
    return f"{settings.hub_lan_url}/sonos/art/{quote(cover)}?u={quote(user)}&k={_sig('a', cover, user)}"


def _didl(song: dict, user: str) -> str:
    ext, mime, _ = _ext(song)
    e = lambda s: html.escape(str(s or ""), quote=True)  # noqa: E731
    dur = f' duration="{_hms((song.get("duration") or 0) * 1000)}"' if song.get("duration") else ""
    art = f"<upnp:albumArtURI>{e(art_url(song['coverArt'], user))}</upnp:albumArtURI>" if song.get("coverArt") else ""
    return ('<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            f'<item id="-1" parentID="-1" restricted="true"><res protocolInfo="http-get:*:{mime}:*"{dur}>'
            f"{e(stream_url(song, user))}</res>{art}<dc:title>{e(song.get('title'))}</dc:title>"
            f"<upnp:class>object.item.audioItem.musicTrack</upnp:class><dc:creator>{e(song.get('artist'))}</dc:creator>"
            f"<upnp:album>{e(song.get('album'))}</upnp:album></item></DIDL-Lite>")


async def _full(song: dict) -> dict:
    """The app's song plus what Navidrome knows (format, sample rate) for the link."""
    nd = await navidrome.get_song(song["id"]) or {}
    return {**nd, **{k: v for k, v in song.items() if v not in (None, "")}}


# ------------------------------------------------------------------ a speaker as a Connect device
class Speaker:
    """One Sonos group, by its coordinator. Stands in for a WebSocket in connect.Device: the
    relay "sends" commands to it."""

    def __init__(self, uid: str, ip: str, name: str):
        self.uid, self.ip, self.name = uid, ip, name
        self.dev = connect.Device(ws=self, user="Sonos", id=f"sonos-{uid}", name=name, kind="speaker", shared=True,
                                  virtual=True)
        self.songs: list[dict] = []   # the app's queue as loaded
        self.offset = 0               # songs[offset] is track 1 of the speaker's queue
        self.user = ""                # whose queue it plays (scrobbles go to them)
        self.title = ""
        self.leader: str | None = None  # following a Tonearm group (roughly)
        self._fill: asyncio.Task | None = None
        self._last: dict = {}
        self._sent_key = ""
        self._sent_at = 0.0
        self._play: dict | None = None  # the song instance playing: {id, start, heard, last, done}
        self._busy = asyncio.Lock()
        self.live: sonos_live.LiveStream | None = None  # playing a group's stream (exact sync)
        self._live_vol: float | None = None  # last volume the group's host sent
        self._live_muted = False
        self._want_volume: float | None = None  # newest volume asked for, not yet set
        self._volume_task: asyncio.Task | None = None
        self._calib_task: asyncio.Task | None = None
        self._calib_lock = asyncio.Lock()
        self._buffer_sent = 0  # the group buffer (ms) this speaker last asked its leader for

    # connect.Device's socket
    async def send_text(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            return
        if msg.get("type") == "command":
            cmd = msg.get("cmd") or {}
            if cmd.get("op") == "volume" and isinstance(cmd.get("v"), (int, float)):
                self._volume(float(cmd["v"]))
                return
            asyncio.create_task(self._command(cmd, msg.get("from") or {}))

    async def close(self, code: int | None = None) -> None:
        pass

    def _volume(self, v: float) -> None:
        """A slider drag sends many volumes: only the newest is set, past the command queue (it
        is another UPnP service, nothing waits on it) and without a full poll after each."""
        self._want_volume = max(0.0, min(1.0, v))
        if self._volume_task is None or self._volume_task.done():
            self._volume_task = asyncio.create_task(self._set_volume())

    async def _set_volume(self) -> None:
        sent = None
        while self._want_volume is not None:
            v, self._want_volume = self._want_volume, None
            try:
                await soap(self.ip, RC, "SetVolume", InstanceID=0, Channel="Master", DesiredVolume=round(v * 100))
                sent = v
            except Exception as e:
                log.warning("sonos %s: volume failed: %s", self.name, e)
        if sent is not None and self.dev.state:
            vol = round(sent * 100) / 100
            self._last["volume"] = vol
            self._sent_key = ""  # the next poll sends its state again in any case
            await connect.set_state(self.dev, {**self.dev.state, "volume": vol})

    async def avt(self, action: str, **args) -> dict:
        return await soap(self.ip, AVT, action, InstanceID=0, **args)

    # ---------------------------------------------------------- commands from Tonearm
    async def _command(self, c: dict, frm: dict) -> None:
        op = c.get("op")
        try:
            async with self._busy:
                await self._run(op, c, frm)
        except Exception as e:
            log.warning("sonos %s: %s failed: %s", self.name, op, e)
        await self.poll(force=True)

    async def _run(self, op: str, c: dict, frm: dict) -> None:
        ms = c.get("ms")
        if op == "load":
            await self._load(c, frm)
        elif op == "play":
            await self.avt("Play", Speed=1)
        elif op == "pause":
            await self.avt("Pause")
        elif op == "toggle":
            await self.avt("Pause" if self._last.get("playing") else "Play", **({} if self._last.get("playing") else {"Speed": 1}))
        elif op == "next":
            await self.avt("Next")
        elif op == "previous":
            await self.avt("Previous")
        elif op == "jump" and isinstance(c.get("index"), int):
            track = c["index"] - self.offset + 1
            if track >= 1:
                await self.avt("Seek", Unit="TRACK_NR", Target=track)
                await self.avt("Play", Speed=1)
        elif op == "seek" and isinstance(ms, (int, float)):
            await self.avt("Seek", Unit="REL_TIME", Target=_hms(int(ms)))
        elif op == "repeat":
            mode = {"NORMAL": "REPEAT_ALL", "REPEAT_ALL": "REPEAT_ONE"}.get(self._last.get("mode", "NORMAL"), "NORMAL")
            await self.avt("SetPlayMode", NewPlayMode=mode)
        elif op == "queue_add" and isinstance(c.get("song"), dict):
            await self._add(c["song"], after_playing=c.get("next") is True)
        elif op == "queue_get":
            i = self._last.get("index") or 0
            start = max(0, i - 100)
            await connect.command_from(self.dev, str(frm.get("device") or ""), {
                "op": "queue_is", "songs": self.songs[start:start + 500], "offset": start, "sig": self._qsig()})
        elif op == "queue_remove" and isinstance(c.get("index"), int):
            i = c["index"]
            if self.offset <= i < len(self.songs) and i != self._last.get("index"):
                await self.avt("RemoveTrackFromQueue", ObjectID=f"Q:0/{i - self.offset + 1}", UpdateID=0)
                self.songs.pop(i)
        elif op == "queue_move" and isinstance(c.get("from"), int) and isinstance(c.get("to"), int):
            a, b = c["from"], c["to"]  # b: the place before the move, like Tonearm's own queue
            if self.offset <= a < len(self.songs) and self.offset <= b <= len(self.songs) and a != b:
                await self.avt("ReorderTracksInQueue", StartingIndex=a - self.offset + 1, NumberOfTracks=1,
                               InsertBefore=b - self.offset + 1, UpdateID=0)
                song = self.songs.pop(a)
                self.songs.insert(b - 1 if b > a else b, song)
        elif op == "queue_clear":
            i = self._last.get("index")
            if isinstance(i, int) and i + 1 < len(self.songs):
                n = len(self.songs) - i - 1
                await self.avt("RemoveTrackRangeFromQueue", UpdateID=0, StartingIndex=i - self.offset + 2, NumberOfTracks=n)
                del self.songs[i + 1:]
        elif op == "handover":
            await self._hand_over(str(c.get("to") or frm.get("device") or ""))
        elif op == "snap_join":
            await self._live_join(c, str(frm.get("device") or ""))
        elif op == "calibrate":  # by a member's microphone, now (the devices list's Calibrate)
            who = str(frm.get("device") or "")
            asyncio.create_task(self.calibrate(prefer=who, report_to=who))
        elif op == "group_leave":
            if self.live and self.live_leader == frm.get("device"):
                await self._live_leave()
                await self.avt("Stop")
            elif self.leader == frm.get("device"):
                self.leader = None
                await self.avt("Pause")
        elif op == "sync":
            if self.leader == frm.get("device"):
                await self._sync(c)

    # ---------------------------------------------------------- exact sync: the group's live stream
    live_leader: str | None = None

    async def _live_join(self, c: dict, leader: str) -> None:
        hosts = [str(h) for h in c.get("hosts") or []]
        port = int(c.get("port") or 0)
        await self._live_leave()
        # the host learns this speaker's volume first: a new member's settings say 100 otherwise
        vol = int((await soap(self.ip, RC, "GetVolume", InstanceID=0, Channel="Master")).get("CurrentVolume") or 0)
        await connect.command_from(self.dev, leader, {"op": "member_volume", "device": self.dev.id, "v": vol / 100})
        delay = _delays().get(self.uid, settings.sonos_live_delay_ms)  # as last calibrated
        live = sonos_live.LiveStream(hosts, port, self.dev.id, self.name, delay, settings.sonos_ppm,
                                     on_settings=self._live_settings)
        self._live_vol = None
        if not hosts or not port or not await live.start():
            log.info("sonos %s: cannot reach the group's stream, following by the relay", self.name)
            await connect.command_from(self.dev, leader, {"op": "snap_failed"})
            return
        self.live, self.live_leader = live, leader
        self.leader = None
        # the whole group waits as long as this speaker takes to play what it gets
        await self._ask_buffer(delay)
        url = settings.hub_lan_url.split("://", 1)[-1]
        uri = f"x-rincon-mp3radio://{url}/sonos/live/{self.uid}/{_sig('l', self.uid, '')}.mp3"
        meta = ('<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
                'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
                '<item id="R:0/0/0" parentID="R:0/0" restricted="true"><dc:title>Tonearm group</dc:title>'
                '<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>'
                '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">SA_RINCON65031_</desc></item></DIDL-Lite>')
        await self.avt("SetAVTransportURI", CurrentURI=uri, CurrentURIMetaData=meta)
        await self.avt("Play", Speed=1)
        self._calib_task = asyncio.create_task(self._calib_loop())
        log.info("sonos %s: in %s's group on its live stream (delay %d ms)", self.name, leader, delay)

    async def _live_leave(self) -> None:
        live, self.live, self.live_leader = self.live, None, None
        if self._calib_task:
            self._calib_task.cancel()
            self._calib_task = None
        self._buffer_sent = 0
        if live:
            await live.stop()
            if self._live_muted:
                self._live_muted = False
                await soap(self.ip, RC, "SetMute", InstanceID=0, Channel="Master", DesiredMute=0)

    async def _live_settings(self, volume: float, muted: bool) -> None:
        """The group's host sets this member's volume and mutes everyone at a pause or skip (what
        the speaker already holds must not be heard): at once, by the speaker's own controls."""
        try:
            if muted != self._live_muted:
                self._live_muted = muted
                await soap(self.ip, RC, "SetMute", InstanceID=0, Channel="Master", DesiredMute=1 if muted else 0)
            first = self._live_vol is None
            if not first and abs(volume - self._live_vol) > 0.005:
                self._volume(volume)
            self._live_vol = volume  # the first one is the host's default, not a choice
        except Exception as e:
            log.warning("sonos %s: group settings: %s", self.name, e)

    async def _ask_buffer(self, delay_ms: float) -> None:
        """The whole group waits as long as this speaker takes to play what it gets."""
        ms = int(delay_ms) + 300
        if self.live_leader and abs(ms - self._buffer_sent) >= 20:
            self._buffer_sent = ms
            await connect.command_from(self.dev, self.live_leader, {"op": "snap_buffer", "device": self.dev.id, "ms": ms})

    # ---------------------------------------------------------- calibration by microphone
    async def _calib_loop(self) -> None:
        """Soon after joining (the delay differs a little at every start), again after a
        correction to confirm it, then every 10 minutes."""
        await asyncio.sleep(15)
        misses = 0
        while self.live:
            res = await self.calibrate()
            misses = 0 if res.get("ok") else misses + 1
            soon = (res.get("ok") and abs(res.get("err_ms", 0)) > 10) or (not res.get("ok") and misses < 3
                                                                           and res.get("why") != "no microphone")
            await asyncio.sleep(30 if soon else 600)

    async def calibrate(self, prefer: str | None = None, report_to: str | None = None) -> dict:
        try:
            async with self._calib_lock:
                res = await self._calibrate(prefer)
        except Exception as e:
            log.exception("sonos %s: calibration", self.name)
            res = {"ok": False, "why": f"failed: {e}"}
        if report_to:
            await connect.command_from(self.dev, report_to, {
                "op": "calibrated", "speaker": self.dev.id, "name": self.name,
                **{k: round(v) if isinstance(v, float) else v for k, v in res.items() if k in ("ok", "why", "err_ms", "delay_ms")}})
        return res

    async def _calibrate(self, prefer: str | None) -> dict:
        live = self.live
        if not live or not live.running:
            return {"ok": False, "why": "not in a synced group"}
        if self._live_muted:
            return {"ok": False, "why": "the group is paused"}
        leader = connect.device(self.live_leader or "")
        mics = sorted(connect.microphones(leader.user) if leader else [],
                      key=lambda d: (d.id != prefer, d.id != self.live_leader))
        if not mics:
            return {"ok": False, "why": "no microphone"}
        for d in mics[:3]:
            res = await self._measure_with(live, d)
            if res is not None:
                break
        else:
            return {"ok": False, "why": "no recording arrived"}
        res["by"] = d.name
        err = res.get("err_ms")
        if res.get("ok") and abs(err) > 600:
            res.update(ok=False, why=f"implausible ({err:+.0f} ms)")
        elif res.get("ok") and live is self.live:
            if abs(err) >= 2:
                live.set_delay(live.delay_us / 1000 + err)
                _save_delay(self.uid, live.delay_us / 1000)
                await self._ask_buffer(live.delay_us / 1000)
            res["delay_ms"] = live.delay_us / 1000
        log.info("sonos %s: calibration by %s: %s", self.name, d.name,
                 {k: round(v, 1) if isinstance(v, float) else v for k, v in res.items()})
        return res

    async def _measure_with(self, live: sonos_live.LiveStream, d: connect.Device) -> dict | None:
        """[d] records ~13 s while the speaker plays the second half with its polarity flipped;
        None when no recording arrives."""
        tok, fut = sonos_calib.expect()
        half, pad = 6_000_000, 300_000
        # heard time; what the speaker plays then goes into its encoder [delay] earlier
        h0 = live.server_now() + live.delay_us + 1_500_000
        hmid, h1 = h0 + half, h0 + 2 * half
        live.flip = (hmid, h1 + 1_000_000)
        w = live.wall_minus_server_us()
        try:
            await connect.command_from(self.dev, d.id, {
                "op": "mic_record", "at": (h0 - pad + w) / 1000, "ms": (2 * half + 2 * pad) // 1000,
                "upload": f"/api/sonos/calibrate/{tok}", "speaker": self.name})
            try:
                pcm, start_ms, _ = await asyncio.wait_for(fut, (h1 + pad - live.server_now()) / 1e6 + 20)
            except asyncio.TimeoutError:
                log.info("sonos %s: no recording from %s", self.name, d.name)
                return None
            if not pcm:  # it declined (e.g. a phone with Tonearm in the background)
                log.info("sonos %s: %s cannot record now", self.name, d.name)
                return None
        finally:
            sonos_calib.forget(tok)
            live.flip = None
        import numpy as np
        mic = np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype="<i2").astype(np.float32)
        start_us = start_ms * 1000 - w
        ref = sonos_calib.reference(list(live.ref), live.buffer_us, start_us, len(mic))
        split = int((hmid - start_us) * sonos_calib.RATE / 1e6)
        return await asyncio.to_thread(sonos_calib.measure, mic, ref, split)

    def live_check(self, k: str) -> bool:
        return hmac.compare_digest(k, _sig("l", self.uid, ""))

    async def _load(self, c: dict, frm: dict) -> None:
        await self._live_leave()  # its own queue again
        songs = [s for s in c.get("songs") or [] if isinstance(s, dict) and s.get("id")]
        if not songs:
            return
        idx = max(0, min(len(songs) - 1, int(c.get("index") or 0)))
        cred = c.get("as") if isinstance(c.get("as"), dict) else None
        user = str((cred or {}).get("u") or frm.get("user") or "")
        if cred and user:
            _creds[user.lower()] = {"u": cred.get("u"), "t": cred.get("t"), "s": cred.get("s")}
        if self._fill:
            self._fill.cancel()
        # the speaker queues the playing song and what follows: that is the list it shows
        self.songs, self.offset, self.user, self.title = songs[idx:idx + QUEUE_AHEAD], 0, user, str(c.get("title") or "")
        self.leader = str(frm.get("device")) if c.get("follow") else None
        self._play = None
        # the playing song first, so it starts at once; the rest follows in the background
        first = await _full(songs[idx])
        await self.avt("RemoveAllTracksFromQueue")
        await self.avt("AddURIToQueue", EnqueuedURI=stream_url(first, user), EnqueuedURIMetaData=_didl(first, user),
                       DesiredFirstTrackNumberEnqueued=0, EnqueueAsNext=0)
        await self.avt("SetAVTransportURI", CurrentURI=f"x-rincon-queue:{self.uid}#0", CurrentURIMetaData="")
        await self.avt("SetPlayMode", NewPlayMode="NORMAL")
        await self.avt("Seek", Unit="TRACK_NR", Target=1)
        if (c.get("ms") or 0) > 1500:
            await self.avt("Seek", Unit="REL_TIME", Target=_hms(int(c["ms"])))
        if c.get("playing") is not False and not c.get("follow"):
            await self.avt("Play", Speed=1)
        self._fill = asyncio.create_task(self._fill_queue(songs[idx + 1: idx + QUEUE_AHEAD], user))
        log.info("sonos %s: %d song(s) from %s", self.name, len(songs) - idx, user or "?")

    def _qsig(self) -> str:
        return f"{len(self.songs)}-{hash(tuple(x.get('id') for x in self.songs)) & 0xffffffff:x}"

    async def _fill_queue(self, rest: list[dict], user: str) -> None:
        try:
            for i in range(0, len(rest), 16):
                batch = await asyncio.gather(*(_full(s) for s in rest[i:i + 16]))
                await self.avt("AddMultipleURIsToQueue", UpdateID=0, NumberOfURIs=len(batch),
                               EnqueuedURIs=" ".join(stream_url(s, user) for s in batch),
                               EnqueuedURIsMetaData=" ".join(_didl(s, user) for s in batch),
                               ContainerURI="", ContainerMetaData="", DesiredFirstTrackNumberEnqueued=0, EnqueueAsNext=0)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("sonos %s: filling the queue: %s", self.name, e)

    async def _add(self, song: dict, after_playing: bool) -> None:
        full = await _full(song)
        user = self.user or "Sonos"
        track = self._last.get("track") or 0
        await self.avt("AddURIToQueue", EnqueuedURI=stream_url(full, user), EnqueuedURIMetaData=_didl(full, user),
                       DesiredFirstTrackNumberEnqueued=track + 1 if after_playing and track else 0,
                       EnqueueAsNext=1 if after_playing else 0)
        at = self.offset + track if after_playing and track else len(self.songs)
        self.songs.insert(at, song)

    async def _hand_over(self, to: str) -> None:
        st = self._last
        i = st.get("index")
        if not to or not isinstance(i, int) or not self.songs:
            return
        await connect.command_from(self.dev, to, {
            "op": "load", "songs": self.songs[max(0, i - 100): i + 400], "index": i - max(0, i - 100),
            "ms": st.get("pos") or 0, "playing": True, "context": "connect", "title": self.title})
        await self.avt("Pause")

    async def _sync(self, c: dict) -> None:
        """Follow a Tonearm group's leader, roughly: right song, right state, within a second."""
        st = self._last
        if not c.get("playing"):
            if st.get("playing"):
                await self.avt("Pause")
            return
        want = int(c.get("ms") or 0) + int(time.time() * 1000 - float(c.get("at") or time.time() * 1000)) + settings.sonos_delay_ms
        i = c.get("index")
        if isinstance(i, int) and i != st.get("index") and i >= self.offset:
            await self.avt("Seek", Unit="TRACK_NR", Target=i - self.offset + 1)
            st = {}
        pos = st.get("pos")
        if pos is None or abs(pos - want) > 1000:
            await self.avt("Seek", Unit="REL_TIME", Target=_hms(want + 400))  # a Sonos seek takes a moment
        if not st.get("playing"):
            await self.avt("Play", Speed=1)

    # ---------------------------------------------------------- watching the speaker
    async def poll(self, force: bool = False) -> None:
        if self.live and not self.live.running:
            # the leader stopped hosting (or went away): the speaker leaves the group quietly
            log.info("sonos %s: the group's stream ended", self.name)
            await self._live_leave()
            try:
                await self.avt("Stop")
            except Exception:
                pass
        try:
            ti = await self.avt("GetTransportInfo")
            pi = await self.avt("GetPositionInfo")
            ts = await self.avt("GetTransportSettings")
            vol = await soap(self.ip, RC, "GetVolume", InstanceID=0, Channel="Master")
        except Exception as e:
            log.debug("sonos %s: %s", self.name, e)
            return
        playing = ti.get("CurrentTransportState") in ("PLAYING", "TRANSITIONING")
        track = int(pi.get("Track") or 0)
        uri = pi.get("TrackURI") or ""
        m = re.search(r"/sonos/stream/([^/?]+)\.\w+\?", uri)
        sid = m.group(1) if m else None
        index = None
        song = None
        if sid:
            i = self.offset + track - 1
            if 0 <= i < len(self.songs) and self.songs[i].get("id") == sid:
                index, song = i, self.songs[i]
            else:
                hit = next((j for j, s in enumerate(self.songs) if s.get("id") == sid), None)
                if hit is not None:
                    index, song = hit, self.songs[hit]
        pos = _ms(pi.get("RelTime"))
        dur = _ms(pi.get("TrackDuration"))
        now = time.time() * 1000
        state = {"playing": playing, "pos": pos, "dur": dur, "at": now,
                 "volume": int(vol.get("CurrentVolume") or 0) / 100, "shuffle": False,
                 "repeat": {"REPEAT_ALL": "all", "REPEAT_ONE": "one"}.get(ts.get("PlayMode", ""), "off"),
                 "index": index if index is not None else 0, "count": len(self.songs), "title": self.title,
                 "qsig": self._qsig()}
        if song:
            state["song"] = song
            state["listener"] = self.user  # their Tonearm controls it like one of their own
        elif self.live:
            state["title"] = "In sync with the group"
        elif uri and not sid and playing:
            state["title"] = "Playing from Sonos"  # something else plays (the Sonos app, TV, …)
        self._last = {**state, "track": track, "mode": ts.get("PlayMode", "NORMAL"),
                      "index": index if index is not None else None}
        self._scrobble(sid, playing, pos, dur)
        key = f"{sid}|{playing}|{index}|{state['volume']}|{state['repeat']}|{state['qsig']}"
        moved = abs(pos - (self.dev.state.get("pos", 0) + ((now - self.dev.state.get("at", now)) if self.dev.state.get("playing") else 0))) > 2000
        if force or key != self._sent_key or moved or time.time() - self._sent_at > 10:
            self._sent_key, self._sent_at = key, time.time()
            await connect.set_state(self.dev, state)

    def _scrobble(self, sid: str | None, playing: bool, pos: int, dur: int) -> None:
        """A play counts after half the song or 4 minutes heard, like Navidrome's own rule."""
        p = self._play
        now = time.time()
        if not sid:
            self._play = None
            return
        if p is None or p["id"] != sid or pos + 5000 < p["pos"]:  # another song, or it started over
            p = self._play = {"id": sid, "start": now - pos / 1000, "heard": 0.0, "pos": pos, "t": now, "done": False}
            cred = creds_of(self.user)
            if cred and playing:
                asyncio.create_task(_scrobble(cred, sid, None))
        if playing:
            p["heard"] += min(now - p["t"], 5)
        p["t"], p["pos"] = now, pos
        need = min(240.0, (dur / 1000 or 240) / 2)
        if not p["done"] and p["heard"] >= need:
            p["done"] = True
            cred = creds_of(self.user)
            if cred:
                asyncio.create_task(_scrobble(cred, sid, int(p["start"] * 1000)))
            else:
                log.info("sonos %s: a play of %s, but no listener to count it for", self.name, sid)


async def _scrobble(cred: dict, sid: str, at_ms: int | None) -> None:
    params = [("id", sid), ("submission", "false" if at_ms is None else "true")]
    if at_ms is not None:
        params.append(("time", str(at_ms)))
    try:
        await importer._as_user(cred, "scrobble", params)
    except Exception as e:
        log.warning("sonos: scrobble for %s failed: %s", cred.get("u"), e)


# ------------------------------------------------------------------ finding speakers
_speakers: dict[str, Speaker] = {}
_delays_cache: dict[str, float] | None = None


def _delays() -> dict[str, float]:
    """Each speaker's delay on the live stream as last calibrated (ms)."""
    global _delays_cache
    if _delays_cache is None:
        try:
            _delays_cache = {k: float(v) for k, v in json.loads((settings.data_dir / "sonos_delays.json").read_text()).items()}
        except (OSError, ValueError):
            _delays_cache = {}
    return _delays_cache


def _save_delay(uid: str, ms: float) -> None:
    d = _delays()
    d[uid] = round(ms, 1)
    try:
        (settings.data_dir / "sonos_delays.json").write_text(json.dumps(d))
    except OSError as e:
        log.warning("sonos: cannot keep the calibrated delay: %s", e)
_known_ips: set[str] = set()


def speaker(uid: str) -> Speaker | None:
    return _speakers.get(uid)


async def _is_sonos(ip: str) -> bool:
    try:
        r = await _http.get(f"http://{ip}:1400/xml/device_description.xml", timeout=1.5)
        return r.status_code == 200 and "Sonos" in r.text
    except Exception:
        return False


async def _scan() -> None:
    ips = set(settings.sonos_hosts)
    if settings.sonos_subnet:
        try:
            net = ipaddress.ip_network(settings.sonos_subnet, strict=False)
            ips |= {str(h) for h in net.hosts()} if net.num_addresses <= 1024 else set()
        except ValueError:
            log.warning("SONOS_SUBNET %r is not a network", settings.sonos_subnet)
    sem = asyncio.Semaphore(64)

    async def one(ip: str) -> str | None:
        async with sem:
            return ip if await _is_sonos(ip) else None
    found = {ip for ip in await asyncio.gather(*(one(i) for i in ips)) if ip}
    if found:
        _known_ips.clear()
        _known_ips.update(found)


async def _topology() -> None:
    """One Connect device per Sonos group (its coordinator), named after its rooms."""
    for ip in list(_known_ips):
        try:
            zs = await soap(ip, ZGT, "GetZoneGroupState")
            break
        except Exception:
            continue
    else:
        return
    root = ET.fromstring(zs.get("ZoneGroupState") or "<x/>")
    groups = {}
    for g in root.iter("ZoneGroup"):
        coord = g.get("Coordinator") or ""
        members = [m for m in g.iter("ZoneGroupMember") if m.get("Invisible") != "1"]
        lead = next((m for m in members if m.get("UUID") == coord), None)
        if lead is None:
            continue
        ip = urlparse(lead.get("Location") or "").hostname or ""
        rooms = [lead.get("ZoneName") or "Sonos"] + [m.get("ZoneName") or "" for m in members if m is not lead]
        name = rooms[0] + (f" + {len(rooms) - 1}" if len(rooms) > 1 else "")
        groups[coord] = (ip, name)
        for m in members:
            h = urlparse(m.get("Location") or "").hostname
            if h:
                _known_ips.add(h)
    for uid, (ip, name) in groups.items():
        sp = _speakers.get(uid)
        if sp is None:
            sp = _speakers[uid] = Speaker(uid, ip, name)
            await connect.add_virtual(sp.dev)
            log.info("sonos: %s (%s) in Connect", name, ip)
        elif sp.ip != ip or sp.name != name:
            sp.ip, sp.name = ip, name
            sp.dev.name = name
            await connect.add_virtual(sp.dev)
    for uid in [u for u in _speakers if u not in groups]:
        sp = _speakers.pop(uid)
        await connect.remove_virtual(sp.dev.id)


async def run_forever() -> None:
    last_scan = 0.0
    last_topo = 0.0
    where = None
    while True:
        if not enabled():  # may be set up later in the web UI
            await asyncio.sleep(10)
            continue
        try:
            if (now := (settings.sonos_hosts, settings.sonos_subnet)) != where:
                where, last_scan = now, 0.0
            if time.time() - last_scan > 600 or not _known_ips:
                await _scan()
                last_scan = time.time()
            if time.time() - last_topo > 30:
                await _topology()
                last_topo = time.time()
            await asyncio.gather(*(sp.poll() for sp in list(_speakers.values())))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("sonos loop")
        await asyncio.sleep(2)


# ------------------------------------------------------------------ serving the speaker
async def stream(sid: str, user: str, range_header: str | None, head: bool = False):
    """(status, headers, async byte iterator; b"" for [head]) of a song for the speaker."""
    song = await navidrome.get_song(sid) or {"id": sid}
    ext, mime, transcode = _ext(song)
    cred = creds_of(user)
    params: list[tuple[str, str]] = importer._user_params(cred) if cred else [
        (k, v) for k, v in navidrome._auth(settings.nd_user, settings.nd_pass).items()]
    params = [(k, v) for k, v in params if k != "f"] + [("id", sid)]
    params += [("format", "mp3"), ("maxBitRate", "320"), ("estimateContentLength", "true")] if transcode else [("format", "raw")]
    headers = {"Range": range_header} if range_header else {}
    req = _http.build_request("GET", f"{settings.nd_url}/rest/stream", params=params, headers=headers,
                              timeout=httpx.Timeout(None, connect=5))
    r = await _http.send(req, stream=True)
    if r.status_code >= 400 or not r.headers.get("content-type", "").startswith(("audio", "application/ogg", "application/octet")):
        await r.aclose()
        return 502, {}, None
    out = {"Content-Type": mime, "Accept-Ranges": r.headers.get("accept-ranges", "bytes")}
    for h in ("content-length", "content-range"):
        if h in r.headers:
            out[h.title()] = r.headers[h]

    if head:
        await r.aclose()
        return r.status_code, out, b""

    async def body():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()
    return r.status_code, out, body()
