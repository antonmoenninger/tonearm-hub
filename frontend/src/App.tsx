import { useCallback, useEffect, useState } from "react"
import { Navigate, Route, Routes } from "react-router-dom"

import { AppShell } from "@/components/app-shell"
import { Toaster } from "@/components/ui/sonner"
import { TooltipProvider } from "@/components/ui/tooltip"
import { api, setUnauthorizedHandler, type Me } from "@/lib/api"
import AccountsPage from "@/pages/accounts"
import LoginPage from "@/pages/login"
import DownloadsPage from "@/pages/downloads"
import MemberPage from "@/pages/member"
import SettingsPage from "@/pages/settings"
import SharedPlaylistPage from "@/pages/shared-playlist"
import SharedRewindPage from "@/pages/shared-rewind"
import StatusPage from "@/pages/status"

export default function App() {
  const [me, setMe] = useState<Me | null | undefined>(undefined)

  const load = useCallback(() => {
    api<Me>("/api/me").then(setMe).catch(() => setMe(null))
  }, [])

  useEffect(() => {
    setUnauthorizedHandler(() => setMe(null))
    load()
  }, [load])

  return (
    <TooltipProvider delayDuration={300}>
      <Routes>
        {/* public share links work without an account */}
        <Route path="/r/:token" element={<SharedRewindPage />} />
        <Route path="/p/:token" element={<SharedPlaylistPage />} />
        <Route
          path="*"
          element={
            me === undefined ? null : me === null ? (
              <LoginPage onLogin={load} />
            ) : (
              <AppShell me={me} onLogout={() => setMe(null)}>
                {me.admin ? (
                  <Routes>
                    <Route path="/status" element={<StatusPage />} />
                    <Route path="/downloads" element={<DownloadsPage />} />
                    <Route path="/settings" element={<SettingsPage />} />
                    <Route path="/accounts" element={<AccountsPage />} />
                    <Route path="*" element={<Navigate to="/status" replace />} />
                  </Routes>
                ) : (
                  <MemberPage />
                )}
              </AppShell>
            )
          }
        />
      </Routes>
      <Toaster position="bottom-center" richColors />
    </TooltipProvider>
  )
}
