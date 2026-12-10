import { useEffect, useRef, useState } from 'react'
import { fetchAPI } from '../api/client'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '../components/ui/dialog'

type Run = { receipt?: { management_complete?: boolean; deleted_video_jobs: number; residual_files: { reason: string }[] }; error?: string }

export function PhasedVideoDelete({ batchId, disabled, canStart, onBusy, onDeleted }: {
  batchId: string; disabled: boolean; canStart: () => boolean; onBusy: (busy: boolean) => void; onDeleted: () => void
}) {
  const storage = `production.phased-video-delete.${batchId}`
  const base = `/api/production/input-batches/${batchId}/phased/videos/delete`
  const [confirm, setConfirm] = useState(false)
  const [key, setKey] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const lock = useRef(false)
  const callbacks = useRef({ onBusy, onDeleted })
  callbacks.current = { onBusy, onDeleted }

  function accept(run: Run) {
    if (run.receipt?.management_complete) {
      localStorage.removeItem(storage)
      setKey(null); callbacks.current.onBusy(false); setConfirm(false)
      setNotice(`Đã xóa ${run.receipt.deleted_video_jobs} Job video.`)
      setError(run.receipt.residual_files.length
        ? `File còn giữ lại để bảo vệ dữ liệu: ${[...new Set(run.receipt.residual_files.map(file => file.reason))].join(', ')}` : '')
      callbacks.current.onDeleted()
    } else setError(run.error || 'Chưa xác nhận hoàn tất. Tiếp tục cùng thao tác; không tạo lượt xóa mới.')
  }

  useEffect(() => {
    try {
      const saved = localStorage.getItem(storage)
      if (saved) { setKey(saved); callbacks.current.onBusy(true) }
    } catch { setError('Không đọc được biên lai cục bộ; chưa thể xác nhận thao tác xóa.') }
  }, [storage])

  useEffect(() => {
    if (!key) return
    let alive = true
    const load = async () => {
      try {
        const run = await fetchAPI<Run>(`${base}/${key}`)
        if (alive) accept(run)
      } catch { if (alive) setError('Chưa đọc được biên lai. Chưa xác nhận xóa thành công; có thể tiếp tục cùng thao tác.') }
    }
    void load()
    const timer = window.setInterval(() => void load(), 4000)
    return () => { alive = false; window.clearInterval(timer) }
  }, [base, key])

  async function submit() {
    if (lock.current || (!key && !canStart())) return
    lock.current = true; setBusy(true); setError('')
    try {
      const id = key || crypto.randomUUID()
      // Persist before POST; ambiguous results never become fresh deletion.
      localStorage.setItem(storage, id)
      setKey(id); callbacks.current.onBusy(true)
      accept(await fetchAPI<Run>(base, { method: 'POST', headers: { 'Idempotency-Key': id } }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Chưa xác nhận được kết quả xóa. Kiểm tra biên lai; không tạo lượt xóa mới.')
    } finally { lock.current = false; setBusy(false) }
  }

  return <>
    <Button variant="outline" disabled={busy || (!key && disabled)} onClick={() => key ? void submit() : setConfirm(true)}>
      {busy ? 'Đang xóa video…' : key ? 'Tiếp tục thao tác xóa video' : 'Xóa toàn bộ Job video'}
    </Button>
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error}</p>}
    <Dialog open={confirm} onOpenChange={value => { if (!busy) setConfirm(value) }}>
      <DialogContent className="max-w-md">
        <DialogTitle>Xóa toàn bộ Job video của lô này?</DialogTitle>
        <DialogDescription>Các Job, Clip và dữ liệu sản xuất video liên quan sẽ bị xóa. Ảnh đã tạo và cấu hình sản phẩm được giữ nguyên.</DialogDescription>
        <div className="production-actions">
          <Button variant="outline" disabled={busy || !!key} onClick={() => setConfirm(false)}>Hủy</Button>
          <Button variant="destructive" disabled={busy || !!key} onClick={() => void submit()}>Xác nhận xóa</Button>
        </div>
        {key && !busy && <Button variant="outline" onClick={() => void submit()}>Tiếp tục cùng thao tác</Button>}
        {error && <p role="alert">{error}</p>}
      </DialogContent>
    </Dialog>
  </>
}
