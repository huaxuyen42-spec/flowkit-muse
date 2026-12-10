import { useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../components/ui/dialog'
import { fetchAPI } from '../api/client'
import { productionAPI } from './api'
import type { ProductionJob, ProjectOption } from './types'

type Eligibility = { count: number; job_ids: string[] }
type Review = { all: boolean; ids: string[]; eligible: string[]; hidden: number; jobs: ProductionJob[]; projects: ProjectOption[] }
const pendingKey = 'flowkit.production.bulk.pending.v1'
function hasPending() { try { return localStorage.getItem(pendingKey) !== null } catch { return true } }
function validEligibility(value: Eligibility) {
  if (!Array.isArray(value.job_ids) || value.count !== value.job_ids.length || new Set(value.job_ids).size !== value.count || value.job_ids.some(id => typeof id !== 'string')) throw new Error('Invalid eligibility')
  return value
}

/** Presentation and submission guard only. The existing createBatch contract owns execution. */
export function ProductionBulkControls({ selected, jobs, visibleIds, eligibility, onRefresh, onCreated }: {
  selected: string[]; jobs: ProductionJob[]; visibleIds: string[]; eligibility: Eligibility | null
  onRefresh: () => void; onCreated: (id: string) => void
}) {
  const [review, setReview] = useState<Review | null>(null)
  const [busy, setBusy] = useState(false), [checking, setChecking] = useState(false)
  const [unknown, setUnknown] = useState(hasPending), [error, setError] = useState('')
  const lock = useRef(false), trigger = useRef<HTMLElement | null>(null)
  const [checked, setChecked] = useState(false)
  async function open(all: boolean) {
    if (lock.current || unknown) return
    trigger.current = document.activeElement as HTMLElement
    lock.current = true; setChecking(true); setError('')
    try {
      const e = validEligibility(await productionAPI.eligible())
      // Project names are display-only; their absence must never invent an execution scope.
      const projects = await fetchAPI<ProjectOption[]>('/api/projects').catch(() => [])
      const ids = all ? e.job_ids : [...selected]
      setReview({ all, ids, eligible: ids.filter(id => e.job_ids.includes(id)), hidden: ids.filter(id => !visibleIds.includes(id)).length, jobs: jobs.filter(j => ids.includes(j.id)), projects })
    } catch { setError('Chưa xác định được phạm vi chạy từ agent. Chưa gửi yêu cầu; bấm lại để kiểm tra khi kết nối ổn định.') }
    finally { setChecking(false); lock.current = false }
  }
  async function confirm() {
    if (!review || lock.current || unknown || !review.ids.length || review.eligible.length !== review.ids.length) return
    lock.current = true; setBusy(true); setError('')
    let sent = false
    try {
      // Recheck before POST. A changed snapshot needs another explicit review, not another dialog.
      const e = validEligibility(await productionAPI.eligible())
      const ids = review.all ? e.job_ids : review.ids
      const eligible = ids.filter(id => e.job_ids.includes(id))
      if (ids.length !== review.ids.length || ids.some(id => !review.ids.includes(id)) || eligible.length !== review.eligible.length) {
        setReview({ ...review, ids, eligible, jobs: jobs.filter(job => ids.includes(job.id)), hidden: ids.filter(id => !visibleIds.includes(id)).length })
        setError('Phạm vi hoặc điều kiện đã thay đổi. Hãy kiểm tra lại nội dung trước khi xác nhận.'); return
      }
      if (hasPending()) { setUnknown(true); setError('Có lần gửi trước chưa xác minh được. Không gửi thêm yêu cầu.'); return }
      const marker = JSON.stringify({ at: new Date().toISOString(), all: review.all, ids: review.ids })
      try { localStorage.setItem(pendingKey, marker); if (localStorage.getItem(pendingKey) !== marker) throw new Error('Storage unavailable') }
      catch { setError('Không lưu được dấu theo dõi an toàn trên trình duyệt. Chưa gửi yêu cầu.'); return }
      sent = true
      const batch = await productionAPI.createBatch(review.all ? [] : review.ids, review.all)
      const actual = batch.items?.map(item => item.job_id)
      if (!batch.id || batch.source !== (review.all ? 'ALL' : 'SELECTED') || !actual?.length || batch.total_items !== actual.length || new Set(actual).size !== actual.length || (!review.all && (actual.length !== review.ids.length || actual.some(id => !review.ids.includes(id))))) throw new Error('Incomplete receipt')
      localStorage.removeItem(pendingKey)
      setReview(null); onCreated(batch.id)
    } catch (e) {
      const status = e instanceof Error ? Number(/^API (\d{3}):/.exec(e.message)?.[1]) : 0
      // Only route validation failures prove that no batch was created. Network/5xx/408 stay unknown.
      if (sent && (status === 409 || status === 422)) {
        localStorage.removeItem(pendingKey); setReview(null)
        setError(`Agent từ chối yêu cầu (HTTP ${status}); chưa tạo đợt chạy. Làm mới và kiểm tra lựa chọn trước khi tiếp tục.`)
        onRefresh()
      } else if (sent) {
        setUnknown(true); setReview(null); setError('')
      } else { setError('Chưa kiểm tra được điều kiện mới nhất. Chưa gửi yêu cầu chạy.') }
    } finally { lock.current = false; setBusy(false) }
  }
  const blocked = busy || checking || unknown
  const invalid = review ? review.ids.length - review.eligible.length : 0
  return <>
    <section className="management-execution" aria-label="Thao tác chạy">
      <div><strong>Chạy các job đã chọn</strong><small>Kiểm tra danh sách và phạm vi trước khi dùng tài nguyên Google Flow.</small></div>
      <Button disabled={blocked || !selected.length || !eligibility} onClick={() => void open(false)}>Chạy các job đã chọn</Button>
      <details className="management-advanced"><summary>Thao tác nâng cao</summary><p>Chạy tất cả áp dụng toàn hệ thống, bao gồm job ngoài bộ lọc và ngoài danh sách đã tải.</p><Button variant="outline" disabled={blocked || !eligibility?.count} onClick={() => void open(true)}>Chạy tất cả</Button></details>
    </section>
    {checking && <p role="status">Đang kiểm tra phạm vi chạy…</p>}
    {error && !review && <p role="alert" className="management-message">{error}</p>}
    {unknown && <section className="management-message" role="alert"><strong>Chưa xác định được kết quả — cần kiểm tra</strong><p>Yêu cầu trước có thể đã được agent nhận. Giữ khóa chạy hàng loạt để tránh tạo trùng, kể cả sau khi tải lại trang.</p><Button variant="outline" onClick={() => { onRefresh(); setChecked(true) }}>Làm mới trạng thái (chỉ đọc)</Button>{checked && <p>Chỉ cập nhật danh sách và điều kiện chạy. Các dữ liệu này không chứng minh kết quả lần gửi trước; khóa vẫn giữ nguyên. Cần đối chiếu bằng chứng tại agent.</p>}</section>}
    {review && <Dialog open onOpenChange={open => { if (!open && !busy) setReview(null) }}>
      <DialogContent className="management-confirm" showCloseButton={false} onInteractOutside={e => e.preventDefault()} onEscapeKeyDown={e => { if (busy) e.preventDefault() }} onCloseAutoFocus={e => { e.preventDefault(); if (trigger.current?.isConnected) trigger.current.focus() }}>
        <DialogTitle>{review.all ? 'Xác nhận chạy tất cả' : 'Xác nhận chạy các job đã chọn'}</DialogTitle>
        <DialogDescription>Thao tác có thể tiêu tốn credits Google Flow. Chỉ chạy khi bạn đồng ý với phạm vi dưới đây.</DialogDescription>
        <div className="management-confirm-body">
          <p><strong>{review.all ? 'Toàn bộ job đủ điều kiện trong hệ thống — không giới hạn bởi bộ lọc.' : 'Chỉ các job đã chọn, kể cả những job đang bị bộ lọc ẩn.'}</strong></p>
          <dl className="management-confirm-counts"><div><dt>Trong phạm vi</dt><dd>{review.ids.length}</dd></div><div><dt>Đủ điều kiện</dt><dd>{review.eligible.length}</dd></div><div><dt>Không đủ điều kiện</dt><dd>{invalid}</dd></div><div><dt>Ngoài danh sách đang hiển thị</dt><dd>{review.hidden}</dd></div></dl>
          {invalid > 0 && <p role="alert">Có {invalid} job không đủ điều kiện. Không tự bỏ qua job; đóng hộp thoại và chỉnh lại lựa chọn.</p>}
          <p>{review.all ? `Agent ghi nhận ${review.ids.length} job đủ điều kiện lúc kiểm tra. Phạm vi thực tế do agent xác định lại khi nhận lệnh; số lượng có thể thay đổi.` : `${review.ids.length} job được chọn; agent kiểm tra lại điều kiện khi nhận lệnh.`}</p>
          <ul>{review.jobs.slice(0, 10).map(job => <li key={job.id}><strong>{job.name || 'Video chưa đặt tên'}</strong><span>{review.projects.find(p => p.id === job.flowkit_project_id)?.name || 'Chưa có tên dự án'}{!visibleIds.includes(job.id) && ' · Ngoài bộ lọc'}</span></li>)}</ul>
          {review.ids.length > Math.min(review.jobs.length, 10) && <p>Còn {review.ids.length - Math.min(review.jobs.length, 10)} job trong phạm vi không hiển thị tên ở đây.</p>}
          {error && <p role="alert">{error}</p>}
        </div>
        <div className="management-confirm-actions"><Button variant="outline" disabled={busy} onClick={() => setReview(null)}>Hủy</Button><Button disabled={busy || invalid > 0 || !review.ids.length} onClick={() => void confirm()}>{busy ? 'Đang kiểm tra / gửi…' : review.all ? 'Xác nhận chạy tất cả job đủ điều kiện' : `Xác nhận chạy ${review.ids.length} job`}</Button></div>
      </DialogContent>
    </Dialog>}
  </>
}
