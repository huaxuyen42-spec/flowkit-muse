import { fetchAPI } from '../api/client'
import type {
  CleanupDecision, CleanupDryRun, CleanupDryRunList, CleanupInventoryPage,
  CleanupPolicyOverrides, CleanupStorageSummary,
} from './types'

const decisions: CleanupDecision[] = ['PROTECTED', 'CANDIDATE', 'UNKNOWN']
const resultStatuses = ['PENDING', 'DELETED', 'ALREADY_ABSENT', 'SKIPPED_PROTECTED', 'SKIPPED_CHANGED', 'FAILED_RETRYABLE', 'FAILED_TERMINAL'] as const
const ownerTypes = ['PRODUCTION_JOB', 'PRODUCTION_INPUT_BATCH', 'PRODUCTION_PRESET'] as const
const candidateClasses = ['OWNER_CONFINED_ORPHAN_REFERENCE', 'SUPERSEDED_OWNER_FILE', 'MATERIALIZED_INPUT_ASSET', 'TERMINAL_INPUT_PLAN_METADATA', 'REPLACED_PRESET_KOL', 'SCOPED_JOB_FILE', 'COMPLETED_INTERMEDIATE'] as const
const lifecycles = ['PLANNING', 'READY', 'EXECUTING', 'COMPLETED', 'COMPLETED_WITH_ERRORS', 'FAILED', 'STALE'] as const
const isObject = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value)
const text = (value: unknown) => typeof value === 'string'
const nullableText = (value: unknown) => value === null || text(value)
const number = (value: unknown) => typeof value === 'number' && Number.isFinite(value) && value >= 0
const oneOf = <T extends readonly string[]>(value: unknown, choices: T): value is T[number] => typeof value === 'string' && choices.includes(value as T[number])
const malformed = (where: string): never => { throw new Error(`Phản hồi ${where} không hợp lệ; dữ liệu không được hiển thị để tránh kết luận an toàn sai.`) }

function validPolicy(value: unknown) {
  if (!isObject(value) || !text(value.policy_id) || !text(value.name) || !text(value.description) || !Array.isArray(value.enabled_candidate_classes) || !isObject(value.minimum_ages)) return false
  if (!value.enabled_candidate_classes.length || value.enabled_candidate_classes.some(item => !oneOf(item, candidateClasses))) return false
  const ages = value.minimum_ages
  return value.enabled_candidate_classes.every(item => Number.isInteger(ages[item as string]) && number(ages[item as string]))
}
function validTotals(value: unknown) {
  if (!isObject(value) || !number(value.total_count) || !number(value.total_bytes) || !isObject(value.by_decision)) return false
  const totals = value.by_decision
  if (!decisions.every(decision => { const total = totals[decision]; return isObject(total) && number(total.count) && number(total.bytes) })) return false
  const group = (g: unknown) => g === undefined || (isObject(g) && Object.values(g).every(total => isObject(total) && number((total as Record<string, unknown>).count) && number((total as Record<string, unknown>).bytes)))
  return group(value.by_owner_type) && group(value.by_reason) && group(value.by_candidate_class)
}
function validItem(value: unknown) {
  return isObject(value) && text(value.id) && oneOf(value.owner_type, ownerTypes) && text(value.owner_id) && nullableText(value.record_type) && nullableText(value.record_id) && nullableText(value.relative_path) && text(value.expected_root) && text(value.reason_code) && oneOf(value.decision, decisions) && (value.observed_size === null || number(value.observed_size)) && (value.observed_sha256 === null || text(value.observed_sha256)) && (value.observed_mtime_ns === null || number(value.observed_mtime_ns)) && (value.source_updated_at === null || text(value.source_updated_at)) && isObject(value.source_evidence) && (value.candidate_class === undefined || value.candidate_class === null || oneOf(value.candidate_class, candidateClasses)) && (value.age_days === undefined || value.age_days === null || number(value.age_days))
}
function validReceiptItem(value: unknown) {
  return isObject(value) && text(value.id) && Number.isInteger(value.position) && oneOf(value.owner_type, ownerTypes) && text(value.owner_id) && nullableText(value.record_type) && nullableText(value.record_id) && text(value.expected_root) && nullableText(value.relative_path) && (value.expected_size === null || number(value.expected_size)) && (value.expected_sha256 === null || text(value.expected_sha256)) && oneOf(value.result_status, resultStatuses) && number(value.actual_reclaimed_bytes) && Number.isInteger(value.attempts) && nullableText(value.error_code) && nullableText(value.error)
}
function validReceipt(value: unknown) {
  return isObject(value) && oneOf(value.action, ['execute', 'retry'] as const) && text(value.executed_at) && number(value.deleted_count) && number(value.deleted_bytes) && number(value.already_absent_count) && number(value.skipped_protected_count) && number(value.skipped_changed_count) && number(value.failed_retryable_count) && number(value.failed_terminal_count) && number(value.pending_count) && Array.isArray(value.items) && value.items.every(validReceiptItem)
}
function validRun(value: unknown, detail: boolean) {
  if (!isObject(value) || !text(value.id) || !oneOf(value.lifecycle, lifecycles) || !validPolicy(value.policy_snapshot) || !text(value.scan_started_at) || !nullableText(value.scan_completed_at) || !nullableText(value.candidate_fingerprint) || !number(value.candidate_count) || !number(value.protected_count) || !number(value.unknown_count) || !number(value.candidate_bytes) || !number(value.protected_bytes) || !text(value.created_at) || !text(value.updated_at) || !validTotals(value.totals)) return false
  if (value.receipt !== undefined && value.receipt !== null && !validReceipt(value.receipt)) return false
  return !detail || (Array.isArray(value.items) && value.items.every(validItem))
}

