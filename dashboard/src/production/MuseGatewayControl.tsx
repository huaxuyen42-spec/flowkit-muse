import { useEffect, useState } from 'react'
import { Button } from '../components/ui/button'
import { museAPI, type MuseGatewayState } from './museApi'
import './museReview.css'

/** Local muse2api gateway: one status line and one button.
 * Tab 1 shows both directions; Tab 3 only offers "Khởi động Muse" while it is
 * off (that tab is where clips are started, so it must not stop the gateway).
 * start/stop on the backend already wait for /healthz or the closed port, so the
 * button is released when the call returns — no polling to get stuck in. */
export function MuseGatewayControl({ canStop = true, onStarted }: {
  canStop?: boolean; onStarted?: () => void
}) {
  const [state, setState] = useState<MuseGatewayState | null>(null)
  const [busy, setBusy] = useState(false)
  const [pending, setPending] = useState<'start' | 'stop' | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    let alive = true
    museAPI.gateway().then(value => { if (alive) { setState(value); setError('') } })
      .catch(() => { if (alive) setError('Chưa đọc được trạng thái gateway Muse.') })
    return () => { alive = false }
  }, [])

  async function act(kind: 'start' | 'stop', work: () => Promise<MuseGatewayState>) {
    setBusy(true); setPending(kind); setError('')
    try {
      const next = await work()
      setState(next)
      if (next.running) onStarted?.()
    } catch (cause) {
      setError(cause instanceof Error && cause.message ? cause.message : 'Thao tác gateway thất bại.')
      // The call can fail after the kill did land: show what is true now, not the old line.
      museAPI.gateway().then(setState).catch(() => {})
    } finally {
      setBusy(false); setPending(null)
    }
  }

  const name = state?.state
  const tone = { stopped: 'đang tắt', starting: 'đang khởi động', running: 'đang chạy', foreign: 'cổng bị chiếm' }[name || ''] || 'chưa rõ'
  const label = pending === 'start' ? 'đang khởi động…' : pending === 'stop' ? 'đang tắt…' : tone
  return <div className="muse-gateway" aria-live="polite">
    <div>
      <strong>Gateway Muse: {label}</strong>
      {state?.running && state.pid ? <small> · PID {state.pid}</small> : null}
      {state?.detail && <small> · {state.detail}</small>}
    </div>
    <div className="production-actions">
      {state?.running
        ? canStop && <Button size="xs" variant="outline" disabled={busy || !!state.open_tasks}
            title={state.open_tasks ? 'Còn clip Muse đang chạy' : undefined}
            onClick={() => void act('stop', museAPI.stopGateway)}>Tắt Muse</Button>
        : <Button size="xs" disabled={busy || name === 'starting' || name === 'foreign'}
            onClick={() => void act('start', museAPI.startGateway)}>Khởi động Muse</Button>}
    </div>
    {state?.running && canStop && !!state.open_tasks && <small>Còn {state.open_tasks} việc Muse đang chạy: đợi xong mới tắt được.</small>}
    {error && <p role="alert" className="production-error">{error}</p>}
  </div>
}
