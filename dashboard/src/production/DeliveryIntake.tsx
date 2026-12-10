import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { deliveryAPI } from './deliveryApi'
import { DeliveryStatusChip } from './ProductionDeliveryPage'
import { DELIVERY_STATUS_TEXT, validateRejectNote } from './deliveryHelpers'
import {
  bulkIntakeKey, bulkIntakeRows, bulkIntakeTotals, chunkJobIds, helperJobBatches,
  intakeErrorText, intakeReasonText, mergeBulkReports, newIntakeKey,
  executeBulkReview, batchIntakeCandidates, BULK_REVIEW_ACTIONS,
  INTAKE_MEDIA_COPY, MEDIA_PRESERVATION_COPY, PUBLISH_PREPARATION_COPY, STORAGE_CROSSLINK_COPY,
} from './deliveryIntakeHelpers'
import type { BulkReviewAction, BulkReviewReport } from './deliveryIntakeHelpers'
import type { Delivery, DeliveryBulkReport, JobDeliveryState, ProductionBatch, ProductionJob } from './types'
import './production.css'

/* Task 12E job/batch intake entry points (docs/production-task12-spec.md §11).
 * Eligibility, the state machine, idempotency and concurrency all stay with the
 * Task 12C backend; these components only render what the server reports. */

function DeliveryLibraryLink({ id }: { id: string }) {
  return <Link to={`/production/deliveries/${id}`}>Mở chi tiết giao hàng</Link>
}

function StorageCrossLink() {
  return <p>{STORAGE_CROSSLINK_COPY} <Link to="/production/storage">Storage &amp; Cleanup</Link></p>
}

/** Single-job intake: server-authoritative helper, stable idempotency key per
 * attempt, and no duplicate create action once a delivery exists. */
export function JobDeliveryPanel({ job, onIntake }: { job: ProductionJob; onIntake?: () => void }) {
  const completed = job.status === 'COMPLETED'
  const [state, setState] = useState<JobDeliveryState | null>(null)
  const [checked, setChecked] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const keyRef = useRef('')

  const load = useCallback(async () => {
    try {
      setState(await deliveryAPI.jobDelivery(job.id))
      setError('')
    } catch (helperError) {
      setError(intakeErrorText(helperError))
    } finally {
      setChecked(true)
    }
  }, [job.id])

  useEffect(() => { if (completed) void load() }, [completed, load])

  const intake = async () => {
    if (busy) return
    setBusy(true)
    setError('')
    setNotice('')
    if (!keyRef.current) keyRef.current = newIntakeKey()
    try {
      const record = await deliveryAPI.create(job.id, keyRef.current)
      keyRef.current = ''
      setNotice(`Đã ghi nhận giao hàng cho video này (${DELIVERY_STATUS_TEXT[record.status]}). Thao tác lặp lại không tạo bản ghi trùng.`)
      await load()
      onIntake?.()
    } catch (intakeFailure) {
      // The key is kept so a retry replays the same request instead of risking a duplicate.
      setError(intakeErrorText(intakeFailure))
    } finally {
      setBusy(false)
    }
  }

  if (!completed) return <section className="production-card" data-testid="job-delivery">
    <h2>Giao hàng</h2>
    <p>Gửi vào Thư viện giao hàng mở sau khi video hoàn tất.</p>
    <p><Link to="/production/deliveries">Mở Thư viện giao hàng</Link></p>
  </section>

  const delivery = state?.delivery || null
  return <section className="production-card" data-testid="job-delivery">
    <h2>Giao hàng</h2>
    {!checked && <p role="status">Đang kiểm tra trạng thái giao hàng…</p>}
    {checked && error && <div role="alert" className="production-notice production-error">
      {error}
      <div className="production-actions"><Button variant="outline" onClick={() => void load()}>Kiểm tra lại</Button></div>
    </div>}
    {checked && !error && delivery && <>
      <p>Video này đã có bản ghi trong Thư viện giao hàng: <DeliveryStatusChip status={delivery.status} /></p>
      <dl className="storage-facts">
        <div><dt>Trạng thái giao hàng</dt><dd>{DELIVERY_STATUS_TEXT[delivery.status]}</dd></div>
        <div><dt>Tiêu đề xuất bản</dt><dd>{delivery.title}</dd></div>
        <div><dt>Nhập thư viện</dt><dd>{new Date(delivery.created_at).toLocaleString('vi-VN')}</dd></div>
      </dl>
      <div className="production-actions"><Button asChild><Link to={`/production/deliveries/${delivery.id}`}>Mở chi tiết giao hàng</Link></Button></div>
      <p>{MEDIA_PRESERVATION_COPY}</p>
      <StorageCrossLink />
    </>}
    {checked && !error && !delivery && state && !state.eligible && <div role="status" className="production-notice">
      Chưa thể gửi vào Thư viện giao hàng: {intakeReasonText(state.reason)}
    </div>}
    {checked && !error && !delivery && state && state.eligible && <>
      <p>Video đã hoàn tất và có video cuối đã xác minh; có thể gửi vào Thư viện giao hàng để duyệt và chuẩn bị xuất bản.</p>
      <p>{INTAKE_MEDIA_COPY}</p>
      <div className="production-actions">
        <Button disabled={busy} onClick={() => void intake()}>{busy ? 'Đang gửi…' : 'Gửi vào Thư viện giao hàng'}</Button>
        <Button asChild variant="outline"><Link to="/production/deliveries">Mở Thư viện giao hàng</Link></Button>
      </div>
    </>}
    {notice && <div role="status" className="production-notice">{notice} {state?.delivery_id ? <DeliveryLibraryLink id={state.delivery_id} /> : null}</div>}
    <p>{PUBLISH_PREPARATION_COPY}</p>
  </section>
}

