import { Play, Pause } from 'lucide-react'
import { ClipPreview } from './ClipPreview'
import { clipRatio, previewReady } from './clipPreviewController'
import './clipPreview.css'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { fetchAPI } from '../api/client'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '../components/ui/dialog'
import { AutoRetryControls } from './AutoRetryControls'
import { PhasedVideoDelete } from './PhasedVideoDelete'
import { PhasedPauseButton, usePhasedPauseState } from './PhasedPauseControls'
import { autoRetryLabel, autoRetryState } from './autoRetryHelpers'
import { flowTargetError } from './autoBatchHelpers'
import { vidsAPI } from './api'
import { hybridActionBlock, hybridClipState, hybridQueuedTask, vidsErrorPresentation, workerHeadline } from './phasedReviewHelpers'
import type { VidsBulkRetrySummary, VidsSchedulerState } from './types'
import './phasedReview.css'

type Version = { asset_id: string; version: number; status: string; url: string | null; prompt?: string | null; historical?: boolean }
type VidsTask = { status: string; lab_status?: string | null; lab_task_id?: string | null; error_code?: string | null; error_message?: string | null }
type Clip = { clip_id: string; name: string; position: number; status: string; selected_asset_id: string | null; block_reason: string | null; prompt?: string | null; auto_count?: number; retry_queued?: boolean; abandoned?: { at: string; operation_id: string | null; reason: string; after_seconds: number | null } | null; vids?: VidsTask | null; versions: Version[] }
type Group = { job_id: string; name: string; position: number; source_url: string; ready: boolean; clips: Clip[]; final_state?: string; review_mode?: 'AUTO' | 'PHASED' | 'HYBRID' }
type RetryOutcome = { reused?: boolean; scheduler?: { started?: boolean; running?: boolean; queued?: number } | null }
type Review = { groups: Group[]; eligible_count?: number; retry?: RetryOutcome; continue_missing?: number; unknown_video_request_ids?: string[] }
const labels: Record<string, string> = { NOT_STARTED: 'Chờ tạo', GENERATING: 'Đang tạo', READY: 'Sẵn sàng', FAILED: 'Tạo lỗi', REGENERATING: 'Đang tạo lại', UNKNOWN: 'Chưa rõ kết quả', ABANDONED: 'Đã bỏ lượt' }
export const chosenClipVersion = (clip: Clip) => {
  const ordinary = clip.versions.filter(v => !v.historical)
  return clip.versions.find(v => v.asset_id === clip.selected_asset_id) || [...ordinary].reverse().find(v => v.status === 'READY') || ordinary.at(-1)
}
// Task 03B: Hybrid reaches Final through the same admission; these states come
// from the backend final_state so the Tab-3 hint matches what is really running.
export const hybridRetryCount = (groups: Group[]) => groups.filter(g => g.final_state === 'Ghép lỗi').length
// The backend admission is bulk: one POST starts every eligible job AND re-arms
// every FAILED Final job. Hybrid therefore shows ONE count for both.
export const hybridFinalCount = (groups: Group[], eligibleCount = 0) => eligibleCount + hybridRetryCount(groups)
export function hybridFinalHint(groups: Group[]) {
  if (groups.some(g => g.final_state === 'Đang ghép')) return 'Final đang được ghép; theo dõi ở tab Video đã ghép.'
  if (groups.some(g => g.final_state === 'Ghép lỗi')) return 'Final ghép lỗi; kiểm tra lỗi từng sản phẩm rồi thử lại.'
  if (groups.length && groups.every(g => g.final_state === 'Đã hoàn thành')) return 'Tất cả sản phẩm đã ghép Final; xem ở tab Video đã ghép.'
  return 'Chưa có sản phẩm đủ clip Google Vids đã chọn để ghép Final.'
}

// Each click sends its own POST. Never retry an ambiguous network result automatically.
// An optional prompt is request-local: it rides this request only and never
// rewrites the clip's stored prompt or any historical version.
export async function requestRegenerate(base: string, jobId: string, clipId: string, prompt?: string): Promise<Review> {
  const trimmed = prompt?.trim()
  return fetchAPI<Review>(`${base}/jobs/${jobId}/clips/${clipId}/regenerate`, {
    method: 'POST',
    body: JSON.stringify(trimmed ? { prompt: trimmed } : {}),
  })
}

