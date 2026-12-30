import { german, locale } from "./i18n"

export const fmt = (n: number | undefined | null) => Number(n || 0).toLocaleString(locale)

export const mmss = (s?: number) => `${Math.floor((s || 0) / 60)}:${String(Math.floor((s || 0) % 60)).padStart(2, "0")}`

export const MONTHS = german
  ? ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]
  : ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
export const MONTHS_SHORT = ["J", "F", "M", "A", "M", "J", "J", "A", "S", "O", "N", "D"]

export const dateOf = (ts: number) => new Date(ts * 1000).toLocaleDateString(locale, { day: "numeric", month: "long" })
export const dayOf = (iso: string) =>
  new Date(iso + "T12:00:00").toLocaleDateString(locale, { weekday: "long", day: "numeric", month: "long" })
