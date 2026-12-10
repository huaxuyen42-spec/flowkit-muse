import { useEffect, useState, type ReactNode } from 'react'
import { fetchAPI } from '../api/client'
import { parseUiConfigStrict, UiConfigContext, type RawUiConfig, type UiConfig } from './uiConfigContext'

type LoadState =
  | { status: 'loading' }
  | { status: 'ready'; config: UiConfig }
  | { status: 'error'; message: string }

/**
 * Loads `/api/production/ui-config` before mounting the app shell.
 * Never falls back to all 5 modes on loading or error so a MUSE-only build
 * cannot flash or expose disabled modes when the backend is unavailable.
 */
export function UiConfigProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<LoadState>({ status: 'loading' })
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let active = true
    fetchAPI<RawUiConfig>('/api/production/ui-config')
      .then(value => {
        if (!active) return
        const parsed = parseUiConfigStrict(value)
        if (!parsed) {
          setState({ status: 'error', message: 'Phản hồi cấu hình chế độ hiển thị từ Agent không hợp lệ.' })
          return
        }
        setState({ status: 'ready', config: parsed })
      })
      .catch(() => {
        if (active) setState({ status: 'error', message: 'Không tải được cấu hình chế độ hiển thị từ Agent (/api/production/ui-config).' })
      })
    return () => { active = false }
  }, [attempt])

  if (state.status === 'loading') {
    return (
      <div className="flex h-screen items-center justify-center p-6 text-sm" style={{ background: 'var(--bg)', color: 'var(--muted)' }} role="status">
        Đang tải cấu hình giao diện…
      </div>
    )
  }

  if (state.status === 'error') {
    return (
      <div className="flex h-screen flex-col items-center justify-center gap-3 p-6 text-center" style={{ background: 'var(--bg)', color: 'var(--text)' }} role="alert">
        <p className="text-sm font-semibold">Không mở được giao diện do chưa đọc được cấu hình chế độ hiển thị</p>
        <p className="max-w-md text-xs" style={{ color: 'var(--muted)' }}>{state.message}</p>
        <button
          type="button"
          className="rounded border px-3 py-1.5 text-xs"
          style={{ background: 'var(--card)', borderColor: 'var(--border)', color: 'var(--text)' }}
          onClick={() => { setState({ status: 'loading' }); setAttempt(n => n + 1) }}
        >
          Thử lại
        </button>
      </div>
    )
  }

  return (
    <UiConfigContext.Provider value={state.config}>
      {children}
    </UiConfigContext.Provider>
  )
}
