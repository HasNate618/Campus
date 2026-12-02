import { useEffect, useState } from 'react'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { api } from '@/api/client'
import { AppShell } from './components/shell/AppShell'
import { LoginScreen } from '@/components/LoginScreen'
import { ChatTabPage } from './pages/ChatTabPage'
import { TodayPage } from './pages/TodayPage'
import { CalendarPage } from './pages/CalendarPage'
import { SchedulePage } from './pages/SchedulePage'
import { GradesPage } from './pages/GradesPage'
import { SyncPage } from './pages/SyncPage'
import { MorePage } from './pages/MorePage'
import { SettingsPage } from './settings/SettingsPage'
import { CoursesPage } from './pages/CoursesPage'
import { CourseHubPage, CourseLayout } from './pages/CourseHubPage'
import { CourseNestedRoutes } from './pages/CourseKeeper'

export default function App() {
  // Boot-time auth check: /api/auth/me reports authenticated=True in open
  // (demo) mode, so the login screen only appears when the server actually
  // requires a password.
  const [authed, setAuthed] = useState<boolean | null>(null)
  // /api/health carries the two capability flags the UI needs before it can
  // render honestly: demo mode (banner) and whether an LLM endpoint is set
  // (chat panel). A failed probe leaves both at their safe defaults.
  const [demo, setDemo] = useState(false)
  const [chatReady, setChatReady] = useState(true)

  useEffect(() => {
    api.auth
      .me()
      .then(({ authenticated }) => setAuthed(authenticated))
      .catch(() => setAuthed(true)) // API unreachable — render and let pages surface errors
    api.health()
      .then((h) => {
        setDemo(Boolean(h.demo))
        setChatReady(h.chat_ready !== false)
      })
      .catch(() => {
        /* keep the quiet defaults: no banner, chat stays available */
      })
  }, [])

  if (authed === null) return null // one fast fetch — no flash of the login form
  if (!authed) return <LoginScreen onAuthed={() => setAuthed(true)} />

  const logout = async () => {
    try {
      await api.auth.logout()
    } finally {
      setAuthed(false) // back to the login screen regardless of API state
    }
  }

  return (
    <BrowserRouter>
      <Routes>
        <Route
          path="/"
          element={
            <AppShell onLogout={logout} demo={demo} chatReady={chatReady} />
          }
        >
          <Route index element={<TodayPage />} />
          <Route path="settings" element={<SettingsPage onLogout={logout} />} />
          <Route path="today" element={<Navigate to="/" replace />} />
          <Route path="chat" element={<ChatTabPage />} />
          <Route path="calendar" element={<CalendarPage />} />
          <Route path="schedule" element={<SchedulePage />} />
          <Route path="grades" element={<GradesPage />} />
          <Route path="sync" element={<SyncPage />} />
          <Route path="more" element={<MorePage />} />
          <Route path="digest" element={<Navigate to="/today" replace />} />
          <Route path="courses" element={<CoursesPage />} />
          <Route path="courses/:courseId" element={<CourseLayout />}>
            <Route index element={<CourseHubPage />} />
            {CourseNestedRoutes}
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
    </BrowserRouter>
  )
}
