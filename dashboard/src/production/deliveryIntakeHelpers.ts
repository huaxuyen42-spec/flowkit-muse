import { deliveryErrorCode } from './deliveryApi'
import { DELIVERY_ERROR_TEXT, DELIVERY_STATUS_TEXT, REVIEW_TRANSITIONS, validateRejectNote } from './deliveryHelpers'
import type { Delivery, DeliveryBulkReport, DeliveryFilters, DeliveryStatus, ProductionBatch } from './types'

/* Task 12E pure helpers: intake/eligibility vocabulary, bulk report shaping,
 * bulk review planning and the publish-preparation copy shared by job, batch and
 * library screens. The backend stays authoritative for eligibility, transitions,
 * idempotency and concurrency; nothing here invents server state or touches media. */

/** One bulk call accepts at most 50 job ids (Task 12C `DeliveryBulkCreate`). */
export const BULK_INTAKE_CHUNK = 50
const HELPER_BATCH = 5

export const newIntakeKey = () => crypto.randomUUID()

/** Backend intake/skip/error reason codes → operator-facing Vietnamese. */
export const INTAKE_REASON_TEXT: Record<string, string> = {
  NOT_COMPLETED: 'Video chưa hoàn tất — chỉ video đã hoàn tất mới gửi được vào thư viện.',
  NO_FINAL: 'Video chưa có file video cuối để gửi.',
  FINAL_UNVERIFIED: 'Video cuối chưa được xác minh trên máy. Hãy hoàn tất tải/ghép video cuối rồi gửi lại.',
  ARCHIVED_JOB: 'Video đang được lưu trữ — khôi phục video trước khi gửi vào thư viện.',
  NOT_FOUND: 'Không tìm thấy video này (có thể đã bị xoá khỏi sản xuất).',
  JOB_NOT_FOUND: 'Không tìm thấy video này (có thể đã bị xoá khỏi sản xuất).',
  IDEMPOTENCY_CONFLICT: 'Khoá chống trùng đã dùng cho một yêu cầu khác. Hãy thực hiện lại thao tác gửi.',
  IDEMPOTENCY_KEY_REQUIRED: 'Thiếu khoá chống trùng; hãy thực hiện lại thao tác gửi.',
  VALIDATION_ERROR: 'Yêu cầu gửi vào thư viện không hợp lệ theo backend.',
}

export function intakeReasonText(code: string | null | undefined): string {
  if (!code) return 'Không rõ lý do từ backend.'
  return INTAKE_REASON_TEXT[code] || `Backend từ chối với mã: ${code}.`
}

/** Never renders raw API bodies, host paths or stack traces. */
export function intakeErrorText(error: unknown): string {
  const { code } = deliveryErrorCode(error)
  if (code && INTAKE_REASON_TEXT[code]) return INTAKE_REASON_TEXT[code]
  if (code) return `Không thể gửi vào Thư viện giao hàng (mã ${code}). Hãy kiểm tra agent rồi thử lại.`
  return 'Không thể gửi vào Thư viện giao hàng. Hãy kiểm tra kết nối agent rồi thử lại.'
}

/** Deduplicate while preserving order, then split into ≤50-id requests. */
export function chunkJobIds(jobIds: string[], size = BULK_INTAKE_CHUNK): string[][] {
  const unique = Array.from(new Set(jobIds.filter(id => typeof id === 'string' && id.trim())))
  const chunks: string[][] = []
  for (let index = 0; index < unique.length; index += size) chunks.push(unique.slice(index, index + size))
  return chunks
}

/** Derived per-chunk keys keep one stable key per request body: replaying a chunk
 * returns the stored receipt instead of creating anything. */
export const bulkIntakeKey = (baseKey: string, index: number) => `${baseKey}.${index}`

export function helperJobBatches(jobIds: string[], size = HELPER_BATCH): string[][] {
  const chunks: string[][] = []
  for (let index = 0; index < jobIds.length; index += size) chunks.push(jobIds.slice(index, index + size))
  return chunks
}

export interface BatchIntakeCandidate { id: string; name: string }

/** Eligible scope for batch intake: jobs the batch itself completed. Final
 * verification stays with the backend job helper. */
export function batchIntakeCandidates(batch: ProductionBatch): BatchIntakeCandidate[] {
  const seen = new Set<string>()
  const candidates: BatchIntakeCandidate[] = []
  for (const item of batch.items) {
    if (item.job.status !== 'COMPLETED' || seen.has(item.job_id)) continue
    seen.add(item.job_id)
    candidates.push({ id: item.job_id, name: item.job.name })
  }
  return candidates
}

