import { useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogTitle } from '../components/ui/dialog'
import { checkedRun, settled } from './CleanupExecution'
import { hasCleanupReceipt, readCleanupReceipt, removeCleanupReceipt, saveCleanupReceipt } from './cleanupExecutionState'
import type { PendingCleanup } from './cleanupExecutionState'
import { selectionKey, type BatchSummary } from './batchCenterHelpers'
import { buildScope, executeBatchCleanup, getCleanupRun, prepareBatchDeletion, previewBatchDeletion, resolveBatchJobIds, type CleanupReceipt } from './batchDeleteApi'

type Result = { done: boolean; error?: string; residual?: boolean }

export function BatchDeletePreview({ batches, onClose, onDeleted }: { batches: BatchSummary[]; onClose: () => void; onDeleted: () => void }) {
  const [selection] = useState(() => batches.map(({ id, kind, name }) => ({ id, kind, name })))
  const [results, setResults] = useState<Record<string, Result>>({})
  const [busy, setBusy] = useState(false)
  const [started, setStarted] = useState(false)
  const [recoveryError, setRecoveryError] = useState('')
  const sending = useRef(false)
  const confirmed = useRef(false)
  const pendingRuns = useRef<Record<string, PendingCleanup>>({})
  const [pending, setPending] = useState(hasCleanupReceipt)

  function accept(run: ReturnType<typeof checkedRun>, record: PendingCleanup): Result {
    if (settled(run) && run.lifecycle === 'COMPLETED' && run.receipt?.management_complete === true) {
      removeCleanupReceipt(record.id)
      onDeleted()
      return { done: true, residual: !!(run.receipt as CleanupReceipt).residual_files?.length }
    }
    return { done: false, error: 'Chưa xác nhận xóa xong; cần đối soát.' }
  }

  async function confirm() {
    if (sending.current || confirmed.current) return
    // Snapshot exact batch identities once. Later refresh/selection changes cannot expand it.
    const snapshot = selection.map(batch => ({ ...batch }))
    confirmed.current = true
    sending.current = true
    setStarted(true); setBusy(true)
    try {
      for (const batch of snapshot) {
        const key = selectionKey(batch)
        let record: PendingCleanup | null = null
        try {
          const inputBatchId = ['AUTO', 'PHASED', 'HYBRID'].includes(batch.kind) ? batch.id : undefined
          // Recover an earlier submission before resolving a possibly deleted input batch.
          record = inputBatchId ? readCleanupReceipt(buildScope([], inputBatchId), []) : null
          if (!record) {
            const jobIds = await resolveBatchJobIds(batch.kind, batch.id)
            record = readCleanupReceipt(buildScope(jobIds, inputBatchId), jobIds)
            if (!record) {
              const preview = await previewBatchDeletion(jobIds, inputBatchId)
              if (!preview.fingerprint || preview.coverage_complete !== true || !preview.jobs || (!preview.jobs.length && !inputBatchId) || preview.jobs.some(job => job.decision !== 'ELIGIBLE')) {
                throw new Error('Không xác minh được phạm vi xóa.')
              }
              record = { id: crypto.randomUUID(), manage_jobs: true, policy_id: 'unified-job-cleanup-v2', phase: 'PREPARING',
                preview_fingerprint: preview.fingerprint, scope: buildScope(jobIds, inputBatchId), resolved_job_ids: preview.scope?.job_ids }
              pendingRuns.current[key] = record
              // Persist before either mutation. Lost responses must never trigger a resend.
              saveCleanupReceipt(record)
              const run = checkedRun(await prepareBatchDeletion(jobIds, inputBatchId, preview.fingerprint, record.id), record)
              if (run.lifecycle !== 'READY') throw new Error('Not ready')
              record = { ...record, phase: 'EXECUTING', candidate_fingerprint: run.candidate_fingerprint! }
              pendingRuns.current[key] = record
              saveCleanupReceipt(record)
              const done = checkedRun(await executeBatchCleanup(run.id, run.candidate_fingerprint!, crypto.randomUUID()), record)
              const result = accept(done, record)
              setResults(previous => ({ ...previous, [key]: result }))
              continue
            }
          }
          pendingRuns.current[key] = record
          const result = accept(checkedRun(await getCleanupRun(record.id), record), record)
          setResults(previous => ({ ...previous, [key]: result }))
        } catch {
          setResults(previous => ({ ...previous, [key]: { done: false, error: record
            ? 'Kết quả chưa rõ; cần đối soát, không gửi lại xóa.'
            : 'Chưa xóa được lô. Không lấy được phạm vi hoặc bằng chứng an toàn.' } }))
        }
      }
    } finally {
      sending.current = false; setBusy(false); setPending(hasCleanupReceipt())
    }
  }

  async function reconcile() {
    if (sending.current) return
    sending.current = true; setBusy(true); setRecoveryError('')
    try {
      for (const [key, record] of Object.entries(pendingRuns.current)) {
        if (results[key]?.done) continue
        try {
          const result = accept(checkedRun(await getCleanupRun(record.id), record), record)
          setResults(previous => ({ ...previous, [key]: result }))
        } catch {
          setRecoveryError('Chưa đối soát được kết quả. Không gửi lại thao tác xóa.')
        }
      }
    } catch { setRecoveryError('Chưa đối soát được kết quả. Không gửi lại thao tác xóa.') }
    finally { sending.current = false; setBusy(false); setPending(hasCleanupReceipt()) }
  }

  const count = selection.length
  const deleted = selection.filter(batch => results[selectionKey(batch)]?.done).length
  return <Dialog open onOpenChange={open => { if (!open && !sending.current) onClose() }}>
    <DialogContent showCloseButton={false} aria-busy={busy}>
      <DialogTitle>{started ? `Đã xóa ${deleted}/${count} lô` : `Xóa ${count} lô đã chọn?`}</DialogTitle>
      <DialogDescription>{started ? (busy ? 'Đang xử lý…' : 'Đã xử lý các lô đã chọn.')
        : 'Các lô và toàn bộ dữ liệu sản xuất liên quan sẽ bị xóa vĩnh viễn. Final MP4 hợp lệ (nếu có) vẫn được giữ.'}</DialogDescription>
      {started && <div role="status" className="max-h-48 overflow-y-auto">{selection.map(batch => {
        const result = results[selectionKey(batch)]
        return result?.error ? <p key={selectionKey(batch)}>{batch.name} ({batch.id}): {result.error}</p>
          : result?.residual ? <p key={selectionKey(batch)}>{batch.name}: Đã xóa lô; còn file được giữ vì an toàn hoặc không xóa được.</p> : null
      })}</div>}
      {recoveryError && <p role="alert">{recoveryError}</p>}
      <DialogFooter>
        {started && pending && <Button variant="outline" disabled={busy} onClick={() => void reconcile()}>Đối soát</Button>}
        <Button variant="outline" disabled={busy} onClick={onClose}>{started ? 'Đóng' : 'Hủy'}</Button>
        {!started && <Button disabled={busy || !count} onClick={() => void confirm()}>Xóa {count} lô</Button>}
      </DialogFooter>
    </DialogContent>
  </Dialog>
}
