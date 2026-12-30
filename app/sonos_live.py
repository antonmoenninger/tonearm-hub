"""A Sonos as an exact member of a Tonearm group: one endless live stream instead of tracks.

The group's leader hosts a Snapcast stream (Tonearm snapcast.dart): 20 ms PCM chunks, each
stamped with the time it is to be heard, [bufferMs] after its stamp. Music Hub joins it like any
Snapcast client, but instead of playing the chunks it feeds them, MP3-encoded, to the Sonos as an
internet radio station (x-rincon-mp3radio). The Sonos never gets a transport command (pause and
skip happen inside the stream), so its delay stays the same: measured on a SYMFONISK floor lamp,
3.84 s from a sample entering the encoder to it being heard, steady within a few ms, the speaker
running ~17 ppm fast.

So a chunk stamped T goes into the encoder at T + bufferMs - delay, and the leader raises the
group's buffer to cover the delay (the whole group then plays ~4 s after the leader decodes;
pause is still instant: the host mutes every member at once, the Sonos by SetMute).

Clock: Snapcast Time messages, like snapclient: server time = local monotonic + diff.
Drift: the speaker's clock runs [ppm] fast; one sample is repeated every 1/ppm samples, so its
buffer (and the group's timing) stays put.

Calibration (sonos_calib.py): the delay is not quite the same at every start (±70 ms), so a
member's microphone measures it while the music plays. For that the stream keeps the last
[REF_SECONDS] of what the group hears (the reference) and can play a window with the speaker's
polarity flipped (inaudible, but its peak in the correlation changes sign: that is how the
speaker is told apart from the others).
"""
from __future__ import annotations

import array
import asyncio
import json
import logging
import socket
import struct
import time
from collections import deque

log = logging.getLogger("musichub.sonos_live")

RATE, CHANNELS, FRAME = 48000, 2, 4  # s16 stereo
REF_SECONDS = 40


def _now_us() -> int:
    return time.monotonic_ns() // 1000


