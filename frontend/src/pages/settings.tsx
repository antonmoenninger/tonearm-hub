import { ArrowDown, ArrowUp, Loader2, Undo2 } from "lucide-react"
import { useCallback, useEffect, useState, type ReactNode } from "react"
import { toast } from "sonner"

import { PageHeader } from "@/components/app-shell"
import { LegalNotice } from "@/components/legal"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { api, post, type Option, type Options, type ServerStatus } from "@/lib/api"
import { locale, t } from "@/lib/i18n"

const GROUP: Record<string, [string, string]> = {
  downloads: [t("Downloads", "Downloads"), t("Where songs come from that are not in the library. With no source switched on, nobody can download.",
    "Woher Songs kommen, die nicht in der Sammlung sind. Ohne eingeschaltete Quelle kann niemand herunterladen.")],
  plex: ["Plex", t("Counts what is played on Plex and scans new downloads there.", "Zählt, was auf Plex gehört wird, und scannt dort neue Downloads.")],
  sonos: ["Sonos", t("Speakers show up as devices in Tonearm. Playing one in sync with other devices is experimental and works poorly: expect an echo and drifting. A Sonos on its own plays fine.",
    "Lautsprecher erscheinen als Geräte in Tonearm. Gleichzeitig mit anderen Geräten zu spielen ist experimentell und klappt schlecht: Rechne mit Echo und Abdriften. Ein Sonos allein spielt gut.")],
  general: [t("General", "Allgemein"), ""],
}
const FIELD: Record<string, [string, string?]> = {
  public_name: [t("Name of this server", "Name dieses Servers")],
  engine_url: [t("Address of the recommendation engine", "Adresse der Empfehlungs-Engine"), "http://tonearm-engine:8096"],
  ytdlp_format: [t("Audio format from YouTube", "Audioformat von YouTube")],
  ytdlp_auto_update: [t("Update yt-dlp every week", "yt-dlp jede Woche aktualisieren")],
  nd_library_id: [t("Library number in Navidrome", "Nummer der Bibliothek in Navidrome")],
  nd_download_prefix: [t("Download folder inside that library", "Download-Ordner in dieser Bibliothek")],
  plex_url: [t("Address", "Adresse"), "http://192.168.1.10:32400"], plex_token: ["Token"],
  plex_section: [t("Number of the music library", "Nummer der Musik-Mediathek")],
  plex_download_path: [t("Download folder as Plex sees it", "Download-Ordner, wie Plex ihn sieht")],
  hub_lan_url: [t("Address of Music Hub in the home network", "Adresse von Music Hub im Heimnetz"), "http://192.168.1.10:8095"],
  sonos_hosts: [t("Speaker addresses, separated by commas", "Adressen der Lautsprecher, mit Komma getrennt")],
  sonos_subnet: [t("Network to search for speakers", "Netz, in dem Lautsprecher gesucht werden"), "192.168.1.0/24"],
}
const SOURCES: Record<string, [string, string]> = {
  ytdlp: ["yt-dlp", t("YouTube Music, matched by artist, title and length. Compressed audio. Check what the law and YouTube's terms allow where you live.",
    "YouTube Music, abgeglichen nach Künstler, Titel und Länge. Komprimierter Ton. Prüfe, was Gesetz und YouTubes Bedingungen bei dir erlauben.")],
}

function Switch({ on, onChange, label }: { on: boolean; onChange: (on: boolean) => void; label: string }) {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label} onClick={() => onChange(!on)}
      className={`h-6 w-10 shrink-0 rounded-full p-0.5 transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring ${on ? "bg-brand" : "bg-input"}`}>
      <span className={`block size-5 rounded-full bg-white transition-transform ${on ? "translate-x-4" : ""}`} />
    </button>
  )
}

