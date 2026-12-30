import { ExternalLink, ListMusic, Loader2 } from "lucide-react"
import { useEffect, useState } from "react"
import { useParams } from "react-router-dom"

import { Logo } from "@/components/app-shell"
import { api } from "@/lib/api"
import { mmss } from "@/lib/format"

type SharedPlaylist = {
  name: string
  owner: string
  comment: string
  cover: string
  duration: number
  songs: { title: string; artist: string; album: string; duration: number; cover: string }[]
}

/** Public, read-only playlist behind a share link (no login, no music). */
export default function SharedPlaylistPage() {
  const { token = "" } = useParams()
  const [data, setData] = useState<SharedPlaylist | null>(null)
  const [error, setError] = useState("")

  useEffect(() => {
    api<SharedPlaylist>(`/api/public/playlist/${encodeURIComponent(token)}`).then(setData).catch((e) => setError(e.message))
  }, [token])

  useEffect(() => {
    if (data) document.title = `${data.name} · Playlist`
  }, [data])

  const cover = (id: string, size = 300) =>
    id ? `/api/public/playlist/${encodeURIComponent(token)}/cover?id=${encodeURIComponent(id)}&size=${size}` : ""
  const spotify = (s: { title: string; artist: string }) =>
    `https://open.spotify.com/search/${encodeURIComponent(`${s.artist} ${s.title}`)}`

  return (
    <div className="mx-auto grid max-w-3xl gap-6 p-4 py-8">
      <div className="flex items-center gap-2.5 font-display text-lg font-bold"><Logo /> Playlist</div>
      {error ? (
        <p className="text-muted-foreground">{error}</p>
      ) : !data ? (
        <Loader2 className="animate-spin text-muted-foreground" />
      ) : (
        <>
          <div className="flex flex-col gap-5 sm:flex-row sm:items-end">
            {data.cover ? (
              <img src={cover(data.cover, 600)} alt="" className="size-44 rounded-xl object-cover shadow-lg" />
            ) : (
              <div className="grid size-44 place-items-center rounded-xl bg-muted"><ListMusic className="size-12 text-muted-foreground" /></div>
            )}
            <div className="grid gap-1.5">
              <div className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Playlist von {data.owner}</div>
              <h1 className="font-display text-3xl font-bold leading-tight sm:text-4xl">{data.name}</h1>
              {data.comment && <p className="text-sm text-muted-foreground">{data.comment}</p>}
              <div className="text-sm text-muted-foreground">
                {data.songs.length} {data.songs.length === 1 ? "Song" : "Songs"} · {Math.round(data.duration / 60)} min
              </div>
            </div>
          </div>
          <ol className="grid">
            {data.songs.map((s, i) => (
              <li key={i} className="group flex items-center gap-3 rounded-lg px-2 py-2 hover:bg-muted/60">
                <span className="w-6 text-right text-sm tabular-nums text-muted-foreground">{i + 1}</span>
                {s.cover ? (
                  <img src={cover(s.cover, 96)} alt="" loading="lazy" className="size-10 rounded object-cover" />
                ) : (
                  <div className="size-10 rounded bg-muted" />
                )}
                <div className="min-w-0 flex-1">
                  <div className="truncate font-medium">{s.title}</div>
                  <div className="truncate text-sm text-muted-foreground">{s.artist}{s.album ? ` · ${s.album}` : ""}</div>
                </div>
                <span className="text-sm tabular-nums text-muted-foreground">{mmss(s.duration)}</span>
                <a href={spotify(s)} target="_blank" rel="noreferrer" title="Auf Spotify suchen"
                   className="text-muted-foreground opacity-60 hover:opacity-100 group-hover:opacity-100">
                  <ExternalLink className="size-4" />
                </a>
              </li>
            ))}
          </ol>
          <p className="text-sm text-muted-foreground">Mit einem Konto auf diesem Server hörst du die Playlist in Tonearm.</p>
        </>
      )}
    </div>
  )
}
