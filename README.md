# Music Hub

> [!WARNING]
> **Legal notice: downloading music can be illegal where you live.**
> Music Hub can download songs. Whether you may do that depends on the law of your country and on the song.
> Downloading copyrighted music without permission is illegal in many countries, and it can break the terms
> of YouTube, Spotify, Deezer and others.
>
> - **Every download source is off** until the owner of a server switches one on. Everything else works without.
> - Only download what you have the right to: your own music, freely licensed music, or music whose rights
>   holder allows it.
> - Whoever runs a server and whoever downloads is responsible for it, not the authors of this software.
> - This is not legal advice, and the software comes without any warranty (see `LICENSE`).

The server behind [Tonearm](https://github.com/antonmoenninger/tonearm-player), for a Navidrome library
(and Plex, if you have it):

- **Search and downloads**: songs that are not in the library, from Deezer or a Spotify link, downloaded into
  `DOWNLOAD_DIR/<Artist>/<Album>/` and scanned into Navidrome.
- **Public Spotify playlists** become Navidrome playlists: they appear at once with the songs the library has,
  missing ones download in order and slot in.
- **Statistics and Rewind**: Navidrome and Plex plays combined, with public share links.
- **Connect**: devices control each other, Sonos speakers included. **Keeping a
  Sonos in sync with other devices is experimental and works poorly** (echo, drifting); on its own it plays fine.
- **Subsonic proxy**: any Subsonic app can point at Music Hub instead of Navidrome and finds songs
  that are not in the library too; playing one downloads it first.
- Passes the Tonearm recommendation engine through at `/engine/*` and gives it the plays.

All of that is used from the app. The **web page** is for admins: the state of the connections,
downloads, settings and accounts. It speaks English and German.

## Download sources

`DOWNLOAD_SOURCES` (or Settings → Downloads) lists them in the order to try; when one fails, the next
one gets its turn. **None is on by default.** Check what the law
and the services' terms allow where you live.

| Source | Needs | Gives |
|---|---|---|
| `ytdlp` | nothing (part of the image) | YouTube Music's audio (Opus or AAC, not re-encoded), matched by artist, title and length; if no version fits, it fails rather than take another one |

Search uses Deezer, and Spotify links are read from Spotify's public embed pages
(playlists: the first 100 songs). yt-dlp updates itself in `DATA_DIR/ytdlp` once a week
(`YTDLP_AUTO_UPDATE=0` turns that off). If YouTube wants a sign-in, which is usual for VPN and data
centre addresses, yt-dlp can use your own cookies from `DATA_DIR/youtube-cookies.txt`.

Settings made on the web page are kept in the database and win over the environment.

Tests: `pip install -r requirements-dev.txt && python -m pytest tests`. Web page: React, Vite, Tailwind
and shadcn/ui in `frontend/` (`npm run dev` passes `/api` on to a local Music Hub on :8095).

## Pieces

| Part | Where |
|---|---|
| Hub (FastAPI) | `app/` |
| Web page (React) | `frontend/` |
| Navidrome plugin `Music Hub Sync` (Go, WebAssembly) | `plugin/` |

How data flows:

- Plex plays: the Hub polls Plex's history every 2 min (`PLEX_USER_MAP` maps Plex account ids to Navidrome users).
- Navidrome plays: the plugin reads each user's scrobble history every minute and POSTs it to `/api/ingest/navidrome`.
- Songs are matched to Navidrome tracks in the background for covers, genres and durations.
- Scans need a Navidrome admin, so the Hub queues folders and the plugin (which has an admin user assigned) runs a targeted `startScan`.
- Sonos plays (`app/sonos.py`): each Sonos group shows up in Tonearm Connect. The Hub fills the speaker's queue with signed links to `/sonos/stream/…` (Navidrome, as the listener) and scrobbles to Navidrome as the listener, so the plugin picks those plays up like any other. Needs `HUB_LAN_URL` (the Hub as the speakers reach it) and `SONOS_HOSTS` and/or `SONOS_SUBNET`.

## Install

You need a Navidrome with an admin account, and Docker.

1. Switch plugins on in Navidrome: add `ND_PLUGINS_ENABLED=true` to its environment and restart it.
2. Make the folders, so that they belong to you and not to root (the compose file runs as user 1000):

   ```sh
   mkdir -p data /path/to/music/downloads /path/to/navidrome/data/plugins
   ```
3. Take `docker-compose.yml`, put in those folders and the name of Navidrome's network, and run
   `docker compose up -d`.
4. Open port 8095. The page asks for Navidrome's address and an admin's sign-in, then sets up the account,
   the download folder and the plugin. It ends with the legal notice; downloads stay off unless you confirm it
   and switch them on.

Do this right after starting it: until it is set up, anyone who can open the page can do it.

Music Hub makes its own, normal Navidrome account with a random password. That password and the secrets are kept in
`data/`, so treat that folder as private. The admin password is used for the setup and not kept. If the plugins folder cannot be
mounted, the page offers the plugin as a download. "Set up" on the status page opens the plugin step again.

**Update:** `docker compose pull && docker compose up -d`. To update the plugin as well, open its step again from
`/plugin`.

**Without the page:** set `ND_URL`, `ND_ADMIN_USER`, `ND_ADMIN_PASS`, `INGEST_SECRET` and `SESSION_SECRET` in the environment. They win
over what the page saved, and with an account set the setup never shows. `app/config.py` lists all of them.

## Licence

MIT, see `LICENSE`: use it, fork it, change it. Two parts of the image come from GPL projects and stay under their
licence: [mutagen](https://github.com/quodlibet/mutagen) (GPL-2.0-or-later), and the built plugin `musichub.ndp`, which contains
[Navidrome's plugin kit](https://github.com/navidrome/navidrome) (GPL-3.0). FFmpeg, from `imageio-ffmpeg`, is GPL too. Whoever passes
the built image on has to follow those licences.

Music Hub is not connected to Spotify, Deezer, YouTube, Plex, Sonos or Navidrome.