/** Sources that are on come first, in the order they are tried. */
function Sources({ value, onChange }: { value: string[]; onChange: (v: string[]) => void }) {
  const all = [...value, ...Object.keys(SOURCES).filter((s) => !value.includes(s))]
  const move = (s: string, by: number) => {
    const v = value.filter((x) => x !== s)
    v.splice(value.indexOf(s) + by, 0, s)
    onChange(v)
  }
  return (
    <div className="grid gap-2 sm:col-span-2">
      {all.map((s) => {
        const at = value.indexOf(s)
        return (
          <div key={s} className="flex items-center gap-4 rounded-xl border p-4">
            <Switch label={SOURCES[s][0]} on={at >= 0} onChange={(on) => onChange(on ? [...value, s] : value.filter((x) => x !== s))} />
            <div className="min-w-0 flex-1">
              <div className="font-medium">{SOURCES[s][0]}{value.length > 1 && at >= 0 && <span className="ml-2 text-sm font-normal text-muted-foreground">{at === 0 ? t("tried first", "wird zuerst versucht") : t("when the first fails", "wenn die erste scheitert")}</span>}</div>
              <div className="text-sm text-muted-foreground">{SOURCES[s][1]}</div>
            </div>
            {value.length > 1 && at >= 0 && (at === 0
              ? <Button type="button" size="icon" variant="ghost" aria-label={t("Move down", "Nach unten")} onClick={() => move(s, 1)}><ArrowDown /></Button>
              : <Button type="button" size="icon" variant="ghost" aria-label={t("Move up", "Nach oben")} onClick={() => move(s, -1)}><ArrowUp /></Button>)}
          </div>
        )
      })}
    </div>
  )
}

type Value = NonNullable<Option["value"]> | null