export interface BulkIntakeTotals { requested: number; created: number; existing: number; skipped: number }

export function bulkIntakeTotals(report: DeliveryBulkReport): BulkIntakeTotals {
  return {
    requested: report.created.length + report.existing.length + report.skipped.length,
    created: report.created.length,
    existing: report.existing.length,
    skipped: report.skipped.length,
  }
}

export type BulkIntakeKind = 'created' | 'existing' | 'skipped'
export interface BulkIntakeRow {
  kind: BulkIntakeKind; jobId: string; name: string
  deliveryId: string | null; status: DeliveryStatus | null
  reason: string | null; reasonText: string | null
}

/** Backend report order is preserved; each category keeps the request order the
 * backend used, so the operator sees exactly what the server reported. */
export function bulkIntakeRows(report: DeliveryBulkReport, names: Record<string, string> = {}): BulkIntakeRow[] {
  const rows: BulkIntakeRow[] = []
  for (const item of report.created) rows.push({ kind: 'created', jobId: item.job_id, name: names[item.job_id] || item.title, deliveryId: item.id, status: item.status, reason: null, reasonText: null })
  for (const item of report.existing) rows.push({ kind: 'existing', jobId: item.job_id, name: names[item.job_id] || item.title, deliveryId: item.id, status: item.status, reason: null, reasonText: null })
  for (const item of report.skipped) rows.push({ kind: 'skipped', jobId: item.job_id, name: names[item.job_id] || item.job_id, deliveryId: null, status: null, reason: item.reason, reasonText: intakeReasonText(item.reason) })
  return rows
}

export function mergeBulkReports(reports: DeliveryBulkReport[]): DeliveryBulkReport {
  return reports.reduce<DeliveryBulkReport>((merged, report) => ({
    created: [...merged.created, ...report.created],
    existing: [...merged.existing, ...report.existing],
    skipped: [...merged.skipped, ...report.skipped],
  }), { created: [], existing: [], skipped: [] })
}

/* --- Bulk review (Task 12E: single-record semantics, no new state machine) --- */

export type BulkReviewAction = 'APPROVED' | 'REJECTED' | 'IN_REVIEW' | 'PUBLISHED'

export const BULK_REVIEW_ACTIONS: { value: BulkReviewAction; label: string; confirm: string; hint: string }[] = [
  { value: 'APPROVED', label: 'Duyệt', confirm: 'Duyệt các mục đã chọn', hint: 'Cần duyệt → Đã duyệt' },
  { value: 'REJECTED', label: 'Từ chối', confirm: 'Từ chối các mục đã chọn', hint: 'Cần duyệt → Từ chối (bắt buộc ghi chú)' },
  { value: 'IN_REVIEW', label: 'Đưa về cần duyệt', confirm: 'Đưa các mục đã chọn về cần duyệt', hint: 'Đã duyệt / Từ chối → Cần duyệt' },
  { value: 'PUBLISHED', label: 'Ghi nhận đã xuất bản', confirm: 'Ghi nhận các mục đã chọn là đã xuất bản', hint: 'Chỉ Đã duyệt → Đã xuất bản (trạng thái kết thúc)' },
]

/** Mirrors the parity-tested `REVIEW_TRANSITIONS`; the backend still validates. */
export function bulkReviewBlockedReason(status: DeliveryStatus, action: BulkReviewAction): string {
  if (status === 'ARCHIVED') return 'Mục đã lưu trữ: cần bỏ lưu trữ trước khi duyệt (thao tác hàng loạt không tự bỏ lưu trữ).'
  if ((REVIEW_TRANSITIONS[status] || []).includes(action)) return ''
  return `Không hợp lệ theo quy trình duyệt: ${DELIVERY_STATUS_TEXT[status]} → ${DELIVERY_STATUS_TEXT[action]}.`
}

export function bulkReviewPayload(item: Delivery, action: BulkReviewAction, note = ''): Record<string, unknown> {
  const body: Record<string, unknown> = { expected_updated_at: item.updated_at, status: action }
  if (action === 'REJECTED') body.review_note = note.trim()
  return body
}

export type BulkReviewOutcome = 'updated' | 'skipped' | 'stale' | 'missing' | 'failed'
export interface BulkReviewRow {
  id: string; title: string; from: DeliveryStatus
  outcome: BulkReviewOutcome; detail: string
}
export interface BulkReviewReport {
  action: BulkReviewAction
  rows: BulkReviewRow[]
  totals: { requested: number; updated: number; skipped: number; failed: number }
}

