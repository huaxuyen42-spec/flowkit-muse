import { deliveryErrorCode } from './deliveryApi'
import type { Delivery, DeliveryMetadataDraft, DeliveryStatus } from './types'

/* Task 12D pure helpers: Vietnamese labels, formatting, strict form validation
 * and payload builders. Everything here is pure and unit-testable; the backend
 * remains authoritative for every state transition and stored value. */

export const DELIVERY_STATUS_TEXT: Record<DeliveryStatus, string> = {
  IN_REVIEW: 'Cần duyệt',
  APPROVED: 'Đã duyệt',
  REJECTED: 'Từ chối',
  PUBLISHED: 'Đã xuất bản',
  ARCHIVED: 'Đã lưu trữ',
}

/** Mirror of agent/db/production_delivery.py ALLOWED_TRANSITIONS (§13).
 * ARCHIVED is managed by the dedicated archive/restore actions. */
export const REVIEW_TRANSITIONS: Record<DeliveryStatus, DeliveryStatus[]> = {
  IN_REVIEW: ['APPROVED', 'REJECTED'],
  APPROVED: ['IN_REVIEW', 'PUBLISHED'],
  REJECTED: ['IN_REVIEW'],
  PUBLISHED: [],
  ARCHIVED: [],
}

export function reviewActions(status: DeliveryStatus) {
  const targets = REVIEW_TRANSITIONS[status] || []
  return {
    canApprove: targets.includes('APPROVED'),
    canReject: targets.includes('REJECTED'),
    canReopen: targets.includes('IN_REVIEW'),
    canPublish: status === 'APPROVED',
    canArchive: status !== 'ARCHIVED',
    canRestore: status === 'ARCHIVED',
  }
}

export const DELIVERY_ERROR_TEXT: Record<string, string> = {
  DELIVERY_NOT_FOUND: 'Không tìm thấy mục giao hàng. Bản ghi có thể đã bị xoá khỏi thư viện.',
  STALE_UPDATE: 'Mục giao hàng đã thay đổi từ lúc bạn mở. Hãy tải lại dữ liệu mới trước khi thao tác tiếp — FlowKit không ghi đè lên dữ liệu mới hơn.',
  DELIVERY_ARCHIVED: 'Mục đã lưu trữ cần được bỏ lưu trữ trước khi chỉnh sửa hoặc duyệt lại.',
  DELIVERY_NOT_APPROVED: 'Chỉ mục đã duyệt (APPROVED) mới có thể được đánh dấu đã xuất bản.',
  INVALID_TRANSITION: 'Chuyển trạng thái không hợp lệ theo quy trình duyệt hiện tại của backend.',
  REVIEW_NOTE_REQUIRED: 'Từ chối cần kèm ghi chú duyệt nêu rõ lý do.',
  INVALID_STATUS: 'Trạng thái giao hàng không hợp lệ.',
  EXPECTED_UPDATED_AT_REQUIRED: 'Thiếu dấu thời gian chống ghi đè (expected_updated_at).',
}

export function deliveryErrorText(error: unknown): string {
  if (!(error instanceof Error)) return 'Không thể thực hiện thao tác giao hàng.'
  const { code } = deliveryErrorCode(error)
  if (code && DELIVERY_ERROR_TEXT[code]) return DELIVERY_ERROR_TEXT[code]
  const match = error.message.match(/^API \d{3}: /)
  return match ? `Không thể thực hiện thao tác giao hàng: ${error.message.slice(match[0].length)}` : error.message
}

export function formatBytes(value: number | null | undefined): string {
  if (!value || value <= 0) return '—'
  const units = ['B', 'kB', 'MB', 'GB']
  let size = value
  let unit = 0
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1 }
  return `${unit === 0 ? size : size.toFixed(1)} ${units[unit]}`
}

export function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return '—'
  const minutes = Math.floor(seconds / 60)
  const rest = seconds - minutes * 60
  return minutes > 0 ? `${minutes}p ${rest.toFixed(0)}s` : `${seconds.toFixed(1)} giây`
}