function YtDlp() {
  const [s, setS] = useState<ServerStatus["ytdlp"] | null>(null)
  const [busy, setBusy] = useState(false)
  const load = useCallback(() => api<ServerStatus>("/api/admin/status").then((r) => setS(r.ytdlp)).catch(() => {}), [])
  useEffect(() => void load(), [load])
  const update = async () => {
    setBusy(true)
    try {
      const r = await post<{ version: string }>("/api/admin/ytdlp/update")
      toast.success(`yt-dlp ${r.version}`)
      load()
    } catch (e) {
      toast.error((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="flex flex-wrap items-center gap-3 text-sm text-muted-foreground sm:col-span-2">
      <span>yt-dlp {s?.version ?? "…"}{s?.updated ? ` · ${t("updated", "aktualisiert")} ${new Date(s.updated * 1000).toLocaleDateString(locale)}` : ""}</span>
      <Button type="button" size="sm" variant="secondary" onClick={update} disabled={busy}>{busy && <Loader2 className="animate-spin" />} {t("Update now", "Jetzt aktualisieren")}</Button>
    </div>
  )
}

export default function SettingsPage() {
  const [data, setData] = useState<Options | null>(null)
  const [edit, setEdit] = useState<Record<string, Value>>({})
  const [saving, setSaving] = useState(false)
  const [legal, setLegal] = useState(true) // the notice was confirmed on the server
  const [agree, setAgree] = useState(false)
  useEffect(() => void api<{ ok: boolean }>("/api/admin/legal").then((r) => setLegal(r.ok)).catch(() => {}), [])
  useEffect(() => void api<Options>("/api/admin/settings").then(setData).catch((e) => toast.error(e.message)), [])

  const was = (data?.downloads?.download_sources?.value ?? []) as string[]
  const switchesOn = !legal && ((edit.download_sources ?? []) as string[]).some((s) => !was.includes(s))
  const set = (k: string, v: Value) => setEdit((e) => ({ ...e, [k]: v }))
  const save = async (changes: Record<string, Value>) => {
    setSaving(true)
    try {
      if (switchesOn && agree) {
        await post("/api/admin/legal")
        setLegal(true)
      }
      setData(await api<Options>("/api/admin/settings", { method: "PUT", body: JSON.stringify(changes) }))
      setEdit((e) => Object.fromEntries(Object.entries(e).filter(([k]) => !(k in changes))))
      toast.success(t("Saved", "Gespeichert"))
    } catch (e) {
      toast.error((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  const field = (k: string, o: Option): ReactNode => {
    const [label, hint] = FIELD[k] ?? [k]
    const v = k in edit ? edit[k] : (o.value ?? "")
    if (o.kind === "sources") return <Sources key={k} value={v as string[]} onChange={(x) => set(k, x)} />
    if (o.kind === "bool") return (
      <div key={k} className="flex items-center gap-3"><Switch label={label} on={!!v} onChange={(x) => set(k, x)} /><span className="text-sm font-medium">{label}</span></div>
    )
    const reset = o.changed && !(k in edit) && (
      <button type="button" className="ml-auto flex items-center gap-1 text-xs font-normal text-muted-foreground hover:text-foreground" onClick={() => save({ [k]: null })}>
        <Undo2 className="size-3" /> {t("Back to default", "Zurück zum Standard")}
      </button>
    )
    return (
      <div key={k} className="grid content-start gap-2">
        <Label htmlFor={k} className="flex">{label}{reset}</Label>
        {o.kind.startsWith("choice:") ? (
          <Select value={String(v)} onValueChange={(x) => set(k, x)}>
            <SelectTrigger id={k} className="w-full"><SelectValue /></SelectTrigger>
            <SelectContent>{o.kind.slice(7).split(",").map((c) => <SelectItem key={c} value={c}>{c === "opus" ? t("Opus (best quality)", "Opus (beste Qualität)") : t("AAC (plays everywhere)", "AAC (läuft überall)")}</SelectItem>)}</SelectContent>
          </Select>
        ) : (
          <Input id={k} type={o.kind === "secret" ? "password" : o.kind === "int" ? "number" : "text"} autoComplete={o.kind === "secret" ? "new-password" : "off"} spellCheck={false}
            value={Array.isArray(v) ? v.join(", ") : String(v ?? "")}
            placeholder={o.kind === "secret" ? (o.set ? t("Set. Type to replace it", "Gesetzt. Zum Ersetzen tippen") : t("Not set", "Nicht gesetzt")) : hint}
            onChange={(e) => o.kind === "secret" && !e.target.value ? setEdit(({ [k]: _, ...rest }) => rest) : set(k, e.target.value)} />
        )}
      </div>
    )
  }

  const changed = Object.keys(edit).length
  return (
    <>
      <PageHeader title={t("Settings", "Einstellungen")} sub={t("Changes take effect at once.", "Änderungen gelten sofort.")} />
      {!data ? <Skeleton className="h-96 rounded-xl" /> : (
        <form className="grid gap-6" onSubmit={(e) => { e.preventDefault(); if (changed) save(edit) }}>
          {Object.keys(GROUP).filter((g) => data[g]).map((g) => (
            <Card key={g}>
              <CardHeader><CardTitle>{GROUP[g][0]}</CardTitle>{GROUP[g][1] && <CardDescription>{GROUP[g][1]}</CardDescription>}</CardHeader>
              <CardContent className="grid gap-5 sm:grid-cols-2">
                {Object.entries(data[g]).map(([k, o]) => field(k, o))}
                {g === "downloads" && <><YtDlp /><LegalNotice accepted={agree} onAccept={switchesOn ? setAgree : undefined} /></>}
              </CardContent>
            </Card>
          ))}
          {changed > 0 && (
            <div className="sticky bottom-4 z-10 flex items-center justify-end gap-3 rounded-xl border bg-card p-3 shadow-lg">
              <span className="mr-auto pl-2 text-sm text-muted-foreground">{switchesOn && !agree ? t("Confirm the legal notice first", "Bestätige zuerst den rechtlichen Hinweis") : t("Not saved yet", "Noch nicht gespeichert")}</span>
              <Button type="button" variant="ghost" onClick={() => setEdit({})}>{t("Discard", "Verwerfen")}</Button>
              <Button type="submit" disabled={saving || (switchesOn && !agree)}>{saving && <Loader2 className="animate-spin" />} {t("Save", "Speichern")}</Button>
            </div>
          )}
        </form>
      )}
    </>
  )
}
