import { useEffect, useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { AutoBatchReviewDialog } from './AutoBatchReview'

type Counts = { input_batches: number; input_items: number; input_assets: number; jobs: number; clips: number; references: number }
type Preview = { batch_id: string; name: string; state: string; can_delete: boolean; reason: string | null; counts: Counts; revision: string }
const marker = (id: string) => `flowkit.production.batchCleanup.pending.v1.${id}`
function hasPending(id: string) { try { return !!localStorage.getItem(marker(id)) } catch { return true } }
function valid(value: unknown, id: string): value is Preview {
  if (!value || typeof value !== 'object') return false
  const v = value as Preview
  return v.batch_id === id && typeof v.name === 'string' && typeof v.state === 'string'
    && typeof v.can_delete === 'boolean' && (v.reason === null || typeof v.reason === 'string')
    && typeof v.revision === 'string' && /^[a-f0-9]{64}$/.test(v.revision)
    && !!v.counts && ['input_batches','input_items','input_assets','jobs','clips','references'].every(k => {
      const n = v.counts[k as keyof Counts]; return Number.isSafeInteger(n) && n >= 0
    })
}

/** Dedicated deletion of one complete input plan; never calls execution APIs. */
export function BatchCleanup({ id, available, blocked, hidden, onLockChange, onRemoved }: {
  id: string; available: boolean; blocked: boolean; hidden?: boolean; onLockChange: (locked: boolean) => void; onRemoved: () => void
}) {
  const [open, setOpen] = useState(false), [busy, setBusy] = useState(false)
  const [pending, setPending] = useState(() => hasPending(id))
  const [preview, setPreview] = useState<Preview | null>(null), [error, setError] = useState('')
  const lock = useRef(false), trigger = useRef<HTMLButtonElement>(null)
  const path = `/api/production/input-batches/${encodeURIComponent(id)}`
  useEffect(() => { onLockChange(busy || pending) }, [busy, pending, onLockChange])
  function finish() {
    localStorage.removeItem(marker(id))
    if (localStorage.getItem('flowkit.production.autoBatch.plan.v1') === id) localStorage.removeItem('flowkit.production.autoBatch.plan.v1')
    setPending(false); setOpen(false); onRemoved()
  }
  async function inspect() {
    if (lock.current) return
    lock.current = true; setBusy(true); setPreview(null); setError('')
    try {
      const previous = !!localStorage.getItem(marker(id)); setPending(previous)
      const res = await fetch(`${path}/deletion-preview`)
      if (res.status === 404 && previous) {
        const body = await res.json().catch(() => null)
        if (body?.detail?.code !== 'INPUT_BATCH_NOT_FOUND') throw new Error('unverified 404')
        finish(); return
      }
      if (!res.ok) {
        const body = await res.json().catch(() => null)
        setError(res.status === 409 && typeof body?.detail === 'string' ? body.detail : 'Chưa đọc được điều kiện xóa từ Agent. Chưa cho phép xóa.'); return
      }
      const value: unknown = await res.json()
      if (!valid(value, id)) throw new Error('invalid preview')
      setPreview(value)
    } catch { setError('Chưa xác minh được trạng thái lô. Không gửi lại yêu cầu xóa.') }
    finally { lock.current = false; setBusy(false) }
  }
  async function remove() {
    if (lock.current || pending || blocked || !preview?.can_delete) return
    lock.current = true; setBusy(true); setError('')
    let sent = false
    try {
      if (localStorage.getItem(marker(id))) throw new Error('pending')
      localStorage.setItem(marker(id), preview.revision); setPending(true); sent = true
      const res = await fetch(`${path}?expected_revision=${encodeURIComponent(preview.revision)}`, { method: 'DELETE' })
      if (res.status === 409 || res.status === 422) {
        localStorage.removeItem(marker(id)); setPending(false); setPreview(null)
        const body = await res.json().catch(() => null)
        setError(typeof body?.detail === 'string' ? body.detail : 'Agent từ chối xóa. Kiểm tra lại trạng thái lô.'); return
      }
      if (res.status !== 204) throw new Error('unknown')
      finish()
    } catch {
      setPreview(null)
      setError(sent ? 'Chưa xác định được kết quả — chỉ kiểm tra trạng thái, không tự gửi lại DELETE.' : 'Chưa gửi yêu cầu xóa; không lưu được trạng thái an toàn hoặc còn yêu cầu trước cần kiểm tra.')
    } finally { lock.current = false; setBusy(false) }
  }
  // Task 14A: hide this legacy "Xóa lô nháp" panel from the Phased/Auto
  // workspace, but NEVER while a deletion is pending/unresolved — in that case
  // it must keep showing recovery and keep the operation lock (onLockChange,
  // computed above) active so a lost DELETE cannot silently release the lock.
  if ((hidden || !available) && !pending) return null
  return <section className="production-card" aria-label="Dọn lô nháp">
    <Button type="button" ref={trigger} variant="outline" disabled={busy || (blocked && !pending)} onClick={() => { setOpen(true); void inspect() }}>{pending ? 'Kiểm tra kết quả xóa lô' : 'Xóa lô nháp'}</Button>
    <p className="auto-batch-status">Chỉ xóa toàn bộ kế hoạch và các job nháp chưa thực thi. Giữ nguyên mọi file ảnh/video trên máy.{blocked && !pending && ' Hãy hoàn tất lưu/đối soát và đóng phần chỉnh sửa trước.'}</p>
    {pending && !busy && <p role="alert">Kết quả xóa lô chưa xác minh. Các thao tác tạo/sửa/chạy đang khóa, kể cả sau khi reload.</p>}
    {open && <AutoBatchReviewDialog title="Xác nhận xóa toàn bộ lô nháp" description="Thao tác không thể hoàn tác. Không xóa file media trên máy."
      busy={busy} blocked={pending || blocked || !preview?.can_delete} error={error} confirmLabel="Xóa toàn bộ lô"
      onConfirm={() => void remove()} onCancel={() => setOpen(false)} trigger={trigger.current}>
      {preview && <><h3>{preview.name}</h3><p>Job nháp liên kết: {preview.counts.jobs}</p>
        <p>Bản ghi sẽ xóa: {preview.counts.input_batches} kế hoạch, {preview.counts.input_items} mục sản phẩm, {preview.counts.input_assets} metadata ảnh đầu vào, {preview.counts.jobs} job, {preview.counts.clips} cấu hình clip, {preview.counts.references} metadata ảnh mẫu của job.</p>
        <p>{preview.state === 'NOT_MATERIALIZED' ? 'Kế hoạch chưa tạo job nháp.' : preview.state === 'MATERIALIZED' ? 'Kế hoạch đã tạo đủ job nháp.' : 'Trạng thái tạo nháp chưa xác định.'}</p>
        {!preview.can_delete && <p role="alert">{preview.reason || 'Không đủ điều kiện xóa an toàn.'}</p>}</>}
      {pending && <p role="alert">Yêu cầu trước có thể đã được Agent nhận. Chỉ kiểm tra bằng GET; không gửi lại DELETE.</p>}
      <Button type="button" variant="outline" disabled={busy} onClick={() => void inspect()}>Làm mới điều kiện xóa</Button>
    </AutoBatchReviewDialog>}
  </section>
}
