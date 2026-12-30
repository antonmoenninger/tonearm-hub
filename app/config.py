"""Runtime configuration from environment variables; options.py lays the admin's changes over it."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _user_map(raw: str) -> dict[str, str]:
    """"1=alice,23456=bob" -> {"1": "alice", ...} (Plex account id -> hub user)."""
    out: dict[str, str] = {}
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


SOURCES = ("ytdlp",)


def _sources() -> tuple[str, ...]:
    """DOWNLOAD_SOURCES in the order to try them. None unless set: downloading is something the
    owner of a server switches on."""
    return tuple(s for s in (x.strip() for x in _env("DOWNLOAD_SOURCES").split(",")) if s in SOURCES)


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "/data")))
    download_dir: Path = field(default_factory=lambda: Path(_env("DOWNLOAD_DIR", "/downloads")))

    nd_url: str = field(default_factory=lambda: _env("ND_URL", "http://navidrome:4533").rstrip("/"))
    nd_user: str = field(default_factory=lambda: _env("ND_ADMIN_USER"))
    nd_pass: str = field(default_factory=lambda: _env("ND_ADMIN_PASS"))
    # Library id + folder (relative to the library root) where downloads appear in Navidrome
    nd_library_id: int = field(default_factory=lambda: int(_env("ND_LIBRARY_ID", "1")))
    nd_download_prefix: str = field(default_factory=lambda: _env("ND_DOWNLOAD_PREFIX", "downloads").strip("/"))

    download_sources: tuple = field(default_factory=_sources)
    ytdlp_format: str = field(default_factory=lambda: "m4a" if _env("YTDLP_FORMAT") == "m4a" else "opus")
    # YouTube changes often: fetch new yt-dlp releases into DATA_DIR once a week
    ytdlp_auto_update: bool = field(default_factory=lambda: _env("YTDLP_AUTO_UPDATE", "1") != "0")

    plex_url: str = field(default_factory=lambda: _env("PLEX_URL").rstrip("/"))
    plex_token: str = field(default_factory=lambda: _env("PLEX_TOKEN"))
    plex_section: str = field(default_factory=lambda: _env("PLEX_SECTION", "2"))
    plex_user_map: dict = field(default_factory=lambda: _user_map(_env("PLEX_USER_MAP")))
    plex_poll_seconds: int = field(default_factory=lambda: int(_env("PLEX_POLL_SECONDS", "120")))
    # Where Plex sees DOWNLOAD_DIR; new downloads trigger a Plex scan of just that folder
    plex_download_path: str = field(
        default_factory=lambda: _env("PLEX_DOWNLOAD_PATH", "/music/downloads").rstrip("/"))

    ingest_secret: str = field(default_factory=lambda: _env("INGEST_SECRET"))
    session_secret: str = field(default_factory=lambda: _env("SESSION_SECRET") or secrets.token_hex(32))
    # Tonearm recommendation engine, reached by clients through /engine/*
    engine_url: str = field(default_factory=lambda: _env("ENGINE_URL").rstrip("/"))
    public_name: str = field(default_factory=lambda: _env("HUB_NAME", "Music Hub"))
    # Sonos speakers in Connect (sonos.py): Music Hub as the speakers reach it on the LAN, and
    # where to find them (addresses and/or a subnet to scan for port 1400)
    hub_lan_url: str = field(default_factory=lambda: _env("HUB_LAN_URL").rstrip("/"))
    sonos_hosts: tuple = field(default_factory=lambda: tuple(h.strip() for h in _env("SONOS_HOSTS").split(",") if h.strip()))
    sonos_subnet: str = field(default_factory=lambda: _env("SONOS_SUBNET"))
    # how much later a Sonos plays than it says (following a Tonearm group)
    sonos_delay_ms: int = field(default_factory=lambda: int(_env("SONOS_DELAY_MS", "0") or 0))
    # a Sonos in an exact-sync group (sonos_live.py): its delay on a live MP3 stream and how
    # fast its clock runs (measured on a SYMFONISK floor lamp: 3.84 s, ~17 ppm)
    sonos_live_delay_ms: int = field(default_factory=lambda: int(_env("SONOS_LIVE_DELAY_MS", "3840") or 3840))
    sonos_ppm: float = field(default_factory=lambda: float(_env("SONOS_PPM", "17") or 0))

    @property
    def plex_enabled(self) -> bool:
        return bool(self.plex_url and self.plex_token)

    @property
    def sources(self) -> tuple[str, ...]:
        """The download sources that can be used now, best first."""
        return tuple(self.download_sources)


settings = Settings()
