import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { parseDryRun } from './storageApi'
import type { CleanupDryRun } from './types'
import type { Preview, Scope } from './CleanupPreview'
import { readCleanupReceipt, saveCleanupReceipt, removeCleanupReceipt } from './cleanupExecutionState'
import type { PendingCleanup } from './cleanupExecutionState'

type ScopedRun = CleanupDryRun & { receipt: (NonNullable<CleanupDryRun['receipt']> & { management_complete?: boolean; job_results?: { job_id: string; name: string; action: string; outcome: string }[] }) | null; can_resume?: boolean; policy_snapshot: CleanupDryRun['policy_snapshot'] & { preview: Preview; scope: Scope } }
// Only authoritative terminal evidence releases the browser's mutation lock.
export function settled(run: ScopedRun) {
  if (run.items.some(i => i.decision === 'CANDIDATE' && i.result_status === 'PENDING') && run.receipt) return false
  if (run.lifecycle === 'STALE' || run.lifecycle === 'FAILED') return !run.can_resume && (!run.receipt || run.receipt.pending_count === 0)
  if (!run.receipt || run.receipt.pending_count !== 0 || run.can_resume) return false
  if (run.lifecycle === 'COMPLETED_WITH_ERRORS') return true
  return run.lifecycle === 'COMPLETED' && (!run.policy_snapshot.policy_id.startsWith('unified-job-cleanup-') || run.receipt.management_complete === true)
}
class PreparationRejected extends Error {}
const base = '/api/production/cleanup/dry-runs'
const bytes = (n: number) => `${n.toLocaleString('vi-VN')} bytes (${(n / 1048576).toFixed(2)} MiB)`
export function checkedRun(value: unknown, pending: PendingCleanup): ScopedRun {
  const run = parseDryRun(value) as ScopedRun
  if (run.id !== pending.id || run.policy_snapshot.policy_id !== (pending.policy_id || (pending.manage_jobs ? 'unified-job-cleanup-v1' : 'completed-intermediates-execution-v1'))
    || run.policy_snapshot.preview?.fingerprint !== pending.preview_fingerprint
    || JSON.stringify(run.policy_snapshot.scope) !== JSON.stringify(pending.scope)
    || !run.candidate_fingerprint || (pending.candidate_fingerprint && pending.candidate_fingerprint !== run.candidate_fingerprint)) throw new Error('Wrong receipt')
  const p = run.policy_snapshot.preview
  if (!p.summary || p.coverage_complete !== true || !Array.isArray(p.scope?.job_ids) || p.scope.job_ids.length !== p.summary.selected_jobs
    || (p.summary.selected_jobs <= 0 && !(run.policy_snapshot.policy_id === 'unified-job-cleanup-v2' && 'input_batch_id' in pending.scope)) || p.summary.eligible_jobs !== p.summary.selected_jobs || p.summary.blocked_jobs !== 0 || p.summary.unresolved_jobs !== 0
    || run.items.length !== run.candidate_count || run.items.reduce((n,i) => n + (i.observed_size || 0),0) !== run.candidate_bytes) throw new Error('Invalid confirmed scope')
  const receipt = run.receipt
  if (receipt && (receipt.deleted_count !== receipt.items.filter(i => i.result_status === 'DELETED').length
    || receipt.deleted_bytes !== receipt.items.filter(i => i.result_status === 'DELETED').reduce((n,i) => n + i.actual_reclaimed_bytes, 0))) throw new Error('Invalid totals')
  return run
}
async function readResponse(response: Response) { if (!response.ok) throw new Error('Unconfirmed operation'); return response.json() }

