import { useEffect, useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { fetchAPI } from '../api/client'

type LabStatus = { state: 'offline' | 'starting' | 'ready' | 'failed'; message: string; can_start: boolean }
const headers = { 'X-FlowKit-UI': 'hybrid-lab' }

export function HybridLabControl({ onReady }: { onReady: () => void }) {
  const [lab, setLab] = useState<LabStatus | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const submitting = useRef(false)
  const ready = lab?.state === 'ready'
  useEffect(() => { if (ready) onReady() }, [ready, onReady])
  useEffect(() => {
    let current = true
    let timer: ReturnType<typeof setTimeout>
    async function poll() {
      try {
        const next = await fetchAPI<LabStatus>('/api/production/vids/lab', { headers })
        if (current) { setLab(next); setError('') }
      } catch {
        if (current) setError('Không đọc được trạng thái LAB. Kiểm tra kết nối FlowKit; không tự gửi lại lệnh khởi động.')
      } finally {
        if (current) timer = setTimeout(poll, 3000)
      }
    }
    void poll()
    return () => { current = false; clearTimeout(timer) }
  }, [])

  async function start() {
    if (submitting.current || !lab?.can_start || error) return
    submitting.current = true
    setBusy(true); setError('')
    setLab({ state: 'starting', message: 'Đang khởi động...', can_start: false })
    try {
      setLab(await fetchAPI<LabStatus>('/api/production/vids/lab/start', { method: 'POST', headers }))
    } catch {
      setError('Chưa xác định kết quả khởi động. Đang đọc lại trạng thái LAB; không bấm gửi lại ngay.')
    } finally { submitting.current = false; setBusy(false) }
  }

  return <section className="production-card">
    <div className="production-heading"><h2>Google Vids LAB</h2>
      {ready ? <a href="http://127.0.0.1:8088/" target="_blank" rel="noopener noreferrer">Mở trang quản lý LAB</a>
        : <Button type="button" variant="outline" disabled={busy || !lab?.can_start || !!error} onClick={() => void start()}>
          {busy || lab?.state === 'starting' ? 'Đang khởi động...' : 'Khởi động LAB'}
        </Button>}
    </div>
    <p role="status" aria-live="polite">{lab?.message || 'Đang kiểm tra LAB...'}</p>
    {error && <p role="alert" className="production-error">{error}</p>}
    {lab?.state === 'failed' && <p className="production-error">Chỉ thử lại khi không còn launcher cũ đang chạy.</p>}
  </section>
}
