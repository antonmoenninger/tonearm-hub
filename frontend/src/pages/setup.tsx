import { Check, CircleAlert, Download, Loader2 } from "lucide-react"
import { useEffect, useState, type FormEvent, type ReactNode } from "react"
import { useNavigate } from "react-router-dom"

import { Logo } from "@/components/app-shell"
import { LegalNotice } from "@/components/legal"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { api, post, type ServerStatus } from "@/lib/api"
import { t } from "@/lib/i18n"

interface Folder { libraries: { id: number; name: string }[]; folder_ok: boolean; path: string; nd_library_id: number; nd_download_prefix: string }
interface PluginState { state: "ok" | "off" | "missing" | "failed"; folder?: string; why?: string }

const Problem = ({ children }: { children: ReactNode }) => (
  <div role="alert" className="flex gap-2 rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-sm"><CircleAlert className="mt-0.5 size-4 shrink-0 text-destructive" /><div className="grid min-w-0 gap-2">{children}</div></div>
)
const Good = ({ children }: { children: ReactNode }) => (
  <div className="flex gap-2 rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 text-sm"><Check className="mt-0.5 size-4 shrink-0 text-emerald-500" /><div>{children}</div></div>
)
const Code = ({ children }: { children: ReactNode }) => <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[0.85em] break-all">{children}</code>

function Field({ id, label, hint, ...p }: { id: string; label: string; hint?: ReactNode } & React.ComponentProps<typeof Input>) {
  return (
    <div className="grid gap-2">
      <Label htmlFor={id}>{label}</Label>
      <Input id={id} spellCheck={false} required {...p} />
      {hint && <p className="text-sm text-muted-foreground">{hint}</p>}
    </div>
  )
}

