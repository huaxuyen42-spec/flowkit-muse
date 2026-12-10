import { useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../components/ui/dialog'
import type { ProductionJob } from './types'

type Action = 'delete' | 'archive' | 'restore'
type Snapshot = { job_id: string; name: string; status: string; archived: boolean; batch_linked: boolean; can_delete: boolean; delete_reason: string | null; can_archive: boolean; can_restore: boolean; revision: string }
const titles = { delete: 'Xóa job', archive: 'Lưu trữ', restore: 'Khôi phục' }
const states: Record<string, string> = { DRAFT: 'Nháp', COMPLETED: 'Hoàn tất', FAILED: 'Lỗi' }

function valid(value: unknown, id: string): value is Snapshot {
  if (!value || typeof value !== 'object') return false
  const v = value as Snapshot
  return v.job_id === id && typeof v.name === 'string' && typeof v.status === 'string'
    && typeof v.revision === 'string' && v.revision.length > 0
    && ['archived', 'batch_linked', 'can_delete', 'can_archive', 'can_restore'].every(k => typeof (value as Record<string, unknown>)[k] === 'boolean')
    && (v.delete_reason === null || typeof v.delete_reason === 'string')
}

/** A persisted pending marker prevents automatic/repeated destructive requests,
 * including after reload. Only an authoritative GET can resolve an unknown. */
export function JobManagement({ job, onChanged }: { job: ProductionJob; onChanged?: (message: string, deleted: boolean) => void }) {
  const [open, setOpen] = useState(false), [busy, setBusy] = useState(false)
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
  const [pending, setPending] = useState<Action | null>(null), [error, setError] = useState('')
  const lock = useRef(false), trigger = useRef<HTMLButtonElement>(null)
  const key = `flowkit.production.management.pending.v1.${job.id}`
  const path = `/api/production/jobs/${encodeURIComponent(job.id)}`
  function finish(message: string, deleted = false) {
    localStorage.removeItem(key); setPending(null); setOpen(false); onChanged?.(message, deleted)
  }
  async function inspect() {
    if (lock.current) return
    lock.current = true; setBusy(true); setSnapshot(null); setError('')
    try {
      const saved = localStorage.getItem(key)
      if (saved && !['delete', 'archive', 'restore'].includes(saved)) throw new Error('invalid marker')
      const previous = saved as Action | null
      setPending(previous)
      const res = await fetch(`${path}/management`)
      if (res.status === 404 && previous === 'delete') {
        // A generic route/proxy 404 is not evidence that the job was deleted.
        const body = await res.json().catch(() => null)
        if (body?.detail !== 'Production job not found.') throw new Error('unverified 404')
        finish('Agent xác nhận job không còn tồn tại.', true); return
      }
      if (!res.ok) throw new Error('unavailable')
      const value: unknown = await res.json()
      if (!valid(value, job.id)) throw new Error('invalid response')
      if ((previous === 'archive' && value.archived) || (previous === 'restore' && !value.archived)) {
        finish(previous === 'archive' ? 'Agent xác nhận job đã lưu trữ.' : 'Agent xác nhận job đã khôi phục.'); return
      }
      setSnapshot(value)
    } catch { setError('Chưa xác minh được trạng thái từ Agent. Chưa cho phép thao tác mới.') }
    finally { lock.current = false; setBusy(false) }
  }
  async function submit(action: Action) {
    if (lock.current || pending || !snapshot) return
    lock.current = true; setBusy(true); setError('')
    let sent = false
    try {
      // Persist before sending; if storage is unavailable, fail closed.
      if (localStorage.getItem(key)) throw new Error('pending')
      localStorage.setItem(key, action); setPending(action)
      sent = true
      const url = action === 'delete' ? `${path}?expected_revision=${encodeURIComponent(snapshot.revision)}` : `${path}/archive`
      const res = await fetch(url, { method: action === 'archive' ? 'POST' : 'DELETE' })
      if (res.status === 409 || res.status === 422) {
        localStorage.removeItem(key); setPending(null); setSnapshot(null)
        const body = await res.json().catch(() => null)
        setError(typeof body?.detail === 'string' ? body.detail : 'Agent từ chối thao tác. Hãy kiểm tra lại trạng thái.'); return
      }
      if (action === 'delete') {
        if (res.status !== 204) throw new Error('unknown')
        finish('Đã xóa job nháp. File trên máy vẫn được giữ nguyên.', true)
      } else {
        if (!res.ok) throw new Error('unknown')
        const value = await res.json()
        if (value?.id !== job.id || (action === 'archive' ? typeof value.archived_at !== 'string' || !value.archived_at : value.archived_at !== null)) throw new Error('unknown')
        finish(action === 'archive' ? 'Đã lưu trữ job. Dữ liệu và media được giữ nguyên.' : 'Đã khôi phục job.')
      }
    } catch {
      setError(sent ? 'Chưa xác định được kết quả — cần kiểm tra. Không tự gửi lại yêu cầu.' : 'Chưa gửi yêu cầu. Không thể lưu trạng thái an toàn hoặc có yêu cầu trước cần kiểm tra.')
      setSnapshot(null)
    } finally { lock.current = false; setBusy(false) }
  }
  const action: Action | null = snapshot?.can_restore ? 'restore' : snapshot?.can_archive ? 'archive' : snapshot?.can_delete ? 'delete' : null
  const label = job.archived_at ? 'Khôi phục' : ['COMPLETED', 'FAILED'].includes(job.status) ? 'Lưu trữ' : 'Quản lý job'
  return <>
    <Button ref={trigger} variant="outline" className="job-management-trigger" aria-label={`${label}: ${job.name}`} onClick={() => { setOpen(true); void inspect() }}>{label}</Button>
    {open && <Dialog open onOpenChange={value => { if (!value && !busy) setOpen(false) }}>
      <DialogContent className="management-confirm" showCloseButton={false} onInteractOutside={e => e.preventDefault()} onEscapeKeyDown={e => { if (busy) e.preventDefault() }} onCloseAutoFocus={e => { e.preventDefault(); trigger.current?.focus() }}>
        <DialogTitle>{action && !pending ? `Xác nhận ${titles[action].toLowerCase()}` : 'Quản lý job'}</DialogTitle>
        <DialogDescription>Chỉ áp dụng cho job đang xem. Không xóa file media trên máy.</DialogDescription>
        <div className="management-confirm-body">
          <p><strong>{snapshot?.name || job.name}</strong></p>
          {snapshot && <><p>Trạng thái: {states[snapshot.status] || snapshot.status}{snapshot.archived ? ' · Đã lưu trữ' : ''}</p><p>Thuộc lô: {snapshot.batch_linked ? 'Có — không hỗ trợ xóa riêng' : 'Không'}</p></>}
          {busy && <p role="status">Đang xác minh hoặc xử lý…</p>}
          {error && <p role="alert">{error}</p>}
          {pending && <p role="alert">Kết quả yêu cầu trước chưa được xác minh. Chỉ làm mới trạng thái; không gửi lại thao tác.</p>}
          {snapshot && !pending && <>
            {!snapshot.can_delete && <p>{snapshot.delete_reason}</p>}
            {action === 'delete' && <p>Xóa vĩnh viễn bản ghi job, cấu hình clips và metadata ảnh mẫu của job. Không thể hoàn tác. Các file trên máy vẫn được giữ.</p>}
            {action === 'archive' && <p>Lưu trữ giữ nguyên video, dữ liệu và liên kết lô/Delivery. Tìm lại bằng bộ lọc “Đã lưu trữ” trên trang Sản xuất.</p>}
            {action === 'restore' && <p>Đưa job trở lại danh sách đang hoạt động. Không chạy hoặc tạo lại media.</p>}
            {!action && <p>Hiện chưa có thao tác an toàn. Lưu trữ chỉ hỗ trợ job Hoàn tất hoặc Lỗi.</p>}
          </>}
        </div>
        <div className="management-confirm-actions"><Button variant="outline" disabled={busy} onClick={() => setOpen(false)}>{pending ? 'Đóng' : 'Hủy'}</Button>
          {(!snapshot || pending) && <Button variant="outline" disabled={busy} onClick={() => void inspect()}>Làm mới trạng thái</Button>}
          {action && !pending && <Button variant={action === 'delete' ? 'destructive' : 'default'} disabled={busy} onClick={() => void submit(action)}>{titles[action]}</Button>}
        </div>
      </DialogContent>
    </Dialog>}
  </>
}
