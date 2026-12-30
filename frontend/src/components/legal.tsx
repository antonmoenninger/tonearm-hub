import { Scale } from "lucide-react"

import { t } from "@/lib/i18n"

/** Shown wherever downloads can be switched on. The server asks for the confirmation too. */
export function LegalNotice({ accepted, onAccept }: { accepted: boolean; onAccept?: (yes: boolean) => void }) {
  return (
    <div className="grid gap-3 rounded-xl border border-amber-500/50 bg-amber-500/10 p-4 text-sm sm:col-span-2">
      <div className="flex items-center gap-2 font-semibold"><Scale className="size-4 shrink-0" /> {t("Downloading music can be illegal where you live", "Musik herunterzuladen kann bei dir verboten sein")}</div>
      <p>{t("Whether you may download a song depends on the law of your country and on the song. Downloading copyrighted music without permission is illegal in many countries, and it can break the terms of YouTube, Spotify, Deezer and others.",
        "Ob du einen Song herunterladen darfst, hängt vom Gesetz deines Landes und vom Song ab. Urheberrechtlich geschützte Musik ohne Erlaubnis herunterzuladen ist in vielen Ländern verboten und kann gegen die Bedingungen von YouTube, Spotify, Deezer und anderen verstoßen.")}</p>
      <p>{t("Only download what you have the right to: your own music, freely licensed music, or music whose rights holder allows it. You are responsible for what this server downloads, also for the other people who use it. This is not legal advice.",
        "Lade nur herunter, wozu du das Recht hast: eigene Musik, frei lizenzierte Musik oder Musik, deren Rechteinhaber es erlaubt. Du bist verantwortlich für das, was dieser Server herunterlädt, auch für die anderen, die ihn benutzen. Das ist keine Rechtsberatung.")}</p>
      {onAccept && (
        <label className="flex cursor-pointer items-start gap-3 font-medium">
          <input type="checkbox" className="mt-0.5 size-4 accent-current" checked={accepted} onChange={(e) => onAccept(e.target.checked)} />
          {t("I have read this, I checked the rules that apply to me, and I take responsibility.", "Ich habe das gelesen, kenne die Regeln, die für mich gelten, und übernehme die Verantwortung.")}
        </label>
      )}
    </div>
  )
}