/** Installs and configures the Navidrome plugin; also opened later, from the status page. */
function PluginStep({ user, password, onDone, done }: { user: string; password: string; onDone: () => void; done: string }) {
  const [cred, setCred] = useState({ user, password })
  const [url, setUrl] = useState("http://musichub:8095")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [res, setRes] = useState<PluginState | null>(null)
  const [seen, setSeen] = useState(false)

  // the plugin calls within a minute or so: say so when it has
  useEffect(() => {
    if (res?.state !== "ok" || seen) return
    const i = setInterval(() => {
      api<ServerStatus>("/api/admin/status").then((s) => setSeen(s.services.some((x) => x.id === "plugin" && x.state === "ok"))).catch(() => {})
    }, 5000)
    return () => clearInterval(i)
  }, [res, seen])

  const run = async (e: FormEvent) => {
    e.preventDefault()
    setBusy(true)
    setError("")
    setRes(null)
    try {
      setRes(await post<PluginState>("/api/setup/plugin", { username: cred.user, password: cred.password, hub_url: url }))
    } catch (x) {
      setError((x as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <form className="grid gap-4" onSubmit={run}>
      {!password && (<>
        <Field id="pu" label={t("Navidrome admin", "Navidrome-Admin")} autoComplete="username" value={cred.user} onChange={(e) => setCred({ ...cred, user: e.target.value })} />
        <Field id="pp" label={t("Password", "Passwort")} type="password" autoComplete="current-password" value={cred.password} onChange={(e) => setCred({ ...cred, password: e.target.value })} />
      </>)}
      <Field id="hub" label={t("Address of Music Hub, as Navidrome reaches it", "Adresse von Music Hub, wie Navidrome sie erreicht")} value={url} onChange={(e) => setUrl(e.target.value)}
        hint={t("With both in one Docker network, this is right as it is. Otherwise the local address, like http://192.168.1.10:8095.", "Sind beide in einem Docker-Netz, passt das so. Sonst die lokale Adresse, etwa http://192.168.1.10:8095.")} />
      {error && <Problem>{error}</Problem>}
      {res?.state === "off" && <Problem>
        <span>{t("Plugins are switched off in Navidrome. Add this to Navidrome's environment, restart it, and try again:", "In Navidrome sind Plugins ausgeschaltet. Trage das in Navidromes Umgebung ein, starte es neu und versuche es noch einmal:")}</span><Code>ND_PLUGINS_ENABLED=true</Code></Problem>}
      {res?.state === "missing" && <Problem>
        <span>{t("Navidrome does not have the plugin yet. Download it, put it into the folder “plugins” in Navidrome's data folder, and try again.", "Navidrome hat das Plugin noch nicht. Lade es herunter, lege es in den Ordner „plugins“ in Navidromes Datenordner und versuche es noch einmal.")}</span>
        <Button type="button" size="sm" variant="secondary" className="w-fit" asChild><a href="/api/setup/musichub.ndp" download><Download /> musichub.ndp</a></Button>
        <span className="text-muted-foreground">{t("Music Hub does this itself when that folder is mounted into it as", "Music Hub macht das selbst, wenn dieser Ordner bei ihm eingebunden ist als")} <Code>/plugins</Code></span></Problem>}
      {res?.state === "failed" && <Problem>{t("Navidrome could not start the plugin:", "Navidrome konnte das Plugin nicht starten:")} {res.why}</Problem>}
      {res?.state === "ok" && <Good>{seen ? t("The plugin works and has called Music Hub.", "Das Plugin läuft und hat sich bei Music Hub gemeldet.")
        : t("Installed and switched on. Waiting for its first call (up to two minutes). You can go on meanwhile; the status page shows it too.", "Installiert und eingeschaltet. Warte auf die erste Meldung (bis zu zwei Minuten). Du kannst schon weitermachen, die Statusseite zeigt es auch.")}</Good>}
      <div className="flex flex-wrap gap-3">
        {res?.state === "ok" ? <Button type="button" size="lg" onClick={onDone}>{done}</Button>
          : <><Button type="submit" size="lg" disabled={busy}>{busy && <Loader2 className="animate-spin" />} {res || error ? t("Try again", "Noch einmal") : t("Install the plugin", "Plugin installieren")}</Button>
            <Button type="button" size="lg" variant="ghost" onClick={onDone}>{t("Later", "Später")}</Button></>}
      </div>
    </form>
  )
}

function Frame({ title, sub, step, children }: { title: string; sub: string; step?: number; children: ReactNode }) {
  return (
    <div className="grid min-h-dvh place-items-center p-4">
      <Card className="w-full max-w-lg">
        <CardHeader>
          <div className="mb-3 flex items-center gap-3"><Logo className="size-9" /><span className="font-display text-lg font-bold">Music Hub</span>
            {step !== undefined && <span className="ml-auto text-sm text-muted-foreground">{t("Step", "Schritt")} {step} / 4</span>}</div>
          <CardTitle className="text-2xl">{title}</CardTitle>
          <CardDescription>{sub}</CardDescription>
        </CardHeader>
        <CardContent>{children}</CardContent>
      </Card>
    </div>
  )
}

export function PluginPage() {
  const go = useNavigate()
  return (
    <Frame title={t("Navidrome plugin", "Navidrome-Plugin")} sub={t("Sends plays to Music Hub and scans new downloads. Your password is used once and not kept.", "Meldet Wiedergaben an Music Hub und scannt neue Downloads. Dein Passwort wird einmal benutzt und nicht gespeichert.")}>
      <PluginStep user="" password="" onDone={() => go("/status")} done={t("Done", "Fertig")} />
    </Frame>
  )
}

export default function SetupPage({ ndUrl, onDone }: { ndUrl: string; onDone: () => void }) {
  const [step, setStep] = useState(1)
  const [url, setUrl] = useState(ndUrl)
  const [user, setUser] = useState("")
  const [password, setPassword] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [folder, setFolder] = useState<Folder | null>(null)
  const [legal, setLegal] = useState(false)

  const act = (f: () => Promise<void>) => async (e?: FormEvent) => {
    e?.preventDefault()
    setBusy(true)
    setError("")
    try {
      await f()
    } catch (x) {
      setError((x as Error).message)
    } finally {
      setBusy(false)
    }
  }
  const look = async () => setFolder(await api<Folder>("/api/setup/folder"))
  const save = (body: object) => api("/api/admin/settings", { method: "PUT", body: JSON.stringify(body) })
  const next = (label: string) => <Button type="submit" size="lg" disabled={busy}>{busy && <Loader2 className="animate-spin" />} {label}</Button>

  if (step === 1) return (
    <Frame step={1} title={t("Connect Navidrome", "Navidrome verbinden")}
      sub={t("Music Hub makes a normal account of its own there. Your admin password is used for this setup and not kept.", "Music Hub legt sich dort ein eigenes, normales Konto an. Dein Admin-Passwort wird nur für diese Einrichtung benutzt und nicht gespeichert.")}>
      <form className="grid gap-4" onSubmit={act(async () => {
        await post("/api/setup", { nd_url: url, username: user.trim(), password })
        setStep(2)
        await look()
      })}>
        <Field id="url" label={t("Address of Navidrome", "Adresse von Navidrome")} value={url} onChange={(e) => setUrl(e.target.value)}
          hint={t("In Docker the name of its container, otherwise something like http://192.168.1.10:4533.", "In Docker der Name des Containers, sonst etwa http://192.168.1.10:4533.")} />
        <Field id="u" label={t("Navidrome admin", "Navidrome-Admin")} autoComplete="username" value={user} onChange={(e) => setUser(e.target.value)} />
        <Field id="p" label={t("Password", "Passwort")} type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} />
        {error && <Problem>{error}</Problem>}
        {next(t("Connect", "Verbinden"))}
      </form>
    </Frame>
  )
  if (step === 2) return (
    <Frame step={2} title={t("Folder for new music", "Ordner für neue Musik")} sub={t("It has to be inside one of Navidrome's music folders, or new songs never show up.", "Er muss in einem von Navidromes Musikordnern liegen, sonst tauchen neue Songs nie auf.")}>
      {!folder ? (error ? <div className="grid gap-4"><Problem>{error}</Problem><Button onClick={() => act(look)()}>{t("Try again", "Noch einmal")}</Button></div> : <Loader2 className="animate-spin text-muted-foreground" />) : (
        <form className="grid gap-4" onSubmit={act(async () => {
          await save({ nd_library_id: folder.nd_library_id, nd_download_prefix: folder.nd_download_prefix })
          setStep(3)
        })}>
          {folder.folder_ok ? <Good>{t("Music Hub can write into its download folder.", "Music Hub kann in seinen Download-Ordner schreiben.")}</Good>
            : <Problem><span>{t("Music Hub cannot write into", "Music Hub kann nicht schreiben in")} <Code>{folder.path}</Code>. {t("Check that the folder is mounted and belongs to user 1000. Downloads do not work until then.", "Prüfe, ob der Ordner eingebunden ist und Benutzer 1000 gehört. Bis dahin gehen keine Downloads.")}</span>
              <Button type="button" size="sm" variant="secondary" className="w-fit" onClick={() => act(look)()}>{t("Check again", "Noch einmal prüfen")}</Button></Problem>}
          <div className="grid gap-2">
            <Label htmlFor="lib">{t("Navidrome library", "Navidrome-Bibliothek")}</Label>
            <Select value={String(folder.nd_library_id)} onValueChange={(v) => setFolder({ ...folder, nd_library_id: Number(v) })}>
              <SelectTrigger id="lib" className="w-full"><SelectValue /></SelectTrigger>
              <SelectContent>{folder.libraries.map((l) => <SelectItem key={l.id} value={String(l.id)}>{l.name}</SelectItem>)}</SelectContent>
            </Select>
          </div>
          <Field id="prefix" label={t("Name of the download folder inside it", "Name des Download-Ordners darin")} value={folder.nd_download_prefix} onChange={(e) => setFolder({ ...folder, nd_download_prefix: e.target.value })}
            hint={t("If Navidrome sees it as /music/downloads, this is “downloads”.", "Wenn Navidrome ihn als /music/downloads sieht, ist das „downloads“.")} />
          {error && <Problem>{error}</Problem>}
          {next(t("Next", "Weiter"))}
        </form>
      )}
    </Frame>
  )
  if (step === 3) return (
    <Frame step={3} title={t("Navidrome plugin", "Navidrome-Plugin")} sub={t("It tells Music Hub what is played, for statistics and Rewind, and scans new downloads.", "Es meldet Music Hub, was gehört wird, für Statistik und Rewind, und scannt neue Downloads.")}>
      <PluginStep user={user.trim()} password={password} onDone={() => setStep(4)} done={t("Next", "Weiter")} />
    </Frame>
  )
  return (
    <Frame step={4} title={t("Downloads", "Downloads")} sub={t("They are off, and everything else works without them. You can change this later in the settings.", "Sie sind aus, und alles andere geht auch ohne. Du kannst das später in den Einstellungen ändern.")}>
      <form className="grid gap-4" onSubmit={act(async () => {
        await post("/api/admin/legal")
        await save({ download_sources: ["ytdlp"] })
        onDone()
      })}>
        <LegalNotice accepted={legal} onAccept={setLegal} />
        {error && <Problem>{error}</Problem>}
        <div className="flex flex-wrap gap-3">
          <Button type="button" size="lg" onClick={onDone}>{t("Finish without downloads", "Fertig, ohne Downloads")}</Button>
          <Button type="submit" size="lg" variant="outline" disabled={!legal || busy}>{t("Switch on yt-dlp", "yt-dlp einschalten")}</Button>
        </div>
      </form>
    </Frame>
  )
}