function reviewOutcomeFor(code: string): BulkReviewOutcome {
  if (code === 'STALE_UPDATE') return 'stale'
  if (code === 'DELIVERY_NOT_FOUND') return 'missing'
  return 'failed'
}


/** Sequentially applies the documented single-record PATCH per selected item, so
 * every item keeps its own `expected_updated_at` and one stale/archived item is
 * reported accurately without overwriting newer operator work. */
export async function executeBulkReview(
  items: Delivery[],
  action: BulkReviewAction,
  note: string,
  update: (id: string, body: Record<string, unknown>) => Promise<Delivery>,
): Promise<BulkReviewReport> {
  const rows: BulkReviewRow[] = []
  const noteProblem = action === 'REJECTED' ? validateRejectNote(note) : ''
  for (const item of items) {
    const blocked = noteProblem || bulkReviewBlockedReason(item.status, action)
    if (blocked) {
      rows.push({ id: item.id, title: item.title, from: item.status, outcome: 'skipped', detail: blocked })
      continue
    }
    try {
      const updated = await update(item.id, bulkReviewPayload(item, action, note))
      rows.push({ id: item.id, title: item.title, from: item.status, outcome: 'updated', detail: `Đã chuyển sang ${DELIVERY_STATUS_TEXT[(updated && updated.status) || action]}.` })
    } catch (error) {
      const { code } = deliveryErrorCode(error)
      const outcome = reviewOutcomeFor(code)
      const detail = (code && DELIVERY_ERROR_TEXT[code]) || (outcome === 'failed' ? 'Backend từ chối thao tác này; hãy mở từng mục để kiểm tra.' : 'Không hoàn tất được thao tác.')
      rows.push({ id: item.id, title: item.title, from: item.status, outcome, detail })
    }
  }
  const failed = rows.filter(row => row.outcome === 'stale' || row.outcome === 'missing' || row.outcome === 'failed').length
  return {
    action,
    rows,
    totals: { requested: rows.length, updated: rows.filter(row => row.outcome === 'updated').length, skipped: rows.filter(row => row.outcome === 'skipped').length, failed },
  }
}

/* --- Manifest export scopes (backend JSON/CSV stays the only manifest source) --- */

export type ExportScope = 'current' | 'APPROVED' | 'PUBLISHED'

export const EXPORT_SCOPES: { id: ExportScope; label: string; note: string }[] = [
  { id: 'current', label: 'bộ lọc hiện tại', note: 'Đúng tab trạng thái và bộ lọc đang xem.' },
  { id: 'APPROVED', label: 'chỉ mục đã duyệt (APPROVED)', note: 'Bỏ qua tab trạng thái, giữ các bộ lọc khác.' },
  { id: 'PUBLISHED', label: 'chỉ mục đã xuất bản (PUBLISHED)', note: 'Bỏ qua tab trạng thái, giữ các bộ lọc khác.' },
]

export function exportFilters(filters: DeliveryFilters, scope: ExportScope): DeliveryFilters {
  return scope === 'current' ? filters : { ...filters, status: scope }
}

export function formatHintText(delivery: { format_hint: 'SHORT' | 'LONG'; orientation: string }): string {
  return delivery.format_hint === 'SHORT'
    ? 'SHORT — gợi ý video ngắn (khung dọc, ≤61 giây)'
    : 'LONG — gợi ý video dài (khung ngang hoặc >61 giây)'
}

/* --- Shared operator copy (single source of truth across job/batch/library) --- */

export const PUBLISH_PREPARATION_COPY = 'FlowKit chuẩn bị metadata và ghi nhận bằng chứng xuất bản. FlowKit không thực hiện upload lên YouTube hay nền tảng ngoài — việc đăng tải vẫn do người vận hành làm bên ngoài.'
export const MEDIA_PRESERVATION_COPY = 'Xoá mục giao hàng chỉ xoá bản ghi theo dõi, không xoá video; video cuối vẫn thuộc job sản xuất.'
export const ARCHIVE_MEANING_COPY = 'Lưu trữ chỉ đổi trạng thái theo dõi của bản ghi — không có media nào bị xoá và không có dọn dẹp nào được chạy.'
export const STORAGE_CROSSLINK_COPY = 'Final đã giao vẫn được bảo vệ như media chuẩn; xem Storage & Cleanup để kiểm kê.'
export const INTAKE_MEDIA_COPY = 'Thao tác này chỉ tạo một bản ghi theo dõi: không sao chép, không di chuyển và không xoá media; trạng thái ban đầu là Cần duyệt.'
