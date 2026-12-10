import type { Scope } from './CleanupPreview'
import { fetchAPI } from '../api/client'

/**
 * Task 14B — batch-deletion client: preview AND execute.
 *
 * It resolves canonical batch membership, asks the existing cleanup engine for
 * a non-persisting dry-run preview, and — only after an explicit user confirm —
 * REUSES the existing cleanup v2 engine: prepare (confirmed preview fingerprint
 * + Idempotency-Key) then execute (the run's candidate fingerprint). Per-batch
 * operations are independent (not one atomic transaction) and there is NO
 * automatic retry — an uncertain/lost response is reconciled with a GET-only
 * check. A raw DELETE is never issued. Blocked batches cannot be executed.
 */

/** One job row of the universal (`manage_jobs`) cleanup preview. Mirrors the
 * output of agent/services/production_cleanup_universal.py; every field is
 * optional and rendered defensively so the UI never fabricates a result. */
export interface BatchDeletePreviewJob {
  job_id: string
  name?: string
  status?: string
  /** COMPLETED jobs are archived (final retained); others are removed. */
  action?: 'ARCHIVE_COMPLETED' | 'DELETE_JOB' | string
  decision?: 'ELIGIBLE' | 'BLOCKED' | string
  reason?: string | null
  inactivity?: 'ACTIVE' | 'LOCAL_FENCE' | string
  remote_may_continue?: boolean
  /** Present (non-null) only when the backend verified a retained Final MP4. */
  preserved_final?: unknown | null
  candidates?: unknown[]
  exclusions?: { relative_path?: string | null; reason?: string }[]
}

export interface BatchDeletePreviewScopeBatch { id: string; name: string; job_ids: string[] }

export interface CleanupDecisionBucket { count: number; bytes: number }

export interface BatchDeletePreview {
  /** Preview snapshot fingerprint (preview-only runs are NOT persisted). */
  fingerprint?: string
  version?: string
  batch_action?: string
  coverage_complete?: boolean
  lifecycle?: string
  scan_completed_at?: string | null
  scope?: {
    job_ids?: string[]
    selected_job_ids?: string[]
    input_batch_ids?: string[]
    batches?: BatchDeletePreviewScopeBatch[]
  }
  summary?: { directly_selected_jobs?: number; expanded_batches?: number; remote_uncertain_jobs?: number; candidate_bytes?: number; candidate_count?: number }
  batch_exclusions?: { relative_path?: string | null; reason?: string }[]
  jobs?: BatchDeletePreviewJob[]
  candidate_count?: number
  protected_count?: number
  unknown_count?: number
  candidate_bytes?: number
  protected_bytes?: number
  totals?: { total_count?: number; total_bytes?: number; by_decision?: Record<string, CleanupDecisionBucket> }
}

interface BatchGroupDetail { jobs?: { id: string }[] }

/**
 * Resolve the authoritative member job ids of a user-defined batch using the
 * existing canonical Batch Center detail endpoint. Membership is never inferred
 * from names, visible job counts, or the loaded list.
 */
export async function resolveBatchJobIds(kind: string, id: string): Promise<string[]> {
  const group = await fetchAPI<BatchGroupDetail>(
    `/api/production/batch-center/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`,
  )
  return (group.jobs ?? []).map(job => job.id).filter((value): value is string => typeof value === 'string' && value.length > 0)
}

/**
 * Build the request scope. The scope sent to PREVIEW and to PREPARE must be
 * byte-identical, or the backend rejects the confirmed fingerprint — so both
 * paths construct it here and nowhere else.
 */
export function buildScope(jobIds: string[], inputBatchId?: string): Scope {
  // API accepts exactly one scope. Input plans are expanded by the backend.
  return inputBatchId ? { input_batch_id: inputBatchId } : { job_ids: jobIds }
}

/**
 * READ-ONLY cleanup preview. Sends `scope` + `manage_jobs:true` WITHOUT a
 * `preview_fingerprint` and WITHOUT an `Idempotency-Key` header — the existing
 * engine treats exactly this shape as a non-persisting dry run (confirmed by
 * tests/unit/test_production_cleanup_unified.py). Passing a fingerprint +
 * idempotency key is what PREPARES a real run (see `prepareBatchDeletion`).
 */
export async function previewBatchDeletion(jobIds: string[], inputBatchId?: string): Promise<BatchDeletePreview> {
  return fetchAPI<BatchDeletePreview>('/api/production/cleanup/dry-runs', {
    method: 'POST',
    body: JSON.stringify({ scope: buildScope(jobIds, inputBatchId), manage_jobs: true }),
  })
}

/** Per-job outcome inside an execute receipt. */
export interface CleanupJobResult { job_id: string; name?: string; action?: string; outcome?: string }
/** Durable receipt returned after an execute/retry. */
export interface CleanupReceipt {
  management_complete?: boolean
  deleted_bytes?: number
  job_results?: CleanupJobResult[]
  residual_files?: { relative_path?: string | null; reason?: string }[]
}
/** One persisted cleanup run (prepare / execute / reconcile response). */
export interface CleanupRun {
  id: string
  lifecycle?: string
  candidate_fingerprint?: string
  can_resume?: boolean
  receipt?: CleanupReceipt | null
  items?: { result_status?: string }[]
  totals?: unknown
}

/**
 * Task 14B — PREPARE a real, persisted cleanup run. This is the FIRST persisting
 * step and is only ever called after the user explicitly confirms. Sending the
 * confirmed `preview_fingerprint` plus an `Idempotency-Key` is exactly what the
 * existing v2 engine treats as "prepare"; a lost response safely replays to the
 * same run (never a second deletion). We never issue a raw DELETE.
 */
export async function prepareBatchDeletion(
  jobIds: string[], inputBatchId: string | undefined, previewFingerprint: string, idempotencyKey: string,
): Promise<CleanupRun> {
  return fetchAPI<CleanupRun>('/api/production/cleanup/dry-runs', {
    method: 'POST',
    headers: { 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ scope: buildScope(jobIds, inputBatchId), manage_jobs: true, preview_fingerprint: previewFingerprint }),
  })
}

/**
 * Task 14B — EXECUTE a persisted cleanup run. The confirmation fingerprint must
 * equal the run's candidate fingerprint; the backend revalidates every file
 * identity and live writer/output lease before any unlink. No automatic retry.
 */
export async function executeBatchCleanup(runId: string, candidateFingerprint: string, idempotencyKey: string): Promise<CleanupRun> {
  return fetchAPI<CleanupRun>(`/api/production/cleanup/dry-runs/${encodeURIComponent(runId)}/execute`, {
    method: 'POST',
    headers: { 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ candidate_fingerprint: candidateFingerprint }),
  })
}

/**
 * GET-only reconciliation after an uncertain / lost execute response. Never
 * sends a delete; used to recover the durable receipt and resume state.
 */
export async function getCleanupRun(runId: string): Promise<CleanupRun> {
  return fetchAPI<CleanupRun>(`/api/production/cleanup/dry-runs/${encodeURIComponent(runId)}`)
}
