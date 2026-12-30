import { CircleAlert, CircleCheck, CircleDashed, Loader2, RefreshCw } from "lucide-react"
import { useCallback, useEffect, useState } from "react"
import { Link } from "react-router-dom"
import { toast } from "sonner"

import { PageHeader } from "@/components/app-shell"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { api, type ServerStatus, type Service } from "@/lib/api"
import { fmt } from "@/lib/format"
import { t } from "@/lib/i18n"

const ABOUT: Record<string, [string, string]> = {
  navidrome: ["Navidrome", t("The music library", "Die Musiksammlung")],
  plugin: ["Music Hub Sync", t("Plugin in Navidrome: plays, scans, hearts", "Plugin in Navidrome: Wiedergaben, Scans, Herzen")],
  engine: [t("Recommendations", "Empfehlungen"), t("Tonearm engine", "Tonearm-Engine")],
  deezer: ["Deezer", t("Search when Spotify is not available", "Suche, wenn Spotify nicht verfügbar ist")],
  ytdlp: ["yt-dlp", t("Downloads from YouTube Music", "Downloads von YouTube Music")],
  plex: ["Plex", t("Plays and folder scans", "Wiedergaben und Ordner-Scans")],
  sonos: ["Sonos", t("Speakers in Connect", "Lautsprecher in Connect")],
}

function Row({ s }: { s: Service }) {
  const [name, about] = ABOUT[s.id] ?? [s.id, ""]
  return (
    <li className="flex items-center gap-4 px-6 py-3.5">
      {s.state === "ok" ? <CircleCheck className="size-5 shrink-0 text-emerald-400" />
        : s.state === "error" ? <CircleAlert className="size-5 shrink-0 text-amber-400" />
          : <CircleDashed className="size-5 shrink-0 text-muted-foreground/50" />}
      <div className="min-w-0 flex-1">
        <div className={s.state === "off" ? "font-medium text-muted-foreground" : "font-medium"}>{name}</div>
        <div className="text-sm text-muted-foreground">{about}</div>
      </div>
      <div className={`max-w-[50%] text-right text-sm break-words ${s.state === "error" ? "text-amber-300" : "text-muted-foreground"}`}>
        {s.id === "plugin" && s.state !== "ok" && <Link to="/plugin" className="block font-medium text-foreground underline underline-offset-4">{t("Set up", "Einrichten")}</Link>}
        {s.state === "off" ? t("Not set up", "Nicht eingerichtet") : s.detail || t("Connected", "Verbunden")}
      </div>
    </li>
  )
}

export default function StatusPage() {
  const [data, setData] = useState<ServerStatus | null>(null)
  const [busy, setBusy] = useState(false)
  const load = useCallback(() => {
    setBusy(true)
    api<ServerStatus>("/api/admin/status").then(setData).catch((e) => toast.error(e.message)).finally(() => setBusy(false))
  }, [])
  useEffect(() => void load(), [load])

  const order = { error: 0, ok: 1, off: 2 }
  const services = data?.services.slice().sort((a, b) => order[a.state] - order[b.state])
  const broken = services?.filter((s) => s.state === "error").length ?? 0
  const d = data?.downloads ?? {}
  return (
    <>
      <PageHeader title="Status" sub={!data ? t("Checking the connections …", "Verbindungen werden geprüft …")
        : broken ? t(`${broken} of the connections need a look.`, `${broken} der Verbindungen brauchen einen Blick.`)
          : t("Everything that is set up answers.", "Alles Eingerichtete antwortet.")}>
        <Button variant="secondary" onClick={load} disabled={busy}>{busy ? <Loader2 className="animate-spin" /> : <RefreshCw />} {t("Check again", "Neu prüfen")}</Button>
      </PageHeader>
      {!data || !services ? <Skeleton className="h-96 rounded-xl" /> : (
        <div className="grid items-start gap-6 lg:grid-cols-[1fr_20rem]">
          <Card className="py-2"><CardContent className="px-0"><ul className="divide-y">{services.map((s) => <Row key={s.id} s={s} />)}</ul></CardContent></Card>
          <Card>
            <CardHeader>
              <CardTitle>Downloads</CardTitle>
              <CardDescription>
                {!data.folder_ok ? t("The download folder is not writable.", "In den Download-Ordner kann nicht geschrieben werden.")
                  : data.free_bytes == null ? "" : t(`${fmt(Math.round(data.free_bytes / 1e9))} GB free`, `${fmt(Math.round(data.free_bytes / 1e9))} GB frei`)}
              </CardDescription>
            </CardHeader>
            <CardContent className="grid gap-2 text-sm">
              {([[t("Waiting or running", "Wartend oder laufend"), (d.queued ?? 0) + (d.downloading ?? 0) + (d.importing ?? 0)],
                [t("Done", "Fertig"), d.done ?? 0], [t("Failed", "Fehlgeschlagen"), d.failed ?? 0]] as const).map(([l, n]) => (
                <div key={l} className="flex justify-between"><span className="text-muted-foreground">{l}</span><span className="tabular-nums">{fmt(n)}</span></div>
              ))}
              <Button asChild variant="secondary" className="mt-2"><Link to="/downloads">{t("Show downloads", "Downloads ansehen")}</Link></Button>
            </CardContent>
          </Card>
        </div>
      )}
    </>
  )
}