const KIND_TEXT = { created: 'Bản ghi mới tạo', existing: 'Đã có từ trước', skipped: 'Bỏ qua' } as const

/** Durable, ordered report of one bulk intake: totals, per-job reason and links
 * to every delivery that exists. Backend order and reason codes are preserved. */
export function BulkIntakeReport({ report, names = {}, onOpenLibrary }: {
  report: DeliveryBulkReport
  names?: Record<string, string>
  onOpenLibrary?: () => void
}) {
  const totals = bulkIntakeTotals(report)
  const rows = bulkIntakeRows(report, names)
  return <section className="delivery-report" data-testid="bulk-intake-report">
    <h3>Kết quả gửi hàng loạt</h3>
    <section className="storage-summary">
      <div><strong>{totals.requested}</strong><span>Yêu cầu</span></div>
      <div><strong>{totals.created}</strong><span>{KIND_TEXT.created}</span></div>
      <div><strong>{totals.existing}</strong><span>{KIND_TEXT.existing}</span></div>
      <div><strong>{totals.skipped}</strong><span>{KIND_TEXT.skipped}</span></div>
    </section>
    {!rows.length && <p>Backend không trả về mục nào cho yêu cầu này.</p>}
    {(['created', 'existing', 'skipped'] as const).map(kind => {
      const group = rows.filter(row => row.kind === kind)
      if (!group.length) return null
      return <div key={kind} className="delivery-report-group">
        <h4>{KIND_TEXT[kind]} ({group.length})</h4>
        <ul>
          {group.map(row => <li key={`${kind}-${row.jobId}`}>
            <span>{row.name}</span>
            {row.status && <> <DeliveryStatusChip status={row.status} /></>}
            {row.reasonText && <span> — {row.reasonText} <small>(mã: {row.reason})</small></span>}
            <span className="delivery-report-links">
              <Link to={`/production/${row.jobId}`}>Mở video</Link>
              {row.deliveryId && <> · <Link to={`/production/deliveries/${row.deliveryId}`}>Mở chi tiết giao hàng</Link></>}
            </span>
          </li>)}
        </ul>
      </div>
    })}
    <div className="production-actions">
      {onOpenLibrary && <Button variant="outline" onClick={onOpenLibrary}>Mở Thư viện giao hàng</Button>}
      <span style={{ color: 'var(--muted)' }}>Thứ tự và lý do bỏ qua do backend trả về; một video lỗi không làm các video khác thất bại.</span>
    </div>
  </section>
}