export function formatTimestamp(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

export function shortSha(sha: string): string {
  return sha.length > 14 ? `${sha.slice(0, 12)}…` : sha
}

export function parseTagsInput(value: string): string[] {
  return value.split(/[,\s]+/).map(tag => tag.trim()).filter(Boolean)
}

/** ISO string → datetime-local input value (local time) or '' when unset. */
export function localInputValue(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function inputToIso(value: string): string | null {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}

export function draftFromDelivery(delivery: Delivery): DeliveryMetadataDraft {
  return {
    title: delivery.title,
    description: delivery.description || '',
    tagsText: (delivery.tags || []).join(', '),
    channel: delivery.channel || '',
    language: delivery.language || '',
    scheduled_for: localInputValue(delivery.scheduled_for),
    published_url: delivery.published_url || '',
    notes: delivery.notes || '',
  }
}

/** Strict usability validation mirroring the Task 12C contract; the backend
 * remains authoritative and its errors still surface verbatim. */
export function validateDeliveryMetadata(draft: DeliveryMetadataDraft): Record<string, string> {
  const errors: Record<string, string> = {}
  const title = draft.title.trim()
  if (!title) errors.title = 'Tiêu đề là bắt buộc.'
  else if (title.length > 120) errors.title = 'Tiêu đề tối đa 120 ký tự.'
  if (draft.description.length > 5000) errors.description = 'Mô tả tối đa 5000 ký tự.'
  const tags = parseTagsInput(draft.tagsText)
  if (tags.length > 30) errors.tagsText = 'Tối đa 30 thẻ.'
  if (tags.some(tag => tag.length > 50)) errors.tags = 'Mỗi thẻ tối đa 50 ký tự.'
  if (draft.channel.trim().length > 120) errors.channel = 'Kênh tối đa 120 ký tự.'
  const language = draft.language.trim()
  if (language && (language.length < 2 || language.length > 16)) errors.language = 'Ngôn ngữ là mã ngắn 2–16 ký tự hoặc để trống.'
  if (draft.scheduled_for && Number.isNaN(new Date(draft.scheduled_for).getTime())) errors.scheduled_for = 'Thời gian xuất bản dự kiến không hợp lệ.'
  const url = draft.published_url.trim()
  if (url && !url.startsWith('http://') && !url.startsWith('https://')) errors.published_url = 'URL xuất bản phải bắt đầu bằng http:// hoặc https://.'
  if (draft.notes.length > 2000) errors.notes = 'Ghi chú tối đa 2000 ký tự.'
  return errors
}

export function validateRejectNote(note: string): string {
  if (!note.trim()) return 'Từ chối cần ghi chú duyệt nêu rõ lý do.'
  if (note.length > 2000) return 'Ghi chú duyệt tối đa 2000 ký tự.'
  return ''
}

const cleared = (value: string) => (value.trim() ? value.trim() : null)

/** Build the PATCH payload: only fields the operator actually changed, always
 * carrying the latest expected_updated_at for optimistic concurrency. Never
 * includes server-owned immutable fields (identity, evidence, provenance). */
export function buildDeliveryUpdate(delivery: Delivery, draft: DeliveryMetadataDraft): Record<string, unknown> {
  const payload: Record<string, unknown> = { expected_updated_at: delivery.updated_at }
  if (draft.title.trim() !== delivery.title) payload.title = draft.title.trim()
  if ((draft.description || null) !== (delivery.description || null)) payload.description = cleared(draft.description) ? draft.description : null
  const tags = parseTagsInput(draft.tagsText)
  if (JSON.stringify(tags) !== JSON.stringify(delivery.tags || [])) payload.tags = tags
  if (cleared(draft.channel) !== (delivery.channel || null)) payload.channel = cleared(draft.channel)
  if (cleared(draft.language) !== (delivery.language || null)) payload.language = cleared(draft.language)
  if (inputToIso(draft.scheduled_for) !== (delivery.scheduled_for || null)) payload.scheduled_for = inputToIso(draft.scheduled_for)
  if (cleared(draft.published_url) !== (delivery.published_url || null)) payload.published_url = cleared(draft.published_url)
  if (draft.notes !== (delivery.notes || '')) payload.notes = draft.notes
  return payload
}

/** date inputs ('YYYY-MM-DD') → ISO-8601 with timezone offset for the backend
 * `from`/`to` filters; an invalid value is reported instead of silently
 * dropping the filter (which would broaden the query). */
export function dateRangeParams(from: string, to: string): { date_from?: string; date_to?: string; invalid: boolean } {
  const parse = (value: string, end: boolean): string | undefined | null => {
    if (!value) return null
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return undefined
    const date = new Date(end ? `${value}T23:59:59` : `${value}T00:00:00`)
    return Number.isNaN(date.getTime()) ? undefined : date.toISOString()
  }
  const dateFrom = parse(from, false)
  const dateTo = parse(to, true)
  return {
    date_from: dateFrom || undefined,
    date_to: dateTo || undefined,
    invalid: dateFrom === undefined || dateTo === undefined,
  }
}