// Manual-retry target failures map through the shared allowlisted helper
// (autoBatchHelpers.flowTargetError); everything else keeps its existing
// message untouched.
export function targetError(cause: unknown): string {
  return flowTargetError(cause)
    ?? (cause instanceof Error ? cause.message : 'Chưa gửi được yêu cầu tạo lại.')
}

/** Google Vids errors in Vietnamese; the raw code + message stay readable in
 * "Chi tiết kỹ thuật" (collapsed <details>) — presentation only, nothing is dropped. */
function vidsError(cause: unknown, code?: string | null) {
  const { message, technical } = vidsErrorPresentation(cause, code)
  return <><span>{message}</span>{technical && <details><summary>Chi tiết kỹ thuật</summary><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{technical}</pre></details>}</>
}

export function PhasedVideoReview({ batchId, orientation, active, phased = false, onReset, onFinalizing, pauseEnabled = true }: { batchId: string; orientation: string; active: boolean; phased?: boolean; onReset?: () => void; onFinalizing?: () => void; pauseEnabled?: boolean }) {
  const pause = usePhasedPauseState(pauseEnabled ? batchId : '')
  const [preview, setPreview] = useState(false)
  const [review, setReview] = useState<Review>({ groups: [] })
  const [open, setOpen] = useState<{ job: string; clip: string; asset: string | null } | null>(null)
  const [editing, setEditing] = useState<{ job: string; clip: string } | null>(null)
  const [editPrompt, setEditPrompt] = useState('')
  const [confirmLost, setConfirmLost] = useState<{ batchId: string; ids: string[] } | null>(null)
  const [retryMax, setRetryMax] = useState(5)
  const [error, setError] = useState<ReactNode>(''), [busy, setBusy] = useState(false)
  const pending = useRef(false)
  const resetEpoch = useRef(0)
  const regenerating = useRef(0)
  const retryingClips = useRef(new Set<string>())
  // One-click regenerate: no modal/checkbox. A per-clip reason is shown if the backend refuses.
  const [regenError, setRegenError] = useState<{ clip: string; message: ReactNode } | null>(null)
  // What the last one-click really did (reused a queued task or created a new one).
  const [actionNotice, setActionNotice] = useState('')
  // After a restart: only queued tasks of this batch can be resumed; the action
  // is shown exclusively while they exist and the LAB scheduler is OFF.
  const [scheduler, setScheduler] = useState<VidsSchedulerState | null>(null)
  const [schedulerNotice, setSchedulerNotice] = useState('')
  // Max Workers of THIS batch: generations inside one profile/tab. Hot-saved:
  // a running turn picks it up before its next submission.
  const [maxWorkers, setMaxWorkers] = useState(1)
  const [savingWorkers, setSavingWorkers] = useState(false)
  const [workersNotice, setWorkersNotice] = useState<ReactNode>('')
  const base = `/api/production/input-batches/${batchId}/phased`
  const vidsPollUrl = `/api/production/input-batches/${batchId}/vids/poll`
  const reviewRef = useRef<Review>({ groups: [] })
  const hybridBatch = review.groups.some(g => g.review_mode === 'HYBRID')
  useEffect(() => {
    if (!hybridBatch || !active) return
    let alive = true
    const load = async () => {
      try {
        const value = await vidsAPI.scheduler(batchId)
        if (alive) setScheduler(value)
      } catch { if (alive) setScheduler(null) }
    }
    void load(); const timer = window.setInterval(() => void load(), 10000)
    return () => { alive = false; window.clearInterval(timer) }
  }, [batchId, hybridBatch, active])
  // The saved value is authoritative: it follows a save from another tab/window,
  // but a value the operator is editing is never overwritten by a poll.
  const workersDirty = useRef(false)
  useEffect(() => {
    if (scheduler?.max_workers && !workersDirty.current) setMaxWorkers(scheduler.max_workers)
  }, [scheduler?.max_workers])
  useEffect(() => {
    let alive = true
    const load = async () => {
      try {
        const epoch = resetEpoch.current
        // Hybrid clips in flight are advanced by the vids poll (status + ingest);
        // everything else keeps the plain read-only review GET.
        const inFlight = reviewRef.current.groups.some(g => g.review_mode === 'HYBRID'
          && g.clips.some(c => c.vids && ['PENDING', 'SUBMITTED'].includes(c.vids.status)))
        const value = (inFlight ? await fetchAPI<unknown>(vidsPollUrl, { method: 'POST', body: '{}' })
          : await fetchAPI<unknown>(`${base}/videos`)) as Review
        if (alive && epoch === resetEpoch.current && !pending.current && !regenerating.current) {
          reviewRef.current = value; setReview(value)
          setError(old => typeof old === 'string' && old.startsWith('Chưa đọc được trạng thái clip.') ? '' : old)
        }
      }
      catch { if (alive) { reviewRef.current = { groups: [] }; setReview({ groups: [] }); setError('Chưa đọc được trạng thái clip. Không tự gửi lại generation.') } }
    }
    void load(); const timer = window.setInterval(() => void load(), 4000)
    return () => { alive = false; window.clearInterval(timer) }
  }, [base])
  const group = review.groups.find(g => g.job_id === open?.job)
  const clip = group?.clips.find(c => c.clip_id === open?.clip)
  const version = clip && (clip.versions.find(v => v.asset_id === open?.asset) || chosenClipVersion(clip))
  async function action(g: Group, c: Clip, asset: string) {
    if (pending.current) return
    pending.current = true; setBusy(true); setError('')
    try {
      // Hybrid selects a Vids MP4 version; Phased keeps its Flow select contract.
      const value = (g.review_mode === 'HYBRID'
        ? await vidsAPI.select(batchId, g.job_id, c.clip_id, asset)
        : await fetchAPI<unknown>(`${base}/jobs/${g.job_id}/clips/${c.clip_id}/select`, { method: 'POST', body: JSON.stringify({ asset_id: asset }) })) as Review
      reviewRef.current = value; setReview(value)
      setOpen({ job: g.job_id, clip: c.clip_id, asset })
    } catch (cause) {
      setError(g.review_mode === 'HYBRID' ? vidsError(cause)
        : cause instanceof Error ? cause.message : 'Chưa xác nhận được thao tác. Kiểm tra lại trước khi gửi.')
    }
    finally { pending.current = false; setBusy(false) }
  }
  /** Task 03A: first generation or one new independent version for a Hybrid clip.
   * One click = one submit attempt; an UNKNOWN outcome is never resent automatically. */
  async function generateVids(g: Group, c: Clip, prompt?: string): Promise<boolean> {
    if (pending.current) return false
    pending.current = true; setBusy(true); setError(''); setRegenError(null); setActionNotice('')
    try {
      const value = await vidsAPI.generate(batchId, g.job_id, c.clip_id, prompt) as Review
      reviewRef.current = value; setReview(value)
      // One click = one request. The backend reuses this clip's queued task when
      // it has one and otherwise creates a new task, then starts the LAB scope.
      const scheduler = value.retry?.scheduler
      if (value.retry) {
        const running = !!(scheduler?.started || scheduler?.running)
        const source = value.retry.reused ? 'Đã dùng lại task đang chờ của' : 'Đã tạo task mới cho'
        setActionNotice(`${source} ${c.name}; ${running ? 'LAB đang chạy các task của lô này.' : 'LAB chưa chạy — kiểm tra trạng thái bên dưới.'}`)
      }
      void vidsAPI.scheduler(batchId).then(setScheduler).catch(() => {})
      return true
    } catch (cause) {
      setRegenError({ clip: c.clip_id, message: vidsError(cause) })
      return false
    }
    finally { pending.current = false; setBusy(false) }
  }
  /** Task 03A: generate only clips without any Vids version; READY/FAILED/UNKNOWN
   * clips are left alone (those belong to regenerate / Auto Retry). */
  async function continueVids() {
    if (pending.current) return
    pending.current = true; setBusy(true); setError(''); setActionNotice('')
    try {
      const value = await vidsAPI.continueBatch(batchId) as Review
      reviewRef.current = value; setReview(value)
      if (value.continue_missing) setActionNotice(`Đã gửi ${value.continue_missing} clip còn thiếu.`)
      void vidsAPI.scheduler(batchId).then(setScheduler).catch(() => {})
    } catch (cause) {
      setError(vidsError(cause))
    }
    finally { pending.current = false; setBusy(false) }
  }
  /** Restart recovery: re-enable dispatch for the batch's stored queued tasks.
   * One click, one POST — it never creates or resubmits a task. */
  async function resumeQueue() {
    if (pending.current) return
    pending.current = true; setBusy(true); setError(''); setSchedulerNotice('')
    try {
      const value = await vidsAPI.resumeBatch(batchId) as Review & { resume?: { queued: number } }
      reviewRef.current = value; setReview(value)
      setSchedulerNotice(`Đã bật lại scheduler cho ${value.resume?.queued ?? 0} task đang chờ; LAB tự tắt khi xong.`)
      setScheduler(await vidsAPI.scheduler(batchId))
    } catch (cause) {
      setError(vidsError(cause))
    }
    finally { pending.current = false; setBusy(false) }
  }
  /** Bulk "Tạo lại các clip lỗi": every terminally FAILED Vids clip gets ONE
   * new attempt, every submission is queued first, then one scoped scheduler
   * start covers them all (Max Workers bounds generations, not tasks). A
   * running turn is never widened — the tasks queue and Resume dispatches them. */
  async function retryFailedClips() {
    if (pending.current || !failedVidsClips) return
    if (!window.confirm(`Tạo lại ${failedVidsClips} clip Google Vids lỗi?\nMỗi clip hợp lệ nhận một phiên bản mới và tiêu hao hạn mức tạo video.`)) return
    pending.current = true; setBusy(true); setError(''); setActionNotice('')
    try {
      const value = await vidsAPI.retryFailed(batchId) as Review & { bulk_retry?: VidsBulkRetrySummary }
      reviewRef.current = value; setReview(value)
      const retry = value.bulk_retry
      if (retry) {
        const parts = [`Đã gửi ${retry.submitted.length} clip`, `bỏ qua ${retry.skipped.length}`]
        if (retry.errors.length) parts.push(`${retry.errors.length} lỗi: ${retry.errors[0].message || 'kiểm tra chi tiết'}`)
        parts.push(retry.scheduler.started
          ? `LAB đang chạy ${retry.scheduler.queued} task trong một phạm vi (tối đa ${retry.scheduler.max_concurrent_generations} video đồng thời).`
          : retry.scheduler.running
            ? `Đã xếp hàng ${retry.scheduler.queued} task; lượt hiện tại đang chạy — kết thúc lượt hãy bấm Tiếp tục task đang chờ.`
            : `Đã xếp hàng ${retry.scheduler.queued} task nhưng LAB chưa chạy${retry.scheduler.error ? `: ${retry.scheduler.error}` : ''} — bấm Tiếp tục task đang chờ để mở scheduler.`)
        setActionNotice(parts.join(' · '))
      }
      void vidsAPI.scheduler(batchId).then(setScheduler).catch(() => {})
    } catch (cause) {
      setError(vidsError(cause))
    }
    finally { pending.current = false; setBusy(false) }
  }
  /** Max Workers: persisted per batch; the LAB adopts it for the NEXT submission
   * of the running turn, so lowering it never aborts a generation in flight. */
  async function saveMaxWorkers() {
    const value = Math.trunc(Number(maxWorkers) || 0)
    const saved = scheduler?.max_workers || 1
    if (value < 1) {
      workersDirty.current = false
      setMaxWorkers(saved)
      setWorkersNotice('Số video tạo đồng thời phải từ 1 trở lên.')
      return
    }
    if (value === saved) { workersDirty.current = false; return }
    setSavingWorkers(true); setWorkersNotice('')
    try {
      const state = await vidsAPI.concurrency(batchId, value)
      setScheduler(state)
      const effective = state.saved ?? state.max_workers ?? value
      setMaxWorkers(effective)
      setWorkersNotice(state.hot_applied
        ? `Đã lưu ${effective} video đồng thời và áp dụng ngay cho lượt đang chạy.`
        : state.hot_error
          ? <>Đã lưu {effective} video đồng thời; lượt đang chạy chưa nhận: {vidsError(state.hot_error)}</>
          : `Đã lưu ${effective} video đồng thời; áp dụng từ lượt tạo tiếp theo.`)
    } catch (cause) {
      setMaxWorkers(saved)
      setWorkersNotice(vidsError(cause))
    } finally { setSavingWorkers(false); workersDirty.current = false }
  }
  async function regenerate(g: Group, c: Clip, prompt?: string): Promise<boolean> {
    // Hybrid regenerations are new independent Vids versions; Phased keeps its
    // Flow request-local path.
    if (g.review_mode === 'HYBRID') return generateVids(g, c, prompt)
    if (pending.current || retryingClips.current.has(c.clip_id)) return false
    retryingClips.current.add(c.clip_id)
    regenerating.current += 1; setRegenError(null)
    try {
      const value = await requestRegenerate(base, g.job_id, c.clip_id, prompt)
      reviewRef.current = value; setReview(value)
      return true
    } catch (cause) {
      setRegenError({ clip: c.clip_id, message: targetError(cause) })
      return false
    }
    finally { retryingClips.current.delete(c.clip_id); regenerating.current -= 1 }
  }
  function openEditor(g: Group, c: Clip) {
    setEditPrompt(chosenClipVersion(c)?.prompt || c.prompt || '')
    setRegenError(null)
    setEditing({ job: g.job_id, clip: c.clip_id })
  }
  async function submitEdited() {
    if (!editing || !editPrompt.trim()) return
    const g = review.groups.find(x => x.job_id === editing.job)
    const c = g?.clips.find(x => x.clip_id === editing.clip)
    if (!g || !c) return
    // One submit = one request; no further confirmation. Keep the editor open on
    // failure so the operator sees the error and can adjust the prompt.
    if (await regenerate(g, c, editPrompt)) setEditing(null)
  }
  async function finalize() {
    if (pending.current) return
    pending.current = true; setBusy(true); setError('')
    try {
      setReview(await fetchAPI<Review>(`${base}/finalize`, { method: 'POST' }))
      onFinalizing?.()
    } catch { setError('Chưa xác nhận được thao tác ghép. Kiểm tra trạng thái; không tự gửi lại.') }
    finally { pending.current = false; setBusy(false) }
  }
  async function confirmLostVideos() {
    if (!confirmLost || confirmLost.batchId !== batchId || pending.current || regenerating.current) return
    pending.current = true; resetEpoch.current++; setBusy(true); setError(''); setActionNotice('')
    setConfirmLost(null)
    try {
      const result = await fetchAPI<{ abandoned: string[]; skipped: number }>(`${base}/videos/confirm-lost`, {
        method: 'POST', body: JSON.stringify({ confirm: true, request_ids: confirmLost.ids }),
      })
      const value = await fetchAPI<Review>(`${base}/videos`)
      reviewRef.current = value; setReview(value)
      setActionNotice(`Đã xác nhận mất ${result.abandoned.length} lượt.${result.skipped ? ` Bỏ qua ${result.skipped} lượt không còn đủ điều kiện.` : ''} Auto Retry xử lý các clip đủ điều kiện khi lô đang chạy.`)
    } catch {
      setError('Chưa cập nhật được kết quả xác nhận. Kiểm tra lại danh sách trước khi thử lại.')
    } finally { pending.current = false; setBusy(false) }
  }
  const unknownIds = review.unknown_video_request_ids ?? []
  const hybridTotal = hybridBatch ? hybridFinalCount(review.groups, review.eligible_count || 0) : 0
  const missingClips = review.groups.reduce((n, g) => n + g.clips.filter(c => !c.versions.length).length, 0)
  // Only terminally FAILED Vids tasks count: Flow-lane errors and unresolved
  // states belong to the per-clip actions, never to the bulk retry.
  const failedVidsClips = review.groups.reduce((n, g) => n + (g.review_mode === 'HYBRID'
    ? g.clips.filter(c => c.vids?.status === 'FAILED').length : 0), 0)
  const deleteControl = phased && <PhasedVideoDelete key="delete-video" batchId={batchId} disabled={busy || !!regenerating.current}
    canStart={() => !pending.current && !regenerating.current}
    onBusy={value => { resetEpoch.current++; pending.current = value; setBusy(value) }}
    onDeleted={() => { resetEpoch.current++; reviewRef.current = { groups: [] }; setReview({ groups: [] }); setOpen(null); setEditing(null); setError(''); onReset?.() }} />
  if (!review.groups.length) return <section className="production-card phased-review">
    <div className="phased-toolbar phased-management-toolbar"><h2>Quản lý video</h2><div className="production-actions">{pauseEnabled && <PhasedPauseButton batchId={batchId} lane="video" disabled={busy} />}</div></div>
    {deleteControl}
    {error ? <div role="alert">{error}</div> : <p>Chưa có clip.</p>}
  </section>
  return <section className="production-card phased-review">
    <div className="phased-toolbar phased-management-toolbar"><h2>Quản lý video</h2>
      <div className="production-actions">{pauseEnabled && <PhasedPauseButton batchId={batchId} lane="video" disabled={busy} />}<Button variant={preview ? "secondary" : "outline"} aria-pressed={preview} onClick={() => setPreview(value => !value)}>{preview ? <Pause /> : <Play />}{preview ? "Tắt xem trước" : "Bật xem trước"}</Button>
    {hybridBatch && missingClips > 0 && <Button variant="outline" disabled={busy}
      onClick={() => void continueVids()}>Tạo các clip còn thiếu</Button>}
    {hybridBatch && failedVidsClips > 0 && <Button variant="outline" disabled={busy}
      onClick={() => void retryFailedClips()}>Tạo lại các clip lỗi ({failedVidsClips})</Button>}
    {!hybridBatch && unknownIds.length > 0 && <Button variant="outline" disabled={busy || !!regenerating.current}
      onClick={() => setConfirmLost({ batchId, ids: [...unknownIds] })}>
      Xác nhận các lượt không rõ kết quả đã mất và thử lại ({unknownIds.length} lượt)</Button>}
    {hybridBatch
      ? <Button disabled={busy || !hybridTotal} onClick={() => void finalize()}>Ghép / thử lại Final cho {hybridTotal} sản phẩm</Button>
      : <Button disabled={busy || !review.eligible_count || pause.videoPaused} onClick={() => void finalize()}>Ghép video cho {review.eligible_count || 0} sản phẩm</Button>}
      </div>
    </div>
    {deleteControl}
    {hybridBatch && <div className="phased-concurrency">
      <label htmlFor={`max-workers-${batchId}`}>Số video tạo đồng thời (Max Workers):
        <input id={`max-workers-${batchId}`} type="number" inputMode="numeric" min={1} max={5} step={1}
          value={maxWorkers} disabled={busy || savingWorkers}
          onChange={e => { workersDirty.current = true; setMaxWorkers(Number(e.target.value)) }}
          onBlur={() => void saveMaxWorkers()}
          onKeyDown={e => { if (e.key === 'Enter') void saveMaxWorkers() }} />
      </label>
      <small role="status">{workerHeadline(scheduler, maxWorkers)}</small>
      {workersNotice && <div className="phased-retry-state" role="status">{workersNotice}</div>}
    </div>}
    {/* Rescue only: stored queued tasks exist and the LAB scheduler is OFF. The
      normal path is the per-clip "Tạo lại", which reuses its queued task itself. */}
    {hybridBatch && scheduler?.can_resume && <div className="phased-rescue" role="status">
      <span>Có {scheduler.queued_tasks} task Google Vids đang chờ và scheduler đang tắt.</span>
      <Button size="xs" variant="outline" disabled={busy} onClick={() => void resumeQueue()}>Tiếp tục {scheduler.queued_tasks} task đang chờ</Button>
    </div>}
    {hybridBatch && scheduler && scheduler.queued_tasks > 0 && !scheduler.reachable
      && <small className="phased-retry-state">{scheduler.resume_block_reason}</small>}
    {actionNotice && <p role="status">{actionNotice}</p>}
    {schedulerNotice && <p role="status">{schedulerNotice}</p>}
    {hybridBatch
      ? !hybridTotal && <p>{hybridFinalHint(review.groups)}</p>
      : !review.eligible_count && <p>Chưa có sản phẩm đủ clip chưa ghép.</p>}
    <AutoRetryControls batchId={batchId} scope="video" onConfig={config => setRetryMax(config.max_attempts)} />
    {error && <div role="alert">{error}</div>}
    <div className="phased-grid phased-video-grid">{review.groups.flatMap(g => g.clips.map((c, index) => {
        const v = chosenClipVersion(c)
        const state = g.review_mode === 'HYBRID' ? hybridClipState(c) : null
        const actionBlock = g.review_mode === 'HYBRID' ? hybridActionBlock(c) : null
        const queuedTask = g.review_mode === 'HYBRID' && hybridQueuedTask(c)
        return <article className={`phased-card${index === 0 ? ' phased-group-start' : ''}`} key={c.clip_id}>
          <small className="phased-product-label" title={g.name}>SP {String(g.position).padStart(2, '0')} · {g.final_state || (g.ready ? 'Đủ clip' : 'Chưa đủ clip')}</small>
          <button className="phased-thumb" style={{aspectRatio: clipRatio(orientation)}} onClick={() => setOpen({ job: g.job_id, clip: c.clip_id, asset: v?.asset_id || null })} aria-label={`Xem ${c.name}`}>
            {v?.url ? <ClipPreview url={v.url} orientation={orientation} enabled={preview && active && !open && previewReady(v.status, v)} /> : <span>{labels[c.status]}</span>}
          </button>
          <strong>{c.name}{v && ` · v${v.version}`}</strong>
          <p>{state ? <span className={`phased-vids-status ${state.tone}`}>{state.label}</span> : labels[c.status]}</p>
          {g.review_mode === 'HYBRID'
            ? <>
              {c.versions.length
                ? <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    <Button size="xs" variant="outline" disabled={busy || !!actionBlock} onClick={() => void regenerate(g, c)}>Tạo lại</Button>
                    <Button size="xs" variant="outline" disabled={busy || !!actionBlock} onClick={() => openEditor(g, c)}>Sửa prompt &amp; tạo lại</Button>
                  </div>
                : <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    <Button size="xs" disabled={busy || !!actionBlock} onClick={() => void generateVids(g, c)}>Tạo clip bằng Google Vids</Button>
                  </div>}
              {actionBlock && <small className="phased-retry-state">{actionBlock}</small>}
              {queuedTask && !actionBlock && <small className="phased-vids-hint">Task đã xếp hàng; bấm Tạo lại để LAB chạy tiếp.</small>}
              {c.status === 'FAILED' && (c.vids?.error_message || c.vids?.error_code) && <div role="alert">{vidsError(c.vids.error_message || '', c.vids.error_code)}</div>}
              {c.status === 'UNKNOWN' && <small role="alert">Kết quả chưa rõ; không tự gửi lại. Kiểm tra LAB rồi thử poll lại.</small>}
            </>
            : <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
              <Button size="xs" variant="outline" disabled={pause.videoPaused} onClick={() => void regenerate(g, c)}>Tạo lại</Button>
              <Button size="xs" variant="outline" disabled={pause.videoPaused} onClick={() => openEditor(g, c)}>Sửa prompt &amp; tạo lại</Button>
            </div>}
          {c.abandoned ? <small role="status" className="phased-retry-state" title={c.abandoned.operation_id ?? undefined}>
            Đã bỏ lượt ({c.abandoned.reason === 'MEDIA_NOT_FOUND'
              ? `MEDIA_NOT_FOUND sau ${c.abandoned.after_seconds} giây` : c.abandoned.reason})
            {c.retry_queued ? ` · Chờ thử lại ${c.auto_count}/${retryMax}`
              : c.status === 'ABANDONED' && (c.auto_count ?? 0) >= retryMax ? ' · Đã hết lượt thử lại'
              : c.auto_count ? ` · ${autoRetryLabel(c.auto_count, retryMax, autoRetryState(c.status === 'READY', c.auto_count, retryMax))}` : ''}
          </small> : c.auto_count ? <small role="status" className="phased-retry-state">{autoRetryLabel(c.auto_count, retryMax, autoRetryState(c.status === 'READY', c.auto_count, retryMax))}</small> : null}
          {regenError?.clip === c.clip_id && <div role="alert">{regenError.message}</div>}
        </article>
      }))}</div>
    <Dialog open={confirmLost?.batchId === batchId} onOpenChange={value => !value && setConfirmLost(null)}>
      <DialogContent>
        <DialogTitle>Xác nhận {confirmLost?.ids.length} lượt không rõ kết quả đã mất</DialogTitle>
        <DialogDescription>Nếu Flow vẫn tạo video từ lượt cũ, lần thử lại có thể tốn quota hai lần. Auto Retry chỉ gửi lượt thay thế khi được bật, lô đã tiếp tục và clip còn lượt thử.</DialogDescription>
        <div className="production-actions">
          <Button variant="outline" onClick={() => setConfirmLost(null)}>Đóng</Button>
          <Button disabled={busy} onClick={() => void confirmLostVideos()}>Xác nhận đã mất và thử lại</Button>
        </div>
      </DialogContent>
    </Dialog>
    <Dialog open={!!open} onOpenChange={value => !value && setOpen(null)}>
      <DialogContent style={{ maxWidth: '1000px', width: '95vw' }}>
        <DialogTitle>{clip?.name}{version && ` · v${version.version}`}</DialogTitle>
        <DialogDescription>Ảnh nguồn đã chốt và clip. Phiên bản đang dùng được lưu cho bước ghép sau.</DialogDescription>
        <div style={{ display: 'flex', gap: 16, alignItems: 'center' }}>
          {group && <img src={group.source_url} alt="Ảnh nguồn đã chốt" style={{ width: '25%', maxHeight: '60vh', objectFit: 'contain' }} />}
          {version?.url ? <video key={version.asset_id} src={version.url} controls playsInline preload="metadata" style={{ width: '70%', maxHeight: '60vh' }} /> : <p>Clip chưa sẵn sàng phát.</p>}
        </div>
        {/* Version badges stay on the LEFT, matching the image management modal. */}
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, justifyContent: 'flex-start' }}>{clip?.versions.map(v => <Button key={v.asset_id} variant="outline" onClick={() => setOpen({ job: group!.job_id, clip: clip.clip_id, asset: v.asset_id })}>
          v{v.version}{clip.selected_asset_id === v.asset_id ? ' · Đang dùng' : ''}</Button>)}</div>
        <Button disabled={busy || !!clip?.block_reason || version?.status !== 'READY' || clip?.selected_asset_id === version?.asset_id}
          onClick={() => group && clip && version && void action(group, clip, version.asset_id)}>Dùng phiên bản này</Button>
      </DialogContent>
    </Dialog>
    <Dialog open={!!editing} onOpenChange={value => !value && setEditing(null)}>
      <DialogContent>
        <DialogTitle>Sửa prompt &amp; tạo lại</DialogTitle>
        <DialogDescription>Prompt mới chỉ áp dụng cho phiên bản sắp tạo. Prompt và video của các phiên bản cũ được giữ nguyên.</DialogDescription>
        <div className="phased-regenerate">
          <label>Prompt tạo video (chỉ áp dụng cho lần tạo này)<textarea rows={5} value={editPrompt} onChange={e => setEditPrompt(e.target.value)} /></label>
          <div className="production-actions" style={{ justifyContent: 'flex-start' }}>
            <Button variant="outline" onClick={() => setEditing(null)}>Đóng</Button>
            <Button disabled={!editPrompt.trim()} onClick={() => void submitEdited()}>Tạo lại với prompt mới</Button>
          </div>
        </div>
        {regenError && editing?.clip === regenError.clip && <div role="alert">{regenError.message}</div>}
      </DialogContent>
    </Dialog>
  </section>
}
