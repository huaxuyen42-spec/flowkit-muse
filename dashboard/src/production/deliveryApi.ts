import { fetchAPI } from '../api/client'
import type {
  Delivery, DeliveryBulkReport, DeliveryDetail, DeliveryFilters, DeliveryList,
  DeliverySummary, JobDeliveryState,
} from './types'

/* Task 12D frontend client for the Task 12C delivery APIs (§14).
 * Responses are parsed strictly — malformed payloads fail closed instead of
 * rendering half-trusted state. No host paths and no canonical-media bytes
 * flow through here: finals stay on the confined /api/production/assets route. */

export const DELIVERY_STATUSES = ['IN_REVIEW', 'APPROVED', 'REJECTED', 'PUBLISHED', 'ARCHIVED'] as const
const ORIENTATIONS = ['HORIZONTAL', 'VERTICAL'] as const
const FORMAT_HINTS = ['SHORT', 'LONG'] as const
const isObject = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value)
const text = (value: unknown): value is string => typeof value === 'string'
const nullableText = (value: unknown) => value === null || text(value)
const number = (value: unknown) => typeof value === 'number' && Number.isFinite(value) && value > 0
const nonNegative = (value: unknown) => typeof value === 'number' && Number.isFinite(value) && value >= 0
const oneOf = <T extends readonly string[]>(value: unknown, choices: T): value is T[number] => typeof value === 'string' && (choices as readonly string[]).includes(value)
const malformed = (where: string): never => { throw new Error(`Phản hồi ${where} không hợp lệ; dữ liệu không được hiển thị để tránh kết luận an toàn sai.`) }

function validDelivery(value: unknown): value is Record<string, unknown> {
  if (!isObject(value) || !text(value.id) || !text(value.job_id) || !text(value.final_asset_id) || !text(value.final_sha256)) return false
  if (!number(value.final_size_bytes) || !number(value.final_duration) || !number(value.final_width) || !number(value.final_height) || !number(value.final_fps)) return false
  if (typeof value.audio_present !== 'boolean') return false
  if (!oneOf(value.orientation, ORIENTATIONS) || !text(value.material) || !text(value.flowkit_project_id)) return false
  if (typeof value.clip_count !== 'number' || !Number.isInteger(value.clip_count) || value.clip_count < 1) return false
  if (!text(value.title) || !Array.isArray(value.tags) || !value.tags.every(text)) return false
  if (!nullableText(value.description) || !nullableText(value.channel) || !nullableText(value.language) || !nullableText(value.scheduled_for) || !nullableText(value.published_url) || !nullableText(value.review_note) || !nullableText(value.notes)) return false
  if (!oneOf(value.status, DELIVERY_STATUSES) || !nullableText(value.previous_status)) return false
  if (!text(value.job_created_at) || !text(value.created_at) || !text(value.updated_at)) return false
  if (!nullableText(value.reviewed_at) || !nullableText(value.published_at) || !nullableText(value.archived_at)) return false
  if (!oneOf(value.format_hint, FORMAT_HINTS) || !text(value.file_url)) return false
  if (value.preset_id !== null && !text(value.preset_id)) return false
  if (value.preset_name_at_creation !== null && !text(value.preset_name_at_creation)) return false
  return true
}

function validDetail(value: unknown): value is Record<string, unknown> {
  return validDelivery(value) && text(value.download_url) && text(value.job_url)
    && (value.batch_url === null || text(value.batch_url)) && text(value.suggested_title)
}

export function parseDeliverySummary(value: unknown): DeliverySummary {
  if (!isObject(value) || !nonNegative(value.total) || !nonNegative(value.total_bytes) || !isObject(value.by_status)) return malformed('tóm tắt giao hàng')
  const byStatus = value.by_status
  for (const status of DELIVERY_STATUSES) {
    const entry = byStatus[status]
    if (!isObject(entry) || !nonNegative(entry.count) || !nonNegative(entry.bytes)) return malformed('tóm tắt giao hàng')
  }
  return value as unknown as DeliverySummary
}

