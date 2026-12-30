"""Calibrating a Sonos in an exact-sync group by a member's microphone, while the music plays.

The speaker's delay on the live stream (sonos_live.py) is steady while it plays, but differs by
up to ~70 ms from one start to the next, so a fixed value leaves it audibly off. Measured here:

1. A group member with a microphone records ~13 s of the room (the app, on request).
2. The speaker plays the second half of that window with its polarity flipped (inaudible).
3. The room's impulse response from what the group plays (the stream's reference) to the
   microphone is estimated for each half (Wiener deconvolution). Every speaker is a peak at its
   own lag. The other members are the same in both halves, the Sonos changes sign: the halves'
   sum is the members, their difference the Sonos, without knowing which is louder or nearer.
4. Sonos lag − members' lag = how late the speaker is: its delay grows by that much.

The microphone's own latency and the recording's start time (only roughly known) shift both
peaks alike and drop out.
"""
from __future__ import annotations

import asyncio
import secrets
import time

import numpy as np

RATE = 48000
EDGE_S = 0.4      # left out at both ends of each half (the speakers' lags smear the boundary)
MAX_LAG_S = 0.9   # recording start + microphone latency + the error itself
BAND = (100, 7000)  # Hz: where music and microphone both have something
LAMBDA = 0.05      # Wiener regularisation, relative to the music's median power
MIN_SCORE = 40.0  # peak / median of the response: an absent speaker scores ~15, a heard one hundreds

_pending: dict[str, asyncio.Future] = {}


def expect() -> tuple[str, asyncio.Future]:
    """A one-time upload token and the future the recording arrives on."""
    tok = secrets.token_urlsafe(18)
    fut = asyncio.get_running_loop().create_future()
    _pending[tok] = fut
    return tok, fut


def forget(tok: str) -> None:
    _pending.pop(tok, None)


def deliver(tok: str, pcm: bytes, start_wall_ms: float) -> bool:
    fut = _pending.pop(tok, None)
    if fut is None or fut.done():
        return False
    fut.set_result((pcm, start_wall_ms, time.time()))
    return True


def reference(chunks, buffer_us: int, start_us: float, n: int) -> np.ndarray:
    """What the group heard from [start_us] (server clock) on, n samples of mono."""
    out = np.zeros(n, dtype=np.float32)
    for stamp, pcm in chunks:
        at = int(round((stamp + buffer_us - start_us) * RATE / 1e6))
        if at >= n or not pcm:
            continue
        st = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        mono = st[0::2] + st[1::2] if len(st) % 2 == 0 else st
        a, b = max(0, at), min(n, at + len(mono))
        if b > a:
            out[a:b] = mono[a - at:b - at]
    return out


def _response(mic: np.ndarray, ref: np.ndarray, max_lag: int) -> np.ndarray:
    """The room's impulse response from the music to the microphone, by Wiener deconvolution:
    [ref] covers [mic]'s span and max_lag more on both sides; lags −max_lag … +max_lag
    (microphone later = positive). Unlike a correlation it hardly depends on the music, so two
    halves with different music estimate the same response."""
    n = 1 << int(np.ceil(np.log2(len(mic) + len(ref))))
    x, y = np.fft.rfft(mic, n), np.fft.rfft(ref, n)
    f = np.fft.rfftfreq(n, 1 / RATE)
    band = (f >= BAND[0]) & (f <= BAND[1])
    p = np.abs(y) ** 2
    h = x * np.conj(y) / (p + LAMBDA * np.median(p[band]) + 1e-9)
    # a smooth band edge (Hann taper), so the peaks ring as little as possible
    w = np.zeros_like(f)
    w[band] = np.sin(np.pi * (f[band] - BAND[0]) / (BAND[1] - BAND[0])) ** 2
    c = np.fft.irfft(h * w, n)
    # mic[i] = ref[i + max_lag - lag]; the correlation peaks at k = lag - max_lag (circular)
    return c[(np.arange(-max_lag, max_lag + 1) - max_lag) % n]


def measure(mic: np.ndarray, ref: np.ndarray, split: int) -> dict:
    """[mic] and [ref] on one timeline (sample 0 = the same moment, roughly); the speaker's
    polarity is flipped from [split] on. Returns err_ms (+ = the Sonos is late) or a reason."""
    edge, max_lag = int(EDGE_S * RATE), int(MAX_LAG_S * RATE)
    halves = [(edge, split - edge), (split + edge, len(mic) - edge)]
    if any(b - a < 2 * RATE for a, b in halves):
        return {"ok": False, "why": "recording too short"}
    if np.sqrt(np.mean(np.square(ref[edge:-edge]))) < 30:
        return {"ok": False, "why": "the group is silent"}
    if np.sqrt(np.mean(np.square(mic[edge:-edge]))) < 3:
        return {"ok": False, "why": "the microphone heard nothing"}
    pad = np.pad(ref, max_lag)  # ref[i] is pad[i + max_lag]
    h1, h2 = (_response(mic[a:b], pad[a:b + 2 * max_lag], max_lag) for a, b in halves)
    members, sonos_h = np.abs(h1 + h2) / 2, np.abs(h1 - h2) / 2

    def peak(h: np.ndarray) -> tuple[int, float]:
        i = int(np.argmax(h))
        return i - max_lag, float(h[i] / (np.median(h) + 1e-12))

    member, ms_score = peak(members)
    sonos, ss_score = peak(sonos_h)
    res = {"member_ms": member * 1000 / RATE, "sonos_ms": sonos * 1000 / RATE,
           "member_score": round(ms_score, 1), "sonos_score": round(ss_score, 1)}
    if ss_score < MIN_SCORE:
        return {**res, "ok": False, "why": "could not hear the Sonos"}
    if ms_score < MIN_SCORE:
        return {**res, "ok": False, "why": "could not hear another speaker of the group"}
    return {**res, "ok": True, "err_ms": (sonos - member) * 1000 / RATE}
