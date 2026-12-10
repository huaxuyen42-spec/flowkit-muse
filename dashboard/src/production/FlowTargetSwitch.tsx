import { useEffect, useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../components/ui/dialog'
import { fetchAPI } from '../api/client'
import { apiFailure, friendlyError } from './autoBatchHelpers'
import { projectDisplayName, preparedMediaFailure, targetKey, targetLabel } from './flowTargetHelpers'
import { retargetAPI } from './api'
import type { FlowTarget, RetargetMediaState, RetargetPreview, RetargetState } from './types'
import './phasedReview.css'

interface FlowTab { binding: FlowTarget; name: string; url: string }

const jobLabels: Record<string, string> = {
  PENDING: 'Đang chuẩn bị', READY: 'Sẵn sàng', BLOCKED: 'Bị chặn', FAILED: 'Lỗi',
}
const mediaLabels: Record<string, string> = {
  PENDING: 'Chờ chuyển', UPLOADING: 'Đang tải lên', COMPLETED: 'Đã sẵn sàng',
  UNKNOWN: 'Chưa rõ kết quả', FAILED: 'Lỗi',
}
const kindLabel = (kind: string) => kind === 'CLIP' ? 'Clip đã xong'
  : kind === 'GENERATED_IMAGE' ? 'Ảnh đã chốt' : 'Ảnh tham chiếu'
const detail = (error: unknown) => apiFailure(error).detail || friendlyError(error)

/** Shared PHASED workspace bar: switch the batch's Flow account/project mid-flight.
 * Saving a target only pins the mapping and prepares media on the new project; it
 * never generates. New work is queued only by the explicit "Tiếp tục" action. */
export function FlowTargetSwitch({ batchId, currentTarget, jobNames, disabled, onChanged }: {
  batchId: string; currentTarget?: FlowTarget | null; jobNames?: Record<string, string>
  disabled?: boolean; onChanged?: () => void
}) {
  const [state, setState] = useState<RetargetState | null>(null)
  const [stateError, setStateError] = useState('')
  const [open, setOpen] = useState(false)
  const [tabs, setTabs] = useState<FlowTab[]>([])
  const [tabsBusy, setTabsBusy] = useState(false)
  const [tabsLoaded, setTabsLoaded] = useState(false)
  const [tabsError, setTabsError] = useState('')
  const [chosen, setChosen] = useState<FlowTab | null>(null)
  const [preview, setPreview] = useState<RetargetPreview | null>(null)
  const [previewing, setPreviewing] = useState(false)
  const [previewError, setPreviewError] = useState('')
  const [applying, setApplying] = useState(false)
  const [applyError, setApplyError] = useState('')
  const [ambiguous, setAmbiguous] = useState(false)
  const [continuing, setContinuing] = useState(false)
  const [continueError, setContinueError] = useState('')
  const [queued, setQueued] = useState<number | null>(null)
  const [retrying, setRetrying] = useState<string | null>(null)
  const [choosing, setChoosing] = useState(false)
  const applyKey = useRef<{ key: string; target: string; revision: number } | null>(null)
  const onChangeRef = useRef(onChanged)
  useEffect(() => { onChangeRef.current = onChanged })
  const name = (jobId: string) => jobNames?.[jobId] || `Job ${jobId.slice(0, 8)}`
  const status = state?.status ?? 'IDLE'
  const locked = !!state?.locked
  const mediaFailed = preparedMediaFailure(state)
  // Preparation failure (lost/changed tab) is the one locked state where the
  // operator must be able to pick the live tab again on the UI.
  const canRechoose = !disabled && mediaFailed
  const busy = previewing || applying || continuing
  const mediaTotal = state?.media.length ?? 0
  const mediaDone = state?.media.filter(item => item.status === 'COMPLETED').length ?? 0
  // Continue queues only jobs whose media fully arrived, so with a failed row it
  // is named as such: the re-select/retry path is what unblocks that job.
  const continueLabel = continuing ? 'Đang xếp hàng…'
    : mediaFailed ? 'Tiếp tục (bỏ qua phần media lỗi)' : 'Tiếp tục phần đủ điều kiện'

  useEffect(() => {
    let alive = true
    retargetAPI.state(batchId)
      .then(next => { if (alive) { setState(next); setStateError('') } })
      .catch(() => { if (alive) setStateError('Chưa đọc được trạng thái đổi đích.') })
    return () => { alive = false }
  }, [batchId])

  // Progress is durable server-side; polling is read-only. Leaving the locked
  // states means preparation finished, so refresh the batch once.
  useEffect(() => {
    if (!locked) return
    let alive = true
    const timer = window.setInterval(async () => {
      try {
        const next = await retargetAPI.state(batchId)
        if (!alive) return
        setState(next)
        if (!next.locked) onChangeRef.current?.()
      } catch { /* keep the last known state; never invent progress */ }
    }, 2500)
    return () => { alive = false; window.clearInterval(timer) }
  }, [batchId, locked])

  async function refreshTabs() {
    setTabsBusy(true); setTabsError('')
    try {
      const result = await fetchAPI<{ tabs: FlowTab[]; errors: string[] }>('/api/production/flow-tabs')
      setTabs(result.tabs); setTabsLoaded(true); setTabsError(result.errors.join(' · '))
    } catch {
      setTabsLoaded(true)
      setTabsError('Không đọc được danh sách tab. Mở Chrome có Extension rồi Làm mới.')
    } finally { setTabsBusy(false) }
  }

  function openDialog() {
    setOpen(true); setApplyError(''); setContinueError(''); setAmbiguous(false)
    setChoosing(!state || ['IDLE', 'APPLIED', 'FAILED'].includes(state.status) || preparedMediaFailure(state))
    void refreshTabs()
  }

  function choose(tab: FlowTab) {
    setChosen(tab); setPreview(null); setPreviewError(''); setApplyError(''); setAmbiguous(false)
    applyKey.current = null
  }

  async function previewTarget() {
    if (!chosen || busy) return
    setPreviewing(true); setPreviewError(''); setApplyError(''); setAmbiguous(false)
    applyKey.current = null
    try {
      setPreview(await retargetAPI.preview(batchId, chosen.binding))
    } catch (error) {
      setPreview(null); setPreviewError(detail(error))
    } finally { setPreviewing(false) }
  }

  function keyFor(target: FlowTarget, revision: number) {
    const key = targetKey(target)
    if (!applyKey.current || applyKey.current.target !== key || applyKey.current.revision !== revision) {
      applyKey.current = { key: crypto.randomUUID(), target: key, revision }
    }
    return applyKey.current.key
  }

  async function saveTarget() {
    if (!chosen || !preview || busy) return
    const target = chosen.binding
    setApplying(true); setApplyError(''); setAmbiguous(false)
    try {
      const next = await retargetAPI.apply(batchId, target, preview.revision, keyFor(target, preview.revision))
      applyKey.current = null
      setState(next); setPreview(null); setChoosing(false)
      onChangeRef.current?.()
    } catch (error) {
      const failure = apiFailure(error)
      if (!failure.status || failure.status >= 500 || failure.status === 408) {
        setAmbiguous(true)
        setApplyError('Chưa xác định được kết quả lưu đích. Kiểm tra trạng thái trước khi gửi lại; thao tác gửi lại dùng cùng mã chống trùng.')
      } else if (/xem trước đã cũ/i.test(failure.detail)) {
        setPreview(null)
        setApplyError(failure.detail)
      } else {
        setApplyError(failure.detail || friendlyError(error))
      }
      await retargetAPI.state(batchId).then(setState).catch(() => undefined)
    } finally { setApplying(false) }
  }

  async function continueSwitch() {
    if (!state || continuing) return
    setContinuing(true); setContinueError('')
    try {
      const next = await retargetAPI.continue(batchId, state.revision)
      setState(next); setQueued(next.queued); setChoosing(false); setOpen(false)
      onChangeRef.current?.()
    } catch (error) {
      setContinueError(detail(error))
      await retargetAPI.state(batchId).then(setState).catch(() => undefined)
    } finally { setContinuing(false) }
  }

  async function retryMedia(assetId: string) {
    setRetrying(assetId); setApplyError('')
    try { setState(await retargetAPI.retryMedia(batchId, assetId)) }
    catch (error) { setApplyError(detail(error)) }
    finally { setRetrying(null) }
  }

  async function reconcile() {
    try {
      const next = await retargetAPI.state(batchId)
      setState(next); setStateError('')
      if (next.locked || next.status === 'PREPARED' || next.status === 'APPLIED') {
        // The switch did start: never offer a second apply for it.
        setChoosing(false); setPreview(null); setAmbiguous(false)
        if (!next.locked) onChangeRef.current?.()
      }
    } catch { setStateError('Chưa đọc được trạng thái đổi đích.') }
  }

  function mediaRow(item: RetargetMediaState) {
    const retryable = item.status === 'UNKNOWN' || item.status === 'FAILED'
    return <li key={item.asset_id} data-status={item.status}>
      <span>{kindLabel(item.kind)} · {name(item.job_id)} · <small>#{item.asset_id.slice(0, 8)}</small></span>
      <span>{mediaLabels[item.status] || item.status}{item.error ? ` — ${item.error}` : ''}</span>
      {retryable && <Button size="xs" variant="outline" disabled={disabled || retrying === item.asset_id} onClick={() => void retryMedia(item.asset_id)}>
        {retrying === item.asset_id ? 'Đang gửi…' : 'Thử lại upload'}</Button>}
    </li>
  }

  const statusLine = () => {
    if (status === 'SWITCHING') return <p className="phased-retarget-status" role="status">Đang chuẩn bị đích mới: tải ảnh tham chiếu/ảnh đã chốt lên project mới ({mediaDone}/{mediaTotal}). Chưa tạo generation.</p>
    if (status === 'CONTINUING') return <p className="phased-retarget-status" role="status">Đang xếp phần còn thiếu đủ điều kiện vào hàng đợi trên đích mới…</p>
    if (status === 'PREPARED' && mediaFailed) return <p className="phased-error phased-retarget-status" role="alert">Chuẩn bị media chưa xong{state?.error ? `: ${state.error}` : '.'} Chọn lại tab Flow đang mở rồi Xem trước → Lưu đích; thao tác này chỉ chuẩn bị lại media, không gửi generation.</p>
    if (status === 'PREPARED') return <p className="production-warning phased-retarget-status">Đích mới đã sẵn sàng. Tạo generation vẫn đang tạm khóa cho tới khi bạn bấm Tiếp tục phần đủ điều kiện.</p>
    if (status === 'APPLIED') return <p className="phased-retarget-status" data-status="APPLIED">Đã chuyển đích sang {targetLabel(state?.target)}. {queued !== null ? `Đã xếp ${queued} phần còn thiếu vào hàng đợi.` : 'Các phần còn thiếu đã được xếp hàng đợi trên đích mới.'}</p>
    if (status === 'FAILED') return <p className="phased-error phased-retarget-status" role="alert">Đổi đích lỗi{state?.error ? `: ${state.error}` : '.'}</p>
    return null
  }

  const progress = state && status !== 'IDLE' && <div className="phased-retarget-summary">
    <strong>{targetLabel(state.target)}</strong>
    {state.jobs.length > 0 && <ul>{state.jobs.map(job => <li key={job.job_id}>
      {name(job.job_id)} · {jobLabels[job.status] || job.status}{job.error ? ` — ${job.error}` : ''}
    </li>)}</ul>}
    {state.media.length > 0 && <ul className="phased-retarget-media">{state.media.map(mediaRow)}</ul>}
    {locked && <small>Mọi lệnh tạo mới của lô đang bị chặn cho tới khi chuẩn bị xong.</small>}
  </div>

  const previewBlock = preview && <div className="phased-retarget-summary">
    <strong>Đích cũ</strong>
    {preview.current_targets.length
      ? <ul>{preview.current_targets.map(target => <li key={targetKey(target)}>{targetLabel(target)}</li>)}</ul>
      : <p>Chưa gán đích.</p>}
    <strong>Đích mới</strong>
    <p>{preview.project_name} · {targetLabel(preview.target)}</p>
    <p>Giai đoạn {preview.phase === 'IMAGE' ? 'ảnh' : 'clip'} · {preview.jobs_total} job · {preview.clips_completed}/{preview.clips_total} clip đã xong · {preview.clips_eligible} phần còn thiếu đủ điều kiện gửi trên đích mới.</p>
    <strong>Job sẽ được chuyển</strong>
    <ul>{preview.jobs.map(job => <li key={job.job_id}>
      SP {String(job.position).padStart(2, '0')} · {job.name} · {job.phase === 'CLIPS'
        ? `${job.missing_clips}/${job.clips} clip còn thiếu` : 'chưa đạt ảnh'}
    </li>)}</ul>
    {preview.blocked.length > 0 && <>
      <strong>Phần bị chặn (giữ nguyên trên đích cũ)</strong>
      <ul>{preview.blocked.map((item, i) => <li key={`${item.job_id}-${item.clip_position ?? 'job'}-${i}`}>
        SP {String(item.position).padStart(2, '0')} · {item.name}{item.scope === 'CLIP' ? ` · clip ${item.clip_position}` : ''}: {item.reason}
      </li>)}</ul>
    </>}
    {preview.media.length > 0 && <>
      <strong>Media cần chuẩn bị / giữ lại</strong>
      <ul className="phased-retarget-media">{preview.media.map(item => <li key={item.asset_id} data-status={item.local_available ? 'COMPLETED' : 'FAILED'}>
        <span>{kindLabel(item.kind)} · {item.name}{item.clip_position ? ` · clip ${item.clip_position}` : ''}</span>
        <span>{item.kind === 'CLIP'
          ? (item.local_available ? 'Đã có bản local để ghép Final' : item.reason)
          : (item.local_available ? 'Có bản local để tải lên project mới' : item.reason)}</span>
      </li>)}</ul>
    </>}
    {preview.warnings.map((warning, i) => <p key={i} role="alert">{warning}</p>)}
    <small>{preview.apply_hint}</small>
  </div>

  return <section className="production-card phased-retarget" aria-labelledby="phased-retarget-title">
    <div className="phased-toolbar">
      <div>
        <h2 id="phased-retarget-title">Đổi tài khoản / Project Flow</h2>
        <p>Chuyển phần còn thiếu sang tab Flow khác khi account hết quota. Ảnh đã chốt, clip đã xong và Final được giữ nguyên.</p>
      </div>
      <div className="production-actions">
        {status === 'PREPARED' && <Button disabled={disabled || continuing} onClick={() => void continueSwitch()}>
          {continueLabel}</Button>}
        <Button variant="outline" disabled={disabled || busy} onClick={openDialog}>
          {status === 'IDLE' ? 'Đổi tài khoản / Project Flow' : 'Xem lần đổi đích'}</Button>
      </div>
    </div>
    {statusLine()}
    {status === 'PREPARED' && progress}
    {stateError && <p className="phased-error" role="alert">{stateError}</p>}
    <Dialog open={open} onOpenChange={value => { setOpen(value); if (!value) { setApplyError(''); setContinueError('') } }}>
      <DialogContent style={{ maxWidth: '960px', width: '95vw', maxHeight: '90vh', overflow: 'auto' }}>
        <DialogTitle>Đổi tài khoản / Project Flow</DialogTitle>
        <DialogDescription>Chỉ áp dụng cho lô PHASED đã tạo job. Lưu đích mới chỉ đổi mapping và chuẩn bị media; không tạo generation.</DialogDescription>
        {statusLine()}
        {progress}
        {state && status !== 'IDLE' && !choosing && (!locked || canRechoose) && <div className="production-actions" style={{ justifyContent: 'flex-start' }}>
          <Button variant="outline" onClick={() => setChoosing(true)}>{canRechoose ? 'Chọn lại tab Flow' : 'Chọn đích khác'}</Button>
          <Button variant="outline" onClick={() => void reconcile()}>Đối soát trạng thái</Button>
        </div>}
        {continueError && <p className="phased-error" role="alert">{continueError}</p>}
        {choosing && <>
          {canRechoose && <p className="production-notice" role="status">Tab Flow đã mất hoặc đổi trong lúc chuẩn bị media. Chọn tab đang mở rồi Xem trước → Lưu đích mới; lưu lại chỉ chuẩn bị lại media, không gửi generation và không thay đổi request đã gửi.</p>}
          <div className="production-actions" style={{ justifyContent: 'space-between' }}>
            <strong>Chọn tab Google Flow mới</strong>
            <Button variant="outline" size="sm" disabled={tabsBusy} onClick={() => void refreshTabs()}>
              {tabsBusy ? 'Đang kiểm tra…' : 'Làm mới danh sách tab'}</Button>
          </div>
          <div className="phased-retarget-tabs" role="radiogroup" aria-label="Tab Google Flow đang mở">
            {tabs.map(tab => {
              const key = targetKey(tab.binding)
              const isCurrent = !!currentTarget && targetKey(currentTarget) === key
              const selected = !!chosen && targetKey(chosen.binding) === key
              return <label key={key} data-selected={selected} data-current={isCurrent}>
                <input type="radio" name={`retarget-${batchId}`} checked={selected}
                  disabled={disabled || tabsBusy || isCurrent || (locked && !canRechoose)} onChange={() => choose(tab)} />
                <span>
                  <strong>{projectDisplayName(tab.name)}</strong>
                  <small>tab {tab.binding.tab_id} · {tab.binding.selected_url ? 'Chưa xác minh account'
                    : (tab.binding.account_path || 'Không có /u/N/')} · phiên {tab.binding.connection_id}</small>
                </span>
                {isCurrent && <em>Đích hiện tại</em>}
              </label>
            })}
          </div>
          {tabsLoaded && !tabs.length && !tabsBusy && <p className="production-notice">Không có tab Google Flow hợp lệ. Mở Project trong Chrome có Extension rồi Làm mới.</p>}
          {tabsError && <p className="phased-error" role="alert">{tabsError}</p>}
          <div className="production-actions" style={{ justifyContent: 'flex-start' }}>
            <Button variant="outline" disabled={!chosen || busy} onClick={() => void previewTarget()}>
              {previewing ? 'Đang kiểm tra…' : 'Xem trước thay đổi'}</Button>
          </div>
          {previewError && <p className="phased-error" role="alert">{previewError}</p>}
          {previewBlock}
          {preview && <div className="production-actions" style={{ justifyContent: 'flex-start' }}>
            <Button disabled={disabled || busy} onClick={() => void saveTarget()}>
              {applying ? 'Đang lưu đích…' : 'Lưu đích mới'}</Button>
            {ambiguous && <>
              <Button variant="outline" onClick={() => void reconcile()}>Đối soát trạng thái</Button>
              <Button variant="outline" disabled={disabled || busy} onClick={() => void saveTarget()}>Thử lại lưu đích</Button>
            </>}
          </div>}
          {preview && !ambiguous && <small>Khi lưu, agent kiểm tra lại tab, project và kết nối. Chưa có generation nào được tạo ở bước này.</small>}
          {applyError && <p className="phased-error" role="alert">{applyError}</p>}
        </>}
        {status === 'PREPARED' && <div className="production-actions" style={{ justifyContent: 'flex-start' }}>
          <Button disabled={disabled || continuing} onClick={() => void continueSwitch()}>
            {continueLabel}</Button>
        </div>}
      </DialogContent>
    </Dialog>
  </section>
}