export function parseDelivery(value: unknown): Delivery {
  if (!validDelivery(value)) malformed('mục giao hàng')
  return value as unknown as Delivery
}

export function parseDeliveryDetail(value: unknown): DeliveryDetail {
  if (!validDetail(value)) malformed('chi tiết giao hàng')
  return value as unknown as DeliveryDetail
}

export function parseDeliveryList(value: unknown): DeliveryList {
  if (!isObject(value) || !nonNegative(value.total) || typeof value.limit !== 'number' || !Number.isInteger(value.limit) || value.limit < 1
    || typeof value.offset !== 'number' || !Number.isInteger(value.offset) || value.offset < 0
    || !Array.isArray(value.items) || !value.items.every(validDelivery) || !isObject(value.by_status)) return malformed('danh sách giao hàng')
  const byStatus = value.by_status
  for (const status of DELIVERY_STATUSES) {
    const entry = byStatus[status]
    if (!nonNegative(entry)) return malformed('danh sách giao hàng')
  }
  return value as unknown as DeliveryList
}

const SKIP_REASON = /^[A-Z][A-Z0-9_]{1,39}$/
const isSkipReason = (value: unknown): value is string => typeof value === 'string' && SKIP_REASON.test(value)

/** Task 12E: the job helper answers eligibility + persisted delivery for one job.
 * `delivery` is rendered from the same strict shape as every other delivery. */
export function parseJobDelivery(value: unknown): JobDeliveryState {
  if (!isObject(value) || !text(value.job_id) || typeof value.eligible !== 'boolean') return malformed('trạng thái giao hàng của video')
  if (!nullableText(value.reason) || (value.reason !== null && !isSkipReason(value.reason))) return malformed('trạng thái giao hàng của video')
  if (value.delivery_id !== null && !text(value.delivery_id)) return malformed('trạng thái giao hàng của video')
  if (value.delivery_status !== null && !oneOf(value.delivery_status, DELIVERY_STATUSES)) return malformed('trạng thái giao hàng của video')
  if (!('delivery' in value)) return malformed('trạng thái giao hàng của video')
  const delivery = value.delivery === null ? null : parseDelivery(value.delivery)
  if (delivery && (delivery.id !== value.delivery_id || delivery.status !== value.delivery_status || delivery.job_id !== value.job_id)) return malformed('trạng thái giao hàng của video')
  if (!delivery && (value.delivery_id !== null || value.delivery_status !== null)) return malformed('trạng thái giao hàng của video')
  return value as unknown as JobDeliveryState
}

/** Task 12E: bulk intake report `{created, existing, skipped}` — per-item reason
 * tokens only, so no raw internal error text can ever reach the operator screen. */
export function parseBulkReport(value: unknown): DeliveryBulkReport {
  if (!isObject(value) || !Array.isArray(value.created) || !Array.isArray(value.existing) || !Array.isArray(value.skipped)) return malformed('kết quả gửi hàng loạt')
  const created = value.created.map(entry => parseDelivery(entry))
  const existing = value.existing.map(entry => parseDelivery(entry))
  const skipped = value.skipped.map(entry => {
    if (!isObject(entry) || !text(entry.job_id) || !isSkipReason(entry.reason)) return malformed('kết quả gửi hàng loạt')
    return { job_id: entry.job_id, reason: entry.reason }
  })
  return { created, existing, skipped }
}

/** fetchAPI reports failures as `API <status>: <body>`; decode the Task 12C
 * error contract `{detail: {code, message}}` out of that message. */
export function deliveryErrorCode(error: unknown): { status: number; code: string; message: string } {
  const match = error instanceof Error ? error.message.match(/^API (\d{3}): ([\s\S]*)$/) : null
  if (!match) return { status: 0, code: '', message: '' }
  const status = Number(match[1])
  try {
    const detail = (JSON.parse(match[2]) as { detail?: unknown }).detail
    if (isObject(detail) && text(detail.code)) return { status, code: detail.code, message: text(detail.message) ? detail.message : '' }
    if (Array.isArray(detail)) return { status, code: 'VALIDATION_ERROR', message: match[2] }
  } catch { /* non-JSON body: fall through to the raw message */ }
  return { status, code: '', message: match[2] }
}

