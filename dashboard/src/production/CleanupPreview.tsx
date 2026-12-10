import { useEffect, useRef, useState } from 'react'
import { CleanupExecution } from './CleanupExecution'
import { hasCleanupReceipt } from './cleanupExecutionState'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../components/ui/dialog'

export type Scope = { job_ids: string[] } | { input_batch_id: string }
type FileItem = { asset_id?: string | null; category: 'IMAGE' | 'CLIP' | 'TEMP' | 'REFERENCE'; relative_path: string | null; size_bytes?: number; reason?: string }
type Job = { remote_may_continue?: boolean; inactivity?: 'NOT_SUBMITTED' | 'TERMINATED' | 'ACTIVE' | 'UNKNOWN' | 'LOCAL_FENCE' | null; status?: string; action?: 'DELETE_JOB' | 'ARCHIVE_COMPLETED'; already_cleaned?: boolean; job_id: string; name: string; decision: 'ELIGIBLE' | 'BLOCKED' | 'UNRESOLVED'; reason: string | null; preserved_final: { asset_id: string } | null; candidates: FileItem[]; exclusions: FileItem[] }
export type Preview = { batch_action?: string; preview_only: true; executable: false; version: string; fingerprint: string; coverage_complete: boolean; scope: { job_ids: string[]; selected_job_ids?: string[]; input_batch_ids?: string[]; batches?: { id: string; name: string; job_ids: string[] }[]; input_batch_id?: string; unmaterialized_item_ids?: string[] }; jobs: Job[]; summary: Record<string, number> }
const reasons: Record<string, string> = {
  LOCAL_WRITER_ACTIVE: 'Một tiến trình local đang giữ khóa ghi. Chưa thể xóa phạm vi này trong lúc tiến trình còn hoạt động.',
  ACTIVE_OR_AUTOMATIC_RESUME: 'Job đang thực thi. Chỉ xóa sau khi tiến trình kết thúc và có bằng chứng an toàn.',
  TERMINATION_NOT_PROVEN: 'Đã có operation ID nhưng lỗi lưu chung chưa chứng minh render đã kết thúc. Chưa hỗ trợ xác minh/hủy đáng tin cậy cho trường hợp này; không xóa.',
  EXTERNAL_OUTCOME_UNRESOLVED: 'Kết quả Google chưa rõ. Không có cơ chế hủy đã xác nhận; giữ job và kiểm tra lại sau khi hệ thống lưu kết quả. Không bấm Chạy/Thử lại chỉ để xóa.',
  UNRESOLVED_ATTEMPT: 'Attempt chưa kết thúc; cần đối soát bằng cơ chế hiện có.',
  WHOLE_PRISTINE_BATCH_REQUIRED: 'Job còn liên kết với lô Auto Batch. Chọn lô ở bộ lọc rồi bấm “Xem trước toàn bộ lô Auto Batch”. Chỉ xóa khi toàn lô đủ điều kiện; chưa hỗ trợ xóa riêng thành viên.',
  EXECUTION_BATCH_HISTORY: 'Job còn thuộc đợt chạy; chưa hỗ trợ xóa quan hệ lịch sử này.',
  BULK_RECEIPT_REQUIRES_HISTORY: 'Biên lai tạo hàng loạt còn cần bản ghi job; chưa hỗ trợ xóa quan hệ này.',
  PROTECTED_FINAL_OR_DELIVERY: 'Job có final hoặc Delivery cần bảo vệ; không thể xóa vĩnh viễn.',
  UNRESOLVED_CLEANUP: 'Một phiên dọn trước chưa kết thúc; cần đọc biên lai của phiên đó.',
  ACTIVE_ASSET: 'Có upload/download đang hoạt động.', ACTIVE_REQUEST: 'Có request đang chờ hoặc xử lý.',
  MISSING_REQUEST_EVIDENCE: 'Thiếu bằng chứng request; không thể kết luận đã ngừng chạy.',
  MISSING_COMPLETION_EVIDENCE: 'Thiếu metadata hoàn tất; cần đối soát kết quả.',
  UPLOAD_OUTCOME_UNRESOLVED: 'Lần upload chưa rõ kết quả; giữ nguyên dữ liệu.',
  LEGACY_MAPPING_NOT_EXCLUSIVE: 'Không chứng minh được video/scene chỉ thuộc job này.',
  SHARED_MAPPING: 'Video/scene được dùng chung; giữ nguyên.', SHARED_REQUEST: 'Request được dùng chung; giữ nguyên.',
  UNOWNED_REQUEST: 'Có request ngoài các attempt của job; giữ nguyên.',
  INPUT_SOURCE_NOT_EXCLUSIVE: 'Ảnh đầu vào chưa được chứng minh là bản sao riêng của lô.',
  EXTERNAL_FILE_PRESERVED: 'File bên ngoài do người dùng sở hữu: giữ nguyên.',
  UNKNOWN_FILE_PRESERVED: 'File chưa rõ chủ sở hữu: giữ nguyên.', ALREADY_ABSENT: 'File đã vắng mặt: không cộng dung lượng thu hồi.',
  OUTPUT_LOCK_ACTIVE: 'Đang có thao tác ghi/tải local trên job.',

  UNSAFE_PATH: 'Đường dẫn có liên kết hoặc điểm chuyển hướng; giữ nguyên file.',
  HARDLINK: 'File có nhiều hardlink (cùng dữ liệu trên đĩa); giữ nguyên.',
  SHARED_PATH: 'File còn được asset khác tham chiếu; giữ nguyên.',
  UNEXPECTED_LAYOUT: 'File nằm ngoài thư mục trung gian quy định.',
  ASSET_UNVERIFIED: 'Trạng thái, kích thước hoặc mã kiểm chứng file không khớp metadata.',
  TEMP_NOT_OBSOLETE: 'File tạm mới hơn final; chưa chứng minh là file thừa.',
  UNKNOWN_TEMP: 'Không nhận diện được file tạm do finalizer tạo.',
  FILE_CHANGED: 'File thay đổi trong lúc kiểm tra; chưa đủ điều kiện.',
  NOT_COMPLETED: 'Job chưa hoàn tất; không dọn draft, failed hoặc job đang chạy ở bước này.',
  INCONSISTENT_BATCH: 'Quan hệ lô/job chưa nhất quán; chưa xác minh được phạm vi.',
  IN_FLIGHT_OR_UNKNOWN_OPERATION: 'Còn tác vụ đang xử lý hoặc kết quả chưa rõ.',
  FINAL_UNVERIFIED: 'Chưa chứng minh được final MP4 và biên lai nguồn hợp lệ, đúng job.',
  OWNERSHIP_OR_FILE_UNVERIFIED: 'File dùng chung, đường dẫn không an toàn, đã thay đổi hoặc chưa đủ bằng chứng sở hữu.',
  DIRECTORY_UNREADABLE: 'Không đọc được thư mục file tạm.',
}
const size = (bytes: number) => bytes >= 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(2)} GiB` : `${(bytes / 1024 ** 2).toFixed(2)} MiB`
function parse(value: unknown, scope: Scope): Preview {
  const p = value as Preview
  if (!p || p.preview_only !== true || p.executable !== false || p.version !== 'unified-job-cleanup-preview-v2' || !/^[a-f0-9]{64}$/.test(p.fingerprint)
    || typeof p.coverage_complete !== 'boolean' || !Array.isArray(p.scope?.job_ids) || !Array.isArray(p.jobs) || !p.summary) throw new Error('invalid')
  const ids = p.scope.job_ids
  if (ids.some(id => typeof id !== 'string') || new Set(ids).size !== ids.length || p.jobs.length !== ids.length
    || p.jobs.some((j, n) => !j || j.job_id !== ids[n] || typeof j.name !== 'string' || !['ELIGIBLE', 'BLOCKED', 'UNRESOLVED'].includes(j.decision)
      || !Array.isArray(j.candidates) || !Array.isArray(j.exclusions) || (j.decision !== 'ELIGIBLE' && (j.candidates.length || j.preserved_final)))) throw new Error('invalid')
  if (!Array.isArray(p.scope.selected_job_ids) || !Array.isArray(p.scope.input_batch_ids) || !Array.isArray(p.scope.batches)) throw new Error('scope')
  if ('job_ids' in scope ? JSON.stringify([...p.scope.selected_job_ids].sort()) !== JSON.stringify([...scope.job_ids].sort()) : !p.scope.input_batch_ids.includes(scope.input_batch_id)) throw new Error('scope')
  if (p.scope.selected_job_ids.some(id => !ids.includes(id)) || p.scope.batches.some(b => !p.scope.input_batch_ids!.includes(b.id) || !Array.isArray(b.job_ids) || b.job_ids.some(id => !ids.includes(id)))) throw new Error('scope')
  if (p.summary.directly_selected_jobs !== p.scope.selected_job_ids.length || p.summary.expanded_batches !== p.scope.input_batch_ids.length) throw new Error('counts')
  if (p.scope.unmaterialized_item_ids !== undefined && (!Array.isArray(p.scope.unmaterialized_item_ids) || p.scope.unmaterialized_item_ids.some(id => typeof id !== 'string'))) throw new Error('items')
  if (p.jobs.some(j => (j.decision === 'ELIGIBLE' && (j.action !== 'DELETE_JOB' && (j.action !== 'ARCHIVE_COMPLETED' || !j.preserved_final || typeof j.preserved_final.asset_id !== 'string')))
    || j.exclusions.some(f => !f || typeof f.reason !== 'string' || (f.relative_path !== null && typeof f.relative_path !== 'string')))) throw new Error('evidence')
  const files = p.jobs.flatMap(j => j.candidates)
  if (files.some(f => !f || !['IMAGE', 'CLIP', 'TEMP', 'REFERENCE'].includes(f.category) || typeof f.relative_path !== 'string' || !Number.isSafeInteger(f.size_bytes) || f.size_bytes! < 0)) throw new Error('files')
  const expected = { selected_jobs: ids.length, eligible_jobs: p.jobs.filter(j => j.decision === 'ELIGIBLE').length,
    blocked_jobs: p.jobs.filter(j => j.decision === 'BLOCKED').length, unresolved_jobs: p.jobs.filter(j => j.decision === 'UNRESOLVED').length,
    unresolved_input_items: p.scope.unmaterialized_item_ids?.length || 0, preserved_finals: p.jobs.filter(j => j.preserved_final).length,
    candidate_bytes: files.reduce((n,f) => n + f.size_bytes!, 0), images: files.filter(f => f.category === 'IMAGE').length,
    clips: files.filter(f => f.category === 'CLIP').length, temps: files.filter(f => f.category === 'TEMP').length,
    references: files.filter(f => f.category === 'REFERENCE').length,
    permanent_jobs: p.jobs.filter(j => j.decision === 'ELIGIBLE' && j.action === 'DELETE_JOB').length,
    archive_jobs: p.jobs.filter(j => j.decision === 'ELIGIBLE' && j.action === 'ARCHIVE_COMPLETED').length,
    excluded_files: p.jobs.reduce((n,j) => n + j.exclusions.length, 0) }
  if (Object.entries(expected).some(([k,n]) => p.summary[k] !== n)) throw new Error('counts')
  return p
}

export function CleanupPreview({ selected, batchId, batchName, onChanged }: { selected: string[]; batchId: string; batchName?: string; onChanged?: (completed: boolean) => void }) {
  const [open, setOpen] = useState(hasCleanupReceipt), [busy, setBusy] = useState(false), [error, setError] = useState('')
  const [preview, setPreview] = useState<Preview | null>(null), [scopeLabel, setScopeLabel] = useState('')
  const [locked, setLocked] = useState(hasCleanupReceipt)
  const [executionBusy, setExecutionBusy] = useState(false), [executionKey, setExecutionKey] = useState(0)
  const [scope, setScope] = useState<Scope | null>(null)
  const controller = useRef<AbortController | null>(null)
  useEffect(() => () => controller.current?.abort(), [])
  async function inspect(scope: Scope) {
    if (controller.current || executionBusy) return
    const request = new AbortController(); controller.current = request
    setScope(scope); setOpen(true); setBusy(true); setError(''); setPreview(null)
    setScopeLabel('job_ids' in scope ? `${scope.job_ids.length} job đã chọn (kể cả đang ẩn bởi bộ lọc)` : `Toàn bộ lô ${batchName || batchId}; Agent xác định số job, không dùng số hàng đã tải`)
    try {
      const response = await fetch('/api/production/cleanup/dry-runs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ scope, manage_jobs: true }), signal: request.signal })
      if (!response.ok) throw new Error('http')
      const result = parse(await response.json(), scope)
      if (!request.signal.aborted) { setPreview(result); setExecutionKey(value => value + 1) }
    } catch { if (!request.signal.aborted) setError('Chưa lấy được bản xem trước đầy đủ, đúng phạm vi. Không có thao tác xóa; hãy đóng rồi kiểm tra lại.') }
    finally { if (controller.current === request) { controller.current = null; setBusy(false) } }
  }
  function close() { controller.current?.abort(); controller.current = null; setBusy(false); setOpen(false) }
  return <>
    <section className="production-card" aria-label="Dọn dung lượng đã chọn">
      <p>Lựa chọn này độc lập với Chọn chạy. Job hoàn tất: dọn trung gian rồi lưu trữ, giữ video cuối. Job chưa hoàn tất: xóa vĩnh viễn chỉ khi Agent xác minh an toàn.</p>
      <div className="production-actions"><Button disabled={!selected.length || busy || executionBusy} onClick={() => void inspect({ job_ids: selected })}>Xem trước {selected.length} job đã chọn</Button>
        <Button variant="outline" disabled={!batchId || busy || executionBusy} onClick={() => void inspect({ input_batch_id: batchId })}>Xem trước toàn bộ lô Auto Batch</Button></div>
      <p>Chọn một job trong Auto Batch sẽ tự bao gồm toàn bộ lô, kể cả các job không ở trang hiện tại.</p>
      <a href="/production/storage">Lịch sử biên lai</a>
      {(locked || hasCleanupReceipt()) && <Button variant="outline" onClick={() => { setScope(null); setPreview(null); setExecutionKey(value => value + 1); setOpen(true) }}>Kiểm tra phiên dọn đã gửi</Button>}
    </section>
    <Dialog open={open} onOpenChange={value => { if (!value) close() }}><DialogContent className="auto-batch-review-dialog" showCloseButton>
      <DialogTitle>Xem trước Xóa &amp; Dọn dẹp</DialogTitle><DialogDescription>Xem trước không xóa file. Chỉ thực thi sau khi bạn xác nhận riêng.</DialogDescription>
      <div className="auto-batch-review-body"><p>{scopeLabel}</p>
        {busy && <p role="status">Đang xác minh phạm vi, final MP4 và file local…</p>}
        {error && <p role="alert">{error}</p>}
        {preview && <>
          {!!preview.scope.batches?.length && <p role="alert">Chọn một job sẽ xóa toàn bộ lô: {preview.scope.batches.map(b => b.name).join(', ')}. Mọi job trong các lô đều được liệt kê dưới đây.</p>}
          {!!preview.summary.remote_uncertain_jobs && <p>Operation trên Google có thể tiếp tục độc lập. Thao tác này chỉ xóa local; không xác nhận đã hủy ở Google.</p>}
          {!preview.coverage_complete && <p role="alert">Phạm vi chưa đầy đủ: có mục đầu vào chưa tạo job hoặc liên kết chưa xác minh. Không coi đây là kết quả toàn bộ lô đã đủ điều kiện.</p>}
          <dl className="auto-batch-review-facts">
            <div><dt>Job chọn trực tiếp / lô tự bao gồm</dt><dd>{preview.summary.directly_selected_jobs} / {preview.summary.expanded_batches}</dd></div>
            <div><dt>Job trong phạm vi</dt><dd>{preview.summary.selected_jobs}</dd></div>
            <div><dt>Xóa job vĩnh viễn / dọn và lưu trữ completed</dt><dd>{preview.summary.permanent_jobs} / {preview.summary.archive_jobs}</dd></div>
            <div><dt>Đủ điều kiện</dt><dd>{preview.summary.eligible_jobs}</dd></div>
            <div><dt>Bị chặn / chưa xác minh</dt><dd>{preview.summary.blocked_jobs} / {preview.summary.unresolved_jobs}</dd></div>
            <div><dt>Mục đầu vào chưa có job</dt><dd>{preview.summary.unresolved_input_items}</dd></div>
            <div><dt>Dung lượng có thể dọn (ước tính)</dt><dd>{size(preview.summary.candidate_bytes)}</dd></div>
            <div><dt>Ảnh / clip / file tạm / bản sao nguồn</dt><dd>{preview.summary.images} / {preview.summary.clips} / {preview.summary.temps} / {preview.summary.references}</dd></div>
            <div><dt>Final MP4 đã xác minh và giữ lại</dt><dd>{preview.summary.preserved_finals}</dd></div>
            <div><dt>File loại trừ do chưa đủ bằng chứng</dt><dd>{preview.summary.excluded_files}</dd></div>
          </dl>
          {!preview.summary.candidate_bytes && !preview.summary.blocked_jobs && !preview.summary.unresolved_jobs && preview.coverage_complete && <p role="status">{preview.summary.permanent_jobs ? 'Không có file cần dọn; vẫn có thể xóa vĩnh viễn các job đủ điều kiện (0 bytes).' : preview.summary.archive_jobs ? 'Không còn file trung gian cần dọn; vẫn có thể lưu trữ job hoàn tất, giữ video cuối (0 bytes).' : 'Không còn dữ liệu cần dọn.'}</p>}
          {preview.jobs.filter(job => job.decision !== 'ELIGIBLE').map(job => <p role="status" key={job.job_id}><strong>{job.name || job.job_id}:</strong> {reasons[job.reason || ''] || 'Chưa xác minh được điều kiện an toàn; chưa thể xóa.'}</p>)}
          {preview.jobs.map(job => <details key={job.job_id}><summary>{job.name || job.job_id} · {job.decision === 'ELIGIBLE' ? 'Đủ điều kiện preview' : 'Bị chặn / chưa xác minh'}</summary>
            <p>Job ID: {job.job_id} · {job.status} · {job.action === 'DELETE_JOB' ? 'Xóa vĩnh viễn' : job.action === 'ARCHIVE_COMPLETED' ? 'Dọn và lưu trữ; final vẫn ở Video hoàn thành' : 'Chưa có hành động được xác minh'}{job.already_cleaned && ' · Đã dọn file trung gian'}</p>{job.inactivity && <p>{({ NOT_SUBMITTED:'Đã xác minh chưa gửi operation; kiểm tra lại trước khi xóa.', TERMINATED:'Các operation có bằng chứng kết thúc đã lưu.', LOCAL_FENCE:'Kiểm tra khóa ghi local trước khi xóa; chặn kết quả đến muộn.', ACTIVE:'Có tiến trình local giữ khóa ghi.', UNKNOWN:'Chưa đủ bằng chứng operation đã kết thúc.' } as Record<string,string>)[job.inactivity]}</p>}{job.preserved_final && <p>Final giữ nguyên: {job.preserved_final.asset_id}</p>}{job.reason && <p>{reasons[job.reason] || 'Chưa xác minh được điều kiện an toàn.'}</p>}
            {job.candidates.map(f => <p key={f.relative_path}>{f.category}: {f.relative_path} · {size(f.size_bytes!)}</p>)}
            {job.exclusions.map((f,i) => <p key={i}>{f.relative_path || (f.asset_id ? `Asset ${f.asset_id}` : 'File ngoài phạm vi an toàn')}: {reasons[f.reason || ''] || 'Chưa đủ bằng chứng.'}</p>)}
          </details>)}
          <p>Giữ final.mp4/final.json của job hoàn tất, Delivery và biên lai. File dùng chung/bên ngoài được bảo vệ. Toàn bộ lô đã nêu và liên kết đầu vào sẽ được gỡ đồng bộ; video hoàn tất vẫn ở thư viện. Agent kiểm tra lại trước khi xóa.</p>
          <details><summary>Mã kiểm chứng bản xem trước</summary><p>{preview.version}</p><code style={{ overflowWrap: 'anywhere' }}>{preview.fingerprint}</code></details>
        </>}
        <CleanupExecution key={executionKey} onBusy={setExecutionBusy} preview={preview} scope={scope} onLocked={setLocked} onFinished={completed => { setPreview(null); onChanged?.(completed) }} />
      </div><div className="auto-batch-dialog-actions"><Button variant="outline" onClick={close}>Đóng</Button></div>
    </DialogContent></Dialog>
  </>
}
