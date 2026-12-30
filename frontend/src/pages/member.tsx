import { PageHeader } from "@/components/app-shell"
import { t } from "@/lib/i18n"

/** Signed in without admin rights: there is nothing to set here, the music is in the app. */
export default function MemberPage() {
  return (
    <PageHeader title={t("You are signed in", "Du bist angemeldet")}
      sub={t("This page holds the server's settings, which only admins can change. Your music, search, statistics and Rewind are in the Tonearm app: sign in there with this address and the same account.",
        "Hier stehen die Einstellungen des Servers, die nur Admins ändern können. Musik, Suche, Statistik und Rewind sind in der Tonearm-App: melde dich dort mit dieser Adresse und demselben Konto an.")} />
  )
}