/** DELETE needs its own path: fetchAPI unconditionally parses JSON, while the
 * metadata-only delete endpoint answers 204 with no body. */
async function deleteRequest(path: string): Promise<void> {
  const res = await fetch(path, { method: 'DELETE' })
  if (!res.ok) {
    const err = await res.text().catch(() => res.statusText)
    throw new Error(`API ${res.status}: ${err}`)
  }
}

function queryWith(filters: DeliveryFilters, extra?: Record<string, string>) {
  const query = new URLSearchParams()
  if (filters.status) query.set('status', filters.status)
  if (filters.preset_id) query.set('preset_id', filters.preset_id)
  if (filters.material) query.set('material', filters.material)
  if (filters.orientation) query.set('orientation', filters.orientation)
  if (filters.search) query.set('search', filters.search)
  if (filters.date_from) query.set('from', filters.date_from)
  if (filters.date_to) query.set('to', filters.date_to)
  for (const [key, value] of Object.entries(extra || {})) if (value) query.set(key, value)
  return query
}

export const deliveryAPI = {
  summary: () => fetchAPI<unknown>('/api/production/deliveries/summary').then(parseDeliverySummary),
  /** Task 12E job helper: eligibility + persisted delivery, never creates anything. */
  jobDelivery: (jobId: string) => fetchAPI<unknown>(`/api/production/jobs/${encodeURIComponent(jobId)}/delivery`).then(parseJobDelivery),
  /** Idempotent single intake; the caller supplies (and reuses on retry) the key. */
  create: (jobId: string, idempotencyKey: string) =>
    fetchAPI<unknown>('/api/production/deliveries', { method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify({ job_id: jobId }) }).then(parseDelivery),
  /** Idempotent bulk intake; one key per request body (≤50 job ids per Task 12C). */
  bulkCreate: (jobIds: string[], idempotencyKey: string) =>
    fetchAPI<unknown>('/api/production/deliveries/bulk', { method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify({ job_ids: jobIds }) }).then(parseBulkReport),
  list: (filters: DeliveryFilters, limit: number, offset: number) =>
    fetchAPI<unknown>(`/api/production/deliveries?${queryWith(filters, { limit: String(limit), offset: String(offset) })}`).then(parseDeliveryList),
  detail: (id: string) => fetchAPI<unknown>(`/api/production/deliveries/${encodeURIComponent(id)}`).then(parseDeliveryDetail),
  update: (id: string, body: Record<string, unknown>) =>
    fetchAPI<unknown>(`/api/production/deliveries/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }).then(parseDelivery),
  publish: (id: string, body: Record<string, unknown>) =>
    fetchAPI<unknown>(`/api/production/deliveries/${encodeURIComponent(id)}/publish`, { method: 'POST', body: JSON.stringify(body) }).then(parseDelivery),
  archive: (id: string, expectedUpdatedAt: string) =>
    fetchAPI<unknown>(`/api/production/deliveries/${encodeURIComponent(id)}/archive`, { method: 'POST', body: JSON.stringify({ expected_updated_at: expectedUpdatedAt }) }).then(parseDelivery),
  restore: (id: string, expectedUpdatedAt: string) =>
    fetchAPI<unknown>(`/api/production/deliveries/${encodeURIComponent(id)}/archive?expected_updated_at=${encodeURIComponent(expectedUpdatedAt)}`, { method: 'DELETE' }).then(parseDelivery),
  remove: (id: string) => deleteRequest(`/api/production/deliveries/${encodeURIComponent(id)}`),
}

/** Manifest export deep-links the Task 12C export endpoint with the current
 * filter set (no limit/offset: the backend exports the whole filtered set). */
export function deliveryExportUrl(filters: DeliveryFilters, format: 'json' | 'csv'): string {
  return `/api/production/deliveries/export?${queryWith(filters, { format })}`
}
