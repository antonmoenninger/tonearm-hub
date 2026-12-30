/** The page speaks German to German browsers and English to everyone else. */
export const german = (navigator.language || "en").toLowerCase().startsWith("de")
export const locale = german ? "de-DE" : undefined
export const t = (en: string, de: string) => (german ? de : en)