class LiveStream:
    """One Sonos following one leader's stream. [on_settings](volume 0–1, muted) for the speaker."""

    def __init__(self, hosts: list[str], port: int, dev_id: str, name: str, delay_ms: int, ppm: float,
                 on_settings=None):
        self.hosts, self.port, self.dev_id, self.name = hosts, port, dev_id, name
        self.delay_us = delay_ms * 1000
        self.ppm = ppm
        self.on_settings = on_settings
        self.buffer_us = 700_000
        self._diffs: deque[float] = deque(maxlen=50)
        self.diff_us = 0.0  # server time = local + diff
        self._chunks: deque[tuple[int, bytes]] = deque()  # (server stamp µs, pcm)
        self._listeners: list[asyncio.Queue] = []
        self._tasks: list[asyncio.Task] = []
        self._writer: asyncio.StreamWriter | None = None
        self._id = 0
        self._dup_every = int(1e6 / ppm) if ppm > 0 else 0
        self._since_dup = 0
        self.host: str | None = None
        self.running = False
        # what the group heard: (server stamp µs, pcm), the last REF_SECONDS (calibration)
        self.ref: deque[tuple[int, bytes]] = deque(maxlen=REF_SECONDS * 50)
        # heard-time window (server µs) in which the speaker plays with its polarity flipped
        self.flip: tuple[int, int] | None = None

    # ---------------------------------------------------------------- clocks, calibration
    def server_now(self) -> float:
        return _now_us() + self.diff_us

    def wall_minus_server_us(self) -> float:
        """Music Hub's wall clock (time.time, what Connect devices sync to) − the stream's clock."""
        return time.time() * 1e6 - self.server_now()

    def set_delay(self, ms: float) -> None:
        """A new speaker delay, at once: the feed skips or fills that much (a short jump)."""
        self.delay_us = int(ms * 1000)

    @staticmethod
    def _invert(pcm: bytes) -> bytes:
        a = array.array("h", pcm)
        for i in range(len(a)):
            a[i] = 32767 if a[i] == -32768 else -a[i]
        return a.tobytes()

    # ---------------------------------------------------------------- the speaker's HTTP side
    def listen(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=400)
        self._listeners.append(q)
        return q

    def unlisten(self, q: asyncio.Queue) -> None:
        if q in self._listeners:
            self._listeners.remove(q)

    def _out(self, mp3: bytes) -> None:
        if not mp3:
            return
        for q in list(self._listeners):
            try:
                q.put_nowait(mp3)
            except asyncio.QueueFull:  # a listener that stopped reading
                self.unlisten(q)

    # ---------------------------------------------------------------- the Snapcast side
    async def start(self) -> bool:
        for h in self.hosts:
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection(h, self.port), 1.5)
            except (OSError, asyncio.TimeoutError):
                continue
            self.host, self._writer = h, w
            w.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.running = True
            self._send(5, self._json({"Arch": "x86_64", "ClientName": "Music Hub", "HostName": self.name,
                                      "ID": self.dev_id, "Instance": 1, "MAC": "00:00:00:00:00:00",
                                      "OS": "Music Hub", "SnapStreamProtocolVersion": 2, "Version": "0.27.0"}))
            self._tasks = [asyncio.create_task(t) for t in (self._read(r), self._time(), self._feed())]
            log.info("sonos live %s: following %s:%d", self.name, h, self.port)
            return True
        return False

    async def stop(self) -> None:
        self.running = False
        for t in self._tasks:
            t.cancel()
        self._tasks = []
        if self._writer:
            self._writer.close()
            self._writer = None
        self._chunks.clear()

    @staticmethod
    def _json(d: dict) -> bytes:
        j = json.dumps(d).encode()
        return struct.pack("<I", len(j)) + j

    def _send(self, typ: int, payload: bytes) -> None:
        if not self._writer:
            return
        self._id = (self._id + 1) & 0xFFFF
        now = _now_us()
        head = struct.pack("<HHHiiiiI", typ, self._id, 0, now // 1_000_000, now % 1_000_000, 0, 0, len(payload))
        self._writer.write(head + payload)

    async def _time(self) -> None:
        while self.running:
            self._send(4, struct.pack("<ii", 0, 0))
            await asyncio.sleep(0.2 if len(self._diffs) < 10 else 1.0)

    async def _read(self, r: asyncio.StreamReader) -> None:
        try:
            while self.running:
                head = await r.readexactly(26)
                typ, _id, _ref, ss, su, _rs, _ru, size = struct.unpack("<HHHiiiiI", head)
                body = await r.readexactly(size)
                recv = _now_us()
                if typ == 2:  # WireChunk: stamp, size, pcm
                    s, u, n = struct.unpack("<iiI", body[:12])
                    chunk = (s * 1_000_000 + u, body[12:12 + n])
                    self._chunks.append(chunk)
                    self.ref.append(chunk)
                elif typ == 4:  # Time: c2s latency (mixed clocks); s2c from the header
                    ls, lu = struct.unpack("<ii", body[:8])
                    c2s = ls * 1_000_000 + lu
                    s2c = recv - (ss * 1_000_000 + su)
                    self._diffs.append((c2s - s2c) / 2)
                    self.diff_us = sorted(self._diffs)[len(self._diffs) // 2]
                elif typ == 3:  # ServerSettings
                    n = struct.unpack("<I", body[:4])[0]
                    st = json.loads(body[4:4 + n])
                    self.buffer_us = int(st.get("bufferMs", 700)) * 1000
                    if self.on_settings:
                        await self.on_settings(int(st.get("volume", 100)) / 100, bool(st.get("muted")))
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as e:
            log.info("sonos live %s: stream ended (%s)", self.name, e)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("sonos live %s", self.name)
        self.running = False

    async def _feed(self) -> None:
        """Into the encoder at stamp + buffer - delay (server clock); silence where nothing is."""
        import lameenc
        enc = lameenc.Encoder()
        enc.set_bit_rate(320)
        enc.set_in_sample_rate(RATE)
        enc.set_channels(CHANNELS)
        enc.set_quality(2)
        silence = bytes(RATE // 50 * FRAME)
        # server time the next 20 ms go in; locked to the chunks' stamps (stamp + buffer - delay)
        # whenever one fits, silence in between, so the speaker's stream never pauses
        next_at = None
        while self.running:
            if len(self._diffs) < 3:  # no clock yet
                await asyncio.sleep(0.05)
                continue
            server_now = _now_us() + self.diff_us
            if next_at is None or abs(server_now - next_at) > 500_000:
                next_at = server_now  # start, this task fell far behind, or the clock moved
            while next_at <= server_now:
                want = next_at - self.buffer_us + self.delay_us  # the stamp due now
                while self._chunks and self._chunks[0][0] < want - 10_000:
                    self._chunks.popleft()  # too late for the speaker
                pcm = silence
                if self._chunks and self._chunks[0][0] <= want + 10_000:
                    stamp, pcm = self._chunks.popleft()
                    next_at = stamp + self.buffer_us - self.delay_us  # lock on (at most 10 ms)
                    f = self.flip
                    if f and f[0] <= stamp + self.buffer_us < f[1]:
                        pcm = self._invert(pcm)
                self._out(enc.encode(self._stretch(pcm)))
                next_at += 20_000
            await asyncio.sleep(0.005)

    def _stretch(self, pcm: bytes) -> bytes:
        """The speaker plays [ppm] fast: repeat one frame every 1/ppm frames."""
        if not self._dup_every:
            return pcm
        n = len(pcm) // FRAME
        self._since_dup += n
        if self._since_dup < self._dup_every:
            return pcm
        self._since_dup -= self._dup_every
        return pcm + pcm[-FRAME:]