/** Batch-detail bulk intake (§11): a helper pre-check rediscovers already-persisted
 * deliveries after any refresh; the intake itself is one idempotent bulk call per
 * ≤50-id chunk with a stable derived key, so a retry replays receipts instead of
 * creating duplicates, and a repeat run converges to all-`existing`. */
export function BatchDeliveryIntake({ batch, onIntake }: { batch: ProductionBatch; onIntake?: () => void }) {
  const candidates = batchIntakeCandidates(batch)
  const [states, setStates] = useState<Record<string, JobDeliveryState>>({})
  const [checking, setChecking] = useState(false)
  const [busy, setBusy] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [error, setError] = useState('')
  const [report, setReport] = useState<DeliveryBulkReport | null>(null)
  const [progress, setProgress] = useState('')
  const baseKeyRef = useRef('')

  const names: Record<string, string> = {}
  for (const item of batch.items) names[item.job_id] = item.job.name

  const precheck = useCallback(async () => {
    if (!candidates.length) return
    setChecking(true)
    setError('')
    const found: Record<string, JobDeliveryState> = {}
    try {
      for (const group of helperJobBatches(candidates.map(candidate => candidate.id))) {
        const results = await Promise.all(group.map(id => deliveryAPI.jobDelivery(id)))
        for (const result of results) found[result.job_id] = result
      }
      setStates(found)
    } catch (helperError) {
      setStates(found)
      setError(intakeErrorText(helperError))
    } finally {
      setChecking(false)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [batch.id, candidates.map(candidate => candidate.id).join(',')])

  useEffect(() => { void precheck() }, [precheck])

  const intake = async () => {
    if (busy || !candidates.length) return
    setBusy(true)
    setError('')
    setConfirming(false)
    // A retry of an interrupted run reuses the same base key; a deliberate repeat
    // (button pressed again after success) mints a new one and converges server-side.
    if (!baseKeyRef.current) baseKeyRef.current = newIntakeKey()
    const chunks = chunkJobIds(candidates.map(candidate => candidate.id))
    const reports: DeliveryBulkReport[] = []
    try {
      for (let index = 0; index < chunks.length; index++) {
        setProgress(`Đang gửi nhóm ${index + 1}/${chunks.length}…`)
        reports.push(await deliveryAPI.bulkCreate(chunks[index], bulkIntakeKey(baseKeyRef.current, index)))
      }
      setReport(mergeBulkReports(reports))
      setProgress('')
      baseKeyRef.current = ''
      await precheck()
      onIntake?.()
    } catch (intakeFailure) {
      // Keep the base key so "Thử lại" replays the same chunk requests.
      if (reports.length) setReport(mergeBulkReports(reports))
      setError(`${intakeErrorText(intakeFailure)} Kết quả các nhóm đã gửi vẫn được giữ bên dưới; bấm Thử lại để tiếp tục mà không tạo trùng.`)
      setProgress('')
    } finally {
      setBusy(false)
    }
  }

  if (!candidates.length) return <section className="production-card" data-testid="batch-delivery">
    <h2>Giao hàng</h2>
    <p>Đợt chạy này chưa có video nào hoàn tất để gửi vào Thư viện giao hàng.</p>
  </section>

  const existing = candidates.filter(candidate => states[candidate.id]?.delivery)
  const ready = candidates.filter(candidate => states[candidate.id] && states[candidate.id].eligible && !states[candidate.id].delivery)
  const blocked = candidates.filter(candidate => states[candidate.id] && !states[candidate.id].eligible)
  return <section className="production-card" data-testid="batch-delivery">
    <h2>Giao hàng</h2>
    <p>{candidates.length} video đã hoàn tất trong đợt chạy này. Gửi vào Thư viện giao hàng để duyệt và chuẩn bị xuất bản.</p>
    {checking && <p role="status">Đang kiểm tra trạng thái giao hàng của từng video…</p>}
    {!checking && <>
      <p>
        {existing.length > 0 && <>Đã có trong thư viện: <strong>{existing.length}</strong> · </>}
        Sẵn sàng gửi: <strong>{ready.length}</strong> · Chưa đủ điều kiện: <strong>{blocked.length}</strong>
      </p>
      {existing.length > 0 && <ul className="delivery-report-links">
        {existing.map(candidate => <li key={candidate.id}>
          {candidate.name} <DeliveryStatusChip status={states[candidate.id].delivery!.status} /> <Link to={`/production/deliveries/${states[candidate.id].delivery!.id}`}>Mở chi tiết giao hàng</Link>
        </li>)}
      </ul>}
      {blocked.length > 0 && <ul className="delivery-report-links">
        {blocked.map(candidate => <li key={candidate.id}>{candidate.name} — {intakeReasonText(states[candidate.id].reason)}</li>)}
      </ul>}
    </>}
    {error && <div role="alert" className="production-notice production-error">{error}
      {!busy && <div className="production-actions"><Button variant="outline" onClick={() => void (report ? intake() : precheck())}>Thử lại</Button></div>}
    </div>}
    {progress && <p role="status">{progress}</p>}
    <p>{INTAKE_MEDIA_COPY}</p>
    {confirming
      ? <div className="production-notice production-warning">
          Xác nhận gửi {candidates.length} video đã hoàn tất vào Thư viện giao hàng? Backend sẽ bỏ qua video chưa đủ điều kiện và không tạo trùng cho video đã có bản ghi.
          <div className="production-actions">
            <Button disabled={busy} onClick={() => void intake()}>{busy ? 'Đang gửi…' : 'Xác nhận gửi'}</Button>
            <Button variant="outline" disabled={busy} onClick={() => setConfirming(false)}>Huỷ</Button>
          </div>
        </div>
      : <div className="production-actions">
          <Button disabled={busy || checking} onClick={() => setConfirming(true)}>
            {report ? 'Gửi lại (không tạo trùng)' : 'Gửi các final đã hoàn tất'}
          </Button>
          <Button asChild variant="outline"><Link to="/production/deliveries">Mở Thư viện giao hàng</Link></Button>
        </div>}
    {report && <BulkIntakeReport report={report} names={names} />}
    <StorageCrossLink />
    <p>{PUBLISH_PREPARATION_COPY}</p>
  </section>
}

const REVIEW_OUTCOME_TEXT = {
  updated: 'Đã cập nhật',
  skipped: 'Bỏ qua',
  stale: 'Dữ liệu đã thay đổi (STALE_UPDATE) — tải lại rồi thử lại',
  missing: 'Không còn tồn tại',
  failed: 'Thất bại',
} as const

/** Durable report of one bulk review run: per-item outcome, never a silent overwrite. */
export function BulkReviewReportView({ report }: { report: BulkReviewReport }) {
  return <section className="delivery-report" data-testid="bulk-review-report">
    <h3>Kết quả duyệt hàng loạt</h3>
    <section className="storage-summary">
      <div><strong>{report.totals.requested}</strong><span>Đã chọn</span></div>
      <div><strong>{report.totals.updated}</strong><span>Đã cập nhật</span></div>
      <div><strong>{report.totals.skipped}</strong><span>Bỏ qua</span></div>
      <div><strong>{report.totals.failed}</strong><span>Không hoàn tất</span></div>
    </section>
    <ul>
      {report.rows.map(row => <li key={row.id}>
        <span>{row.title}</span> <DeliveryStatusChip status={row.from} />
        <span> — <strong>{REVIEW_OUTCOME_TEXT[row.outcome]}</strong> {row.detail}</span>
        <span className="delivery-report-links"> <Link to={`/production/deliveries/${row.id}`}>Mở chi tiết giao hàng</Link></span>
      </li>)}
    </ul>
    <p style={{ color: 'var(--muted)' }}>Mỗi mục được cập nhật riêng với khoá chống ghi đè của chính nó; một mục lỗi không làm các mục khác thất bại.</p>
  </section>
}

/** Library-list bulk review (Task 12E): applies only the documented single-record
 * PATCH per selected item — no new state machine, no batch backend bypass. */
export function DeliveryBulkReview({ items, onDone, onClear }: { items: Delivery[]; onDone?: () => void; onClear?: () => void }) {
  const [action, setAction] = useState<BulkReviewAction>('APPROVED')
  const [note, setNote] = useState('')
  const [noteError, setNoteError] = useState('')
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [report, setReport] = useState<BulkReviewReport | null>(null)
  const chosen = BULK_REVIEW_ACTIONS.find(entry => entry.value === action) || BULK_REVIEW_ACTIONS[0]

  const run = async () => {
    if (busy || !items.length) return
    if (action === 'REJECTED') {
      const problem = validateRejectNote(note)
      if (problem) { setNoteError(problem); setConfirming(false); return }
    }
    setBusy(true)
    setError('')
    setConfirming(false)
    try {
      const result = await executeBulkReview(items, action, note, (id, body) => deliveryAPI.update(id, body))
      setReport(result)
      onDone?.()
    } catch (reviewFailure) {
      setError(intakeErrorText(reviewFailure))
    } finally {
      setBusy(false)
    }
  }

  if (!items.length) return null
  return <section className="production-card delivery-report" data-testid="bulk-review">
    <h2>Duyệt hàng loạt ({items.length} mục đã chọn)</h2>
    <div className="production-grid">
      <label>Thao tác
        <select value={action} disabled={busy} onChange={event => { setAction(event.target.value as BulkReviewAction); setNoteError(''); setConfirming(false) }}>
          {BULK_REVIEW_ACTIONS.map(entry => <option key={entry.value} value={entry.value}>{entry.label} — {entry.hint}</option>)}
        </select>
      </label>
      {action === 'REJECTED' && <label>Ghi chú từ chối (bắt buộc)
        <textarea value={note} disabled={busy} onChange={event => { setNote(event.target.value); setNoteError('') }} placeholder="Lý do từ chối áp dụng cho mọi mục đã chọn" />
      </label>}
    </div>
    {noteError && <div role="alert" className="production-notice production-error">{noteError}</div>}
    {error && <div role="alert" className="production-notice production-error">{error}</div>}
    {confirming
      ? <div className="production-notice production-warning">
          {chosen.confirm}? Các mục không hợp lệ theo quy trình duyệt sẽ được bỏ qua và báo rõ.
          <div className="production-actions">
            <Button disabled={busy} onClick={() => void run()}>{busy ? 'Đang duyệt…' : `Xác nhận: ${chosen.label}`}</Button>
            <Button variant="outline" disabled={busy} onClick={() => setConfirming(false)}>Huỷ</Button>
          </div>
        </div>
      : <div className="production-actions">
          <Button disabled={busy} onClick={() => setConfirming(true)}>{busy ? 'Đang duyệt…' : chosen.label}</Button>
          {onClear && <Button variant="outline" disabled={busy} onClick={onClear}>Bỏ chọn</Button>}
        </div>}
    {report && <BulkReviewReportView report={report} />}
    <p>{PUBLISH_PREPARATION_COPY}</p>
  </section>
}
