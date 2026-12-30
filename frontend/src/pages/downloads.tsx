import { Disc3, Music, RotateCcw } from "lucide-react"
import { useCallback, useEffect, useState } from "react"
import { toast } from "sonner"

import { PageHeader } from "@/components/app-shell"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Skeleton } from "@/components/ui/skeleton"
import { api, post, type Download } from "@/lib/api"
import { locale, t } from "@/lib/i18n"

const STATE: Record<Download["status"], string> = {
  queued: t("Waiting", "Wartet"), downloading: t("Downloading", "Lädt"), importing: t("Importing", "Import"),
  done: t("Done", "Fertig"), failed: t("Failed", "Fehlgeschlagen"),
}
const SOURCE: Record<string, string> = { ytdlp: "yt-dlp" }
const running = (d: Download) => d.status !== "done" && d.status !== "failed"

export default function DownloadsPage() {
  const [rows, setRows] = useState<Download[] | null>(null)
  const load = useCallback(() => api<Download[]>("/api/downloads").then(setRows).catch((e) => toast.error(e.message)), [])
  const busy = rows?.some(running) ?? false
  useEffect(() => {
    load()
    const id = setInterval(load, busy ? 3000 : 20000)
    return () => clearInterval(id)
  }, [load, busy])

  const retry = async (ds: Download[]) => {
    try {
      await Promise.all(ds.map((d) => post(`/api/downloads/${d.id}/retry`)))
    } catch (e) {
      toast.error((e as Error).message)
    }
    load()
  }
  const failed = rows?.filter((d) => d.status === "failed") ?? []
  return (
    <>
      <PageHeader title="Downloads" sub={t("The last 60 songs and albums that were asked for in Tonearm.", "Die letzten 60 Songs und Alben, die in Tonearm angefordert wurden.")}>
        {failed.length > 1 && <Button variant="secondary" onClick={() => retry(failed)}><RotateCcw /> {t(`Retry all ${failed.length}`, `Alle ${failed.length} erneut versuchen`)}</Button>}
      </PageHeader>
      {!rows ? <Skeleton className="h-96 rounded-xl" /> : rows.length === 0 ? (
        <p className="text-muted-foreground">{t("Nothing has been downloaded yet.", "Es wurde noch nichts heruntergeladen.")}</p>
      ) : (
        <Card className="py-2"><CardContent className="px-0">
          <ul className="divide-y">
            {rows.map((d) => (
              <li key={d.id} className="flex items-center gap-4 px-4 py-3 sm:px-6">
                {d.image ? <img src={d.image} alt="" loading="lazy" className="size-11 rounded-md bg-muted object-cover" />
                  : <div className="grid size-11 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground">{d.kind === "album" ? <Disc3 /> : <Music />}</div>}
                <div className="min-w-0 flex-1">
                  <div className="truncate font-medium">{d.title || d.spotify_id}</div>
                  <div className="truncate text-sm text-muted-foreground">{d.artist}</div>
                  {d.status !== "done" && d.message && <div className={`mt-0.5 text-sm break-words ${d.status === "failed" ? "text-amber-300" : "text-muted-foreground"}`}>{d.message}</div>}
                </div>
                <div className="hidden text-right text-sm text-muted-foreground sm:block">
                  <div>{d.user}</div>
                  <div>{new Date(d.created * 1000).toLocaleDateString(locale, { day: "numeric", month: "short" })}{d.source ? ` · ${SOURCE[d.source] ?? d.source}` : ""}</div>
                </div>
                {d.status === "failed"
                  ? <Button size="sm" variant="secondary" onClick={() => retry([d])}><RotateCcw /> {t("Retry", "Erneut")}</Button>
                  : <Badge variant={d.status === "done" ? "outline" : "secondary"}>{STATE[d.status]}</Badge>}
              </li>
            ))}
          </ul>
        </CardContent></Card>
      )}
    </>
  )
}