export function CleanupExecution({ preview, scope, onLocked, onBusy, onFinished }: { preview: Preview | null; scope: Scope | null; onLocked: (value: boolean) => void; onBusy: (value: boolean) => void; onFinished: (completed: boolean) => void }) {
  const [pending,setPending] = useState<PendingCleanup | null>(() => { try { return readCleanupReceipt(scope, preview?.scope.job_ids) } catch { return { id:'',scope:{job_ids:[]},preview_fingerprint:'',phase:'PREPARING' } } })
  const [run,setRun] = useState<ScopedRun | null>(null), [busy,setBusy] = useState(false), [error,setError] = useState('')
  const [agree,setAgree] = useState(false)
  const sending = useRef(false)
  useEffect(() => onLocked(!!pending || busy), [pending,busy,onLocked])
  useEffect(() => onBusy(busy), [busy,onBusy])
  const valid = preview && preview.coverage_complete && preview.summary.selected_jobs > 0 && preview.summary.eligible_jobs === preview.summary.selected_jobs
    && preview.summary.blocked_jobs === 0 && preview.summary.unresolved_jobs === 0 && (preview.summary.candidate_bytes > 0 || preview.summary.permanent_jobs + preview.summary.archive_jobs > 0)
  const visibleRun = preview ? null : run
  const canContinue = visibleRun && (visibleRun.lifecycle === 'READY' || visibleRun.can_resume || (visibleRun.lifecycle === 'COMPLETED_WITH_ERRORS' && settled(visibleRun) && !!visibleRun.receipt?.failed_retryable_count))
  const facts = preview || run?.policy_snapshot.preview
  function persist(value: PendingCleanup) { saveCleanupReceipt(value); setPending(value) }
  function accept(result: ScopedRun, record: PendingCleanup) {
    if (settled(result)) {
      removeCleanupReceipt(record.id)
      setPending(null)
    } else persist({...record,candidate_fingerprint:result.candidate_fingerprint!,phase:'KNOWN'})
    setRun(result);onFinished(settled(result) && result.lifecycle === 'COMPLETED')
  }
  async function submit() {
    if (sending.current || !agree || (!pending && !canContinue && (!valid || !scope)) || (pending && !canContinue)) return
    sending.current = true; setBusy(true); setError('');  setAgree(false); setRun(null)
    try {
      let record = pending || (visibleRun && canContinue ? { manage_jobs:visibleRun.policy_snapshot.policy_id.startsWith('unified-job-cleanup-'), policy_id:visibleRun.policy_snapshot.policy_id, resolved_job_ids:visibleRun.policy_snapshot.preview.scope.job_ids, id:visibleRun.id, scope:visibleRun.policy_snapshot.scope, preview_fingerprint:visibleRun.policy_snapshot.preview.fingerprint, candidate_fingerprint:visibleRun.candidate_fingerprint!, phase:'KNOWN' as const } : null)
      let current = visibleRun
      if (!record) {
        record = { manage_jobs:true, policy_id:'unified-job-cleanup-v2', resolved_job_ids:preview!.scope.job_ids, id:crypto.randomUUID(), scope:scope!, preview_fingerprint:preview!.fingerprint, phase:'PREPARING' }
        persist(record) // Must survive reload before sending anything.
        const prepared = await fetch(base,{method:'POST',headers:{'Content-Type':'application/json','Idempotency-Key':record.id},body:JSON.stringify({scope:record.scope,preview_fingerprint:record.preview_fingerprint,manage_jobs:record.manage_jobs === true})})
        if ([400,404,409,422].includes(prepared.status)) {
          removeCleanupReceipt(record.id);setPending(null)
          throw new PreparationRejected()
        }
        current = checkedRun(await readResponse(prepared),record)
      }
      if (!current) throw new Error('Read authoritative receipt first')
      record = { ...record, candidate_fingerprint:current.candidate_fingerprint!, phase:'EXECUTING' };persist(record)
      const action = current.lifecycle === 'COMPLETED_WITH_ERRORS' ? 'retry' : 'execute'
      const result = checkedRun(await readResponse(await fetch(`${base}/${record.id}/${action}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({candidate_fingerprint:record.candidate_fingerprint})})),record)
      accept(result,record)
    } catch (cause) { setError(cause instanceof PreparationRejected ? 'Agent từ chối chuẩn bị phiên dọn; chưa gửi lệnh xóa. Hãy đóng rồi xem trước lại.' : 'Chưa xác định được kết quả. Không tự gửi lại; dùng “Đọc biên lai” để kiểm tra trạng thái đã lưu.') }
    finally { sending.current=false;setBusy(false) }
  }
  async function reconcile() {
    if (!pending?.id || sending.current) return
    sending.current=true;setBusy(true);setError('');setAgree(false);setRun(null)
    try {
      const result=checkedRun(await readResponse(await fetch(`${base}/${pending.id}`)),pending)
      accept(result,pending)
    } catch { setError('Chưa có biên lai xác minh được. Giữ khóa phạm vi này; không gửi lại lệnh xóa.') }
    finally { sending.current=false;setBusy(false) }
  }
  return <section aria-label="Thực thi dọn file trung gian">
    {pending && <p>Mã phiên dọn: {pending.id || 'Không đọc được bằng chứng phiên trước'}</p>}
    {busy && <p role="status">Đang xử lý yêu cầu đã xác nhận. Không gửi thêm lần nữa.</p>}
    {error && <p role="alert">{error}</p>}
    {pending && !busy && <Button variant="outline" onClick={() => void reconcile()} disabled={!pending.id}>Đọc biên lai (không xóa thêm)</Button>}
    {pending && !run && !busy && <p>Kết quả cần kiểm tra; reload không tự chạy lại.</p>}
    {visibleRun && <p>Trạng thái đã lưu: {visibleRun.lifecycle}{visibleRun.lifecycle === 'EXECUTING' && ' — chưa có kết quả cuối; không coi là đã dọn xong.'}</p>}
    {visibleRun && settled(visibleRun) && <p role="status">{visibleRun.lifecycle === 'COMPLETED' ? 'Xóa & Dọn dẹp đã hoàn tất.' : visibleRun.lifecycle === 'COMPLETED_WITH_ERRORS' ? 'Chỉ hoàn tất một phần; các mục lỗi được giữ lại.' : 'Phiên dọn đã dừng; chưa xác nhận hoàn tất.'} Đã thu hồi xác nhận: {bytes(visibleRun.receipt?.deleted_bytes || 0)}. Bạn có thể đóng và chọn job khác.</p>}
    {visibleRun?.receipt && <details><summary>Xem chi tiết</summary><div aria-label="Biên lai dọn dung lượng">
      <p>File xác nhận đã xóa: {visibleRun.receipt.deleted_count}</p>
      <p>Dung lượng xác nhận đã xóa: {bytes(visibleRun.receipt.deleted_bytes)}</p>
      <p>Đã vắng mặt, không quy thành dung lượng thu hồi: {visibleRun.receipt.already_absent_count}</p>
      <p>Bỏ qua: {visibleRun.receipt.skipped_changed_count + visibleRun.receipt.skipped_protected_count} · Lỗi: {visibleRun.receipt.failed_retryable_count + visibleRun.receipt.failed_terminal_count} · Chưa rõ: {visibleRun.receipt.pending_count}</p>
      <p>Final MP4 được bảo vệ trong phạm vi xác nhận: {visibleRun.policy_snapshot.preview.summary.preserved_finals}</p>
      <p>Đây là tổng byte của file được xác nhận đã xóa; không phải số ước tính hoặc mức thay đổi dung lượng trống của Windows.</p>
      <details><summary>Chi tiết từng file</summary>{visibleRun.receipt.items.map(i => <p key={i.id}>{i.relative_path}: {i.result_status} · {i.actual_reclaimed_bytes} bytes</p>)}</details>
      {visibleRun.receipt.job_results?.map(j => <p key={j.job_id}>{j.name}: {({ DELETED:'Đã xóa vĩnh viễn', ARCHIVED:'Đã lưu trữ; giữ video cuối', FILES_PARTIAL:'Chưa xóa job — còn file lỗi/chưa rõ', WAITING_FOR_SCOPE:'Đã xử lý file; giữ job để chờ phạm vi hoàn tất' } as Record<string,string>)[j.outcome] || 'Chưa xác minh'} · {j.job_id}</p>)}
      <Link to="/production/completed">Mở Video hoàn thành</Link>
    </div></details>}
    <Link to={visibleRun ? `/production/storage?run=${encodeURIComponent(visibleRun.id)}` : "/production/storage"}>Lịch sử biên lai</Link>
    {!pending && preview && !valid && <p>Chưa thể thực thi: phạm vi phải đủ điều kiện toàn bộ và có hành động đã xác minh. Hãy chọn lại phạm vi rồi xem trước.</p>}
    {((!pending && valid) || canContinue) && facts && <div role="group" aria-label="Xác nhận xóa vĩnh viễn">
      <p>Phạm vi: {facts.summary.selected_jobs} job · Đủ điều kiện: {facts.summary.eligible_jobs} · File ứng viên: {facts.summary.images + facts.summary.clips + facts.summary.temps + (facts.summary.references || 0)}</p>
      <p>Ước tính ban đầu: {bytes(facts.summary.candidate_bytes)} · Giữ {facts.summary.preserved_finals} final MP4 · Bị chặn/chưa rõ: {facts.summary.blocked_jobs}/{facts.summary.unresolved_jobs}</p>
      <p>Xóa vĩnh viễn {facts.summary.permanent_jobs || 0} job và các file đã xác minh. Lưu trữ {facts.summary.archive_jobs || 0} job hoàn tất khỏi Production, giữ video cuối trong thư viện. Không thể hoàn tác việc xóa file/job.{visibleRun?.lifecycle === 'COMPLETED_WITH_ERRORS' && ' Lần này chỉ xử lý các file lỗi có thể thử lại; số liệu trên là phạm vi ban đầu.'}</p>
      <label><input type="checkbox" checked={agree} onChange={e => setAgree(e.target.checked)} /> Tôi xác nhận phạm vi xóa vĩnh viễn và lưu trữ đã nêu, giữ video cuối.</label>
      <div className="production-actions"><Button disabled={!agree || busy} onClick={() => void submit()}>Xác nhận Xóa &amp; Dọn dẹp</Button><Button variant="outline" onClick={() => { setAgree(false) }}>Hủy</Button></div>
    </div>}
  </section>
}