export function parseStorageSummary(value: unknown): CleanupStorageSummary {
  if (!isObject(value) || !validPolicy(value.policy) || !validTotals(value)) malformed('tóm tắt lưu trữ')
  return value as unknown as CleanupStorageSummary
}
export function parseInventory(value: unknown): CleanupInventoryPage {
  if (!isObject(value) || !validPolicy(value.policy) || !number(value.total) || !number(value.limit) || !number(value.offset) || !Array.isArray(value.items) || !value.items.every(validItem)) malformed('danh sách lưu trữ')
  return value as unknown as CleanupInventoryPage
}
export function parseDryRun(value: unknown): CleanupDryRun {
  if (!validRun(value, true)) malformed('chi tiết dry run')
  return value as CleanupDryRun
}
export function parseDryRunList(value: unknown): CleanupDryRunList {
  if (!isObject(value) || !number(value.total) || !number(value.limit) || !number(value.offset) || !Array.isArray(value.items) || !value.items.every(item => validRun(item, false))) malformed('lịch sử dry run')
  return value as unknown as CleanupDryRunList
}

export const storageAPI = {
  summary: () => fetchAPI<unknown>('/api/production/storage/summary').then(parseStorageSummary),
  inventory: (filters: { decision?: string; owner_type?: string; reason_code?: string; candidate_class?: string; limit: number; offset: number }) => {
    const query = new URLSearchParams({ limit: String(filters.limit), offset: String(filters.offset) })
    if (filters.decision) query.set('decision', filters.decision)
    if (filters.owner_type) query.set('owner_type', filters.owner_type)
    if (filters.reason_code?.trim()) query.set('reason_code', filters.reason_code.trim())
    if (filters.candidate_class) query.set('candidate_class', filters.candidate_class)
    return fetchAPI<unknown>(`/api/production/storage/candidates?${query}`).then(parseInventory)
  },
  createDryRun: (policyId: string, overrides: CleanupPolicyOverrides, idempotencyKey: string) => fetchAPI<unknown>('/api/production/cleanup/dry-runs', { method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify({ policy_id: policyId, overrides }) }).then(parseDryRun),
  dryRuns: () => fetchAPI<unknown>('/api/production/cleanup/dry-runs?limit=50&offset=0').then(parseDryRunList),
  dryRun: (id: string) => fetchAPI<unknown>(`/api/production/cleanup/dry-runs/${encodeURIComponent(id)}`).then(parseDryRun),
  executeDryRun: (id: string, candidateFingerprint: string, idempotencyKey: string) => fetchAPI<unknown>(`/api/production/cleanup/dry-runs/${encodeURIComponent(id)}/execute`, { method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify({ candidate_fingerprint: candidateFingerprint }) }).then(parseDryRun),
  retryDryRun: (id: string, candidateFingerprint: string, idempotencyKey: string) => fetchAPI<unknown>(`/api/production/cleanup/dry-runs/${encodeURIComponent(id)}/retry`, { method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify({ candidate_fingerprint: candidateFingerprint }) }).then(parseDryRun),
}
