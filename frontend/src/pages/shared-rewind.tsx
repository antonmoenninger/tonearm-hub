import { Loader2, Play } from "lucide-react"
import { motion } from "motion/react"
import { useEffect, useState } from "react"
import { useParams } from "react-router-dom"

import { Logo } from "@/components/app-shell"
import { Button } from "@/components/ui/button"
import { api, type Rewind } from "@/lib/api"
import { t } from "@/lib/i18n"
import { RewindStory } from "@/rewind/story"
import { THEMES } from "@/rewind/themes"

function RewindHero({ year, children, sub }: { year: number; children?: React.ReactNode; sub: string }) {
  const t = THEMES[0]
  return (
    <div className="relative isolate overflow-hidden rounded-3xl p-7 text-white sm:p-10" style={{ background: t.bg }}>
      <motion.div className="absolute -right-24 -top-32 -z-10 size-96 rounded-full blur-3xl" style={{ background: t.glow[0] }}
        animate={{ x: [0, -30, 0], y: [0, 20, 0] }} transition={{ duration: 9, repeat: Infinity, ease: "easeInOut" }} />
      <motion.div className="absolute -bottom-40 left-1/4 -z-10 size-96 rounded-full opacity-70 blur-3xl" style={{ background: t.glow[1] }}
        animate={{ x: [0, 40, 0] }} transition={{ duration: 12, repeat: Infinity, ease: "easeInOut" }} />
      <motion.h2 key={year} initial={{ opacity: 0, y: 16 }} animate={{ opacity: 1, y: 0 }}
        className="text-6xl font-black leading-[0.9] tracking-[-0.05em] sm:text-8xl">Rewind<br />{year}</motion.h2>
      <p className="mt-4 max-w-md text-white/85">{sub}</p>
      <div className="mt-6 flex flex-wrap items-center gap-3">{children}</div>
    </div>
  )
}

/** Public, read-only Rewind behind a share link (no login, no music). */
export default function SharedRewindPage() {
  const { token = "" } = useParams()
  const [data, setData] = useState<Rewind | null>(null)
  const [error, setError] = useState("")
  const [open, setOpen] = useState(false)

  useEffect(() => {
    api<Rewind>(`/api/public/rewind/${encodeURIComponent(token)}`).then(setData).catch((e) => setError(e.message))
  }, [token])

  const cover = (id?: string | null, size = 300) =>
    id ? `/api/public/cover/${encodeURIComponent(token)}?id=${encodeURIComponent(id)}&size=${size}` : ""

  return (
    <div className="mx-auto grid min-h-dvh max-w-3xl content-center gap-6 p-4">
      <div className="flex items-center gap-2.5 font-display text-lg font-bold"><Logo /> Rewind</div>
      {error ? (
        <p className="text-muted-foreground">{error}</p>
      ) : !data ? (
        <Loader2 className="animate-spin text-muted-foreground" />
      ) : (
        <RewindHero year={data.year} sub={t(`${data.user} shares the music year ${data.year} with you.`, `${data.user} teilt das Musikjahr ${data.year} mit dir.`)}>
          <Button size="lg" onClick={() => setOpen(true)} className="rounded-full bg-white px-6 text-black hover:bg-white/90">
            <Play className="fill-current" /> {t("Watch", "Ansehen")}
          </Button>
        </RewindHero>
      )}
      {open && data && (
        <RewindStory data={data} user={data.user || ""} cover={cover} getShareUrl={async () => location.href} onClose={() => setOpen(false)} />
      )}
    </div>
  )
}
