import type { Scope } from './CleanupPreview'
export const CLEANUP_SESSION = 'production.intermediate-cleanup.pending.v1'
export type PendingCleanup = { manage_jobs?: boolean; policy_id?: string; resolved_job_ids?: string[]; id: string; scope: Scope; preview_fingerprint: string; candidate_fingerprint?: string; phase: 'PREPARING' | 'EXECUTING' | 'KNOWN' }
function records(): PendingCleanup[] {
  const raw = localStorage.getItem(CLEANUP_SESSION)
  if (!raw) return []
  const parsed = JSON.parse(raw)
  const values: PendingCleanup[] = Array.isArray(parsed) ? parsed : [parsed] // Existing receipts survive upgrade.
  for (const value of values) {
    if (!value || !/^[a-f0-9-]{36}$/.test(value.id) || !/^[a-f0-9]{64}$/.test(value.preview_fingerprint) || !value.scope || !['PREPARING','EXECUTING','KNOWN'].includes(value.phase)) throw new Error('Invalid recovery evidence')
    if (value.resolved_job_ids && (!Array.isArray(value.resolved_job_ids) || value.resolved_job_ids.some(id => typeof id !== 'string'))) throw new Error('Invalid scope evidence')
  }
  return values
}
export function hasCleanupReceipt() { try { return records().length > 0 } catch { return true } }
export function readCleanupReceipt(scope?: Scope | null, ids?: string[]): PendingCleanup | null {
  return records().find(record => {
    if (!scope) return true
    if ('input_batch_id' in scope && 'input_batch_id' in record.scope && scope.input_batch_id === record.scope.input_batch_id) return true
    const owned = record.resolved_job_ids || ('job_ids' in record.scope ? record.scope.job_ids : null)
    const selected = ids || ('job_ids' in scope ? scope.job_ids : null)
    // Legacy receipts with no authoritative expanded scope remain conservative.
    return !owned || !selected || owned.some(id => selected.includes(id))
  }) || null
}
export function saveCleanupReceipt(value: PendingCleanup) {
  const remaining = records().filter(record => record.id !== value.id)
  localStorage.setItem(CLEANUP_SESSION, JSON.stringify([...remaining, value]))
}
export function removeCleanupReceipt(id: string) {
  const remaining = records().filter(record => record.id !== id)
  if (remaining.length) localStorage.setItem(CLEANUP_SESSION, JSON.stringify(remaining))
  else localStorage.removeItem(CLEANUP_SESSION)
}
