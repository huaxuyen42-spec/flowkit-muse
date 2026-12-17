import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../components/ui/dialog'
import { phasedAPI, vidsAPI } from './api'
import { museAPI } from './museApi'
import { fetchAPI } from '../api/client'
import { manualImageAspectWarning, matchManualImages, pairManualImagesByOrder, validateManualImages, type ManualImageRow } from './manualImageMatching'
import { apiFailure, flowTargetError, friendlyError } from './autoBatchHelpers'
import { generating, polling, shownVersion, continueLabel, clipLabel, needsApproval, eligibleForVideo, selectionLabel, bulkActionLabel, canFollowContinue } from './phasedReviewHelpers'
import { AutoRetryControls } from './AutoRetryControls'
import { IncludeRefToggle } from './IncludeRefToggle'
import { PromptJSONPanel } from './PromptJSONPanel'
import { PhasedPauseButton, usePhasedPauseState } from './PhasedPauseControls'
import { autoRetryLabel, autoRetryState } from './autoRetryHelpers'
import { defaultFlowImageConfig, flowImageLabel, FlowImageModelFields, normalizeFlowImageSelection, type FlowImageConfig } from './FlowImageModelFields'
import type { PhasedImageState, PhasedImageVersion, PhasedReview, PhasedReviewItem } from './types'
import './phasedReview.css'

const stateLabel: Record<PhasedImageState, string> = {
  NOT_STARTED: 'Chưa tạo', GENERATING: 'Đang tạo', REGENERATING: 'Đang tạo lại', WAITING: 'Chờ kết nối',
  READY: 'Sẵn sàng', FAILED: 'Tạo lỗi', UNKNOWN: 'Chưa rõ kết quả',
}
const versionLabel: Record<PhasedImageVersion['status'], string> = { READY: 'Sẵn sàng', GENERATING: 'Đang tạo', FAILED: 'Tạo lỗi', UNKNOWN: 'Chưa rõ kết quả' }
const pad = (n: number) => String(n).padStart(2, '0')

function Preview({ version, alt, broken, onBroken }: { version?: PhasedImageVersion; alt: string; broken: boolean; onBroken: () => void }) {
  if (!version?.preview_url || broken) {
    const text = !version ? 'Chưa có ảnh' : version.status === 'GENERATING' ? 'Đang tạo ảnh…' : version.status === 'READY'
      ? 'Chưa tải được ảnh xem trước. Mở Google Flow rồi bấm Làm mới.' : versionLabel[version.status]
    return <div className="phased-placeholder">{text}</div>
  }
  return <img src={version.preview_url} alt={alt} loading="lazy" onError={onBroken} />
}

/** Image management for a running Phased Batch: every finished image is used by default;
 * the operator only regenerates a weak one or switches back to an older version. */
export function PhasedImageReview({ batchId, orientation, locked, refreshKey, actions, onContinued, muse = false }: {
  batchId: string; orientation: string; locked: boolean; refreshKey?: string; actions?: ReactNode; onContinued?: () => void
  /** Flow x Muse batch: Tab 2 hands the approved images to the Muse scheduler. */
  muse?: boolean
}) {
  const pause = usePhasedPauseState(batchId)
  const [review, setReview] = useState<PhasedReview | null>(null)
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [notice, setNotice] = useState('')
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [zipping, setZipping] = useState(false)
  const [open, setOpen] = useState<{ jobId: string; assetId: string | null; regenerate: boolean } | null>(null)
  const [prompt, setPrompt] = useState(''), [broken, setBroken] = useState<Set<string>>(new Set())
  const [regenImageCfg, setRegenImageCfg] = useState<FlowImageConfig>(defaultFlowImageConfig)
  const [retryMax, setRetryMax] = useState(5)
  const [uploadRows, setUploadRows] = useState<ManualImageRow[]>([])
  const [singleUpload, setSingleUpload] = useState(false)
  const [useImmediately, setUseImmediately] = useState(true)
  const singleInput = useRef<HTMLInputElement>(null)
  const batchInput = useRef<HTMLInputElement>(null)
  const uploadTarget = useRef<PhasedReviewItem | null>(null)
  const loading = useRef(false)
  const submitting = useRef(false)
  const zippingRef = useRef(false)
  const uploadRevision = useRef(0)
  const load = useCallback(async () => {
    if (loading.current) return
    loading.current = true
    const revision = uploadRevision.current
    try {
      const next = await phasedAPI.review(batchId)
      if (revision === uploadRevision.current) { setReview(next); setError('') }
    } catch {
      if (revision === uploadRevision.current) setError('Chưa đọc được trạng thái ảnh. Dữ liệu đã lưu không đổi; bấm Làm mới để thử lại.')
    }
    finally { loading.current = false }
  }, [batchId])
  useEffect(() => { void load() }, [load, refreshKey])
  const active = polling(review)
  useEffect(() => {
    if (!active) return
    const timer = window.setInterval(() => void load(), 4000)
    return () => window.clearInterval(timer)
  }, [active, load])

  const item = open && review ? review.items.find(i => i.job_id === open.jobId) : undefined
  const version = item && (item.versions.find(v => v.asset_id === open?.assetId) || shownVersion(item))
  const disabled = busy || locked
  const imageDisabled = disabled || pause.imagePaused
  const hybrid = review?.review_mode === 'HYBRID'
  // Keep finished products selected for ZIP even after video eligibility changes.
  useEffect(() => { setSelected(new Set()) }, [batchId])
  useEffect(() => {
    if (!review) return
    const selectable = new Set(review.items.filter(entry => entry.selected_asset_id).map(entry => entry.job_id))
    setSelected(prev => {
      const next = new Set([...prev].filter(id => selectable.has(id)))
      return next.size === prev.size ? prev : next
    })
  }, [review])
  const eligibleIds = review ? review.items.filter(entry => eligibleForVideo(entry, hybrid) && entry.selected_asset_id).map(entry => entry.job_id) : []
  const selectedCount = eligibleIds.filter(id => selected.has(id)).length
  const selectableIds = review ? review.items.filter(entry => entry.selected_asset_id).map(entry => entry.job_id) : []
  // The download packs exactly the image in use per ticked product: a job whose
  // selected_asset_id is set has a finished, server-verified image.
  const downloadable = review ? review.items.filter(entry => selected.has(entry.job_id) && entry.selected_asset_id) : []
  const allSelected = selectableIds.length > 0 && downloadable.length === selectableIds.length
  const markBroken = (id?: string) => id && setBroken(s => new Set(s).add(id))
  function toggle(id: string) {
    setSelected(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id); else next.add(id)
      return next
    })
  }
  function toggleAll() {
    setSelected(allSelected ? new Set() : new Set(selectableIds))
  }
  function seedRegenCfg(target: PhasedReviewItem, ver?: PhasedImageVersion | null): FlowImageConfig {
    const model = ver?.image_model ?? target.image_model
    if (model) return normalizeFlowImageSelection(model, ver?.image_thinking ?? target.image_thinking, ver?.image_resolution ?? target.image_resolution)
    return defaultFlowImageConfig()
  }
  function show(target: PhasedReviewItem, regenerate = false) {
    const shown = shownVersion(target)
    setOpen({ jobId: target.job_id, assetId: shown?.asset_id || null, regenerate })
    setPrompt(shown?.prompt || target.image_prompt)
    setRegenImageCfg(seedRegenCfg(target, shown))
    setError(''); setNotice('')
  }
  function step(delta: number) {
    if (!review || !item) return
    const index = review.items.findIndex(i => i.job_id === item.job_id) + delta
    if (index >= 0 && index < review.items.length) show(review.items[index])
  }
  async function mutate(action: () => Promise<PhasedReview>, success: string | ((next: PhasedReview) => string), { targetAware = false } = {}) {
    if (disabled || submitting.current) return false
    submitting.current = true
    setBusy(true); setError(''); setNotice('')
    try {
      const next = await action()
      setReview(next)
      setNotice(typeof success === 'function' ? success(next) : success)
      return true
    }
    catch (e) {
      const { status } = apiFailure(e)
      setError(!status || status >= 500 || status === 408
        ? 'Chưa xác định kết quả. Không gửi lại ngay; trạng thái đang được đọc lại.'
        : targetAware ? flowTargetError(e) ?? friendlyError(e)
          : friendlyError(e))
      await load()
      return false
    } finally { setBusy(false); submitting.current = false }
  }
  /** The one shared action for both modes: only the ticked eligible products
   * move on. HYBRID approves their exact images, submits missing clips and
   * starts the LAB scheduler scoped to this turn; PHASED advances to Flow clips. */
  async function startVideos() {
    if (!review || disabled || submitting.current) return
    const jobIds = review.items.filter(entry => selected.has(entry.job_id) && eligibleForVideo(entry, hybrid) && entry.selected_asset_id).map(entry => entry.job_id)
    if (!jobIds.length) return
    if (muse) {
      // Flow x Muse: approve the shown image of each ticked product, then hand
      // over to Tab 3, where the operator picks accounts and presses "Chạy lô".
      submitting.current = true
      setBusy(true); setError(''); setNotice('')
      try {
        const next = await museAPI.startSelected(batchId, jobIds) as { action?: { approved: string[]; already_approved: string[]; blocked: { reason: string }[] } }
        const action = next.action
        setSelected(new Set())
        const chosen = (action?.approved.length || 0) + (action?.already_approved.length || 0)
        setNotice(`Đã chốt ảnh ${chosen} sản phẩm. Chọn tài khoản Muse ở tab Quản lý video rồi bấm Chạy lô.${action?.blocked.length ? ` ${action.blocked.length} sản phẩm bị bỏ qua: ${action.blocked[0].reason}` : ''}`)
        void load()
        if (chosen) onContinued?.()
      } catch (e) {
        const { status } = apiFailure(e)
        setError(!status || status >= 500 || status === 408
          ? 'Chưa xác định kết quả. Không gửi lại ngay; trạng thái đang được đọc lại.'
          : friendlyError(e))
        await load()
      } finally { setBusy(false); submitting.current = false }
      return
    }
    if (!hybrid) {
      const ok = await mutate(() => phasedAPI.continueClips(batchId, jobIds),
        `Đã chuyển ${jobIds.length} sản phẩm đã chọn sang tạo clip; sản phẩm không chọn giữ ở giai đoạn ảnh.`)
      if (ok) onContinued?.()
      return
    }
    submitting.current = true
    setBusy(true); setError(''); setNotice('')
    try {
      const next = await vidsAPI.startBatch(batchId, jobIds)
      const action = next.action
      setSelected(new Set())
      setNotice(action ? bulkActionLabel(action) : 'Đã gửi yêu cầu tạo clip Google Vids cho sản phẩm đã chọn.')
      // The start payload is the Tab-3 video review (groups, no items/counts):
      // reload this tab instead of storing it here.
      void load()
      // Stay here while anything needs the operator's attention; otherwise
      // follow the work to the video tab.
      if (canFollowContinue(action)) onContinued?.()
    } catch (e) {
      const { status } = apiFailure(e)
      setError(!status || status >= 500 || status === 408
        ? 'Chưa xác định kết quả. Không gửi lại ngay; trạng thái đang được đọc lại.'
        : friendlyError(e))
      await load()
    } finally { setBusy(false); submitting.current = false }
  }
  async function chooseVersion(target: PhasedReviewItem, chosen: PhasedImageVersion) {
    await mutate(() => phasedAPI.select(batchId, target.job_id, chosen.asset_id), `Ảnh #${pad(target.position)} dùng phiên bản v${chosen.version}.`)
  }
  async function regenerate() {
    if (!item || imageDisabled || submitting.current) return
    const acceptUnknown = !!item.regenerate_requires_confirmation
    if (acceptUnknown && !confirmUnknownImage()) return
    const changed = prompt.trim() && prompt.trim() !== item.image_prompt ? prompt.trim() : undefined
    const flowImageOverride = review?.video_engine === 'GOOGLE_VIDS' ? undefined : regenImageCfg
    const ok = await mutate(() => phasedAPI.regenerate(batchId, item.job_id, item.current_asset_id, changed, acceptUnknown, flowImageOverride),
      'Đã gửi tạo lại. Ảnh mới sẽ tự được dùng khi tạo xong.', { targetAware: true })
    if (ok) setOpen({ jobId: item.job_id, assetId: null, regenerate: false })
  }
  async function quickRegenerate(target: PhasedReviewItem) {
    if (imageDisabled || submitting.current) return
    const acceptUnknown = !!target.regenerate_requires_confirmation
    if (acceptUnknown && !confirmUnknownImage()) return
    // One click = one request: reuse the selected version's prompt unchanged.
    const selected = shownVersion(target)?.prompt ?? target.image_prompt
    await mutate(() => phasedAPI.regenerate(batchId, target.job_id, target.current_asset_id, selected, acceptUnknown),
      'Đã gửi tạo lại. Ảnh mới sẽ tự được dùng khi tạo xong.', { targetAware: true })
  }
  function confirmUnknownImage() {
    return window.confirm('Lệnh trước có thể đã gửi hoặc còn chạy trên Google. Thay thế lệnh local không bảo đảm hủy trên Google; có thể tạo trùng ảnh và tốn quota hai lần. Vẫn tạo lại?')
  }
  async function retryUpload(target: PhasedReviewItem) {
    if (imageDisabled) return
    // One manual attempt; eligibility is re-checked server-side on every click.
    await mutate(() => fetchAPI<PhasedReview>(`/api/production/input-batches/${batchId}/phased/jobs/${target.job_id}/retry-upload`, { method: 'POST' }),
      'Đã gửi thử lại upload. Ảnh sẽ được tạo sau khi upload thành công.')
  }
  async function uploadManual(target: PhasedReviewItem, file: File, confirmedRatio: boolean, useNow: boolean) {
    const key = crypto.randomUUID()
    async function send(acceptRatio: boolean) {
      const next = await phasedAPI.uploadManual(batchId, target.job_id, file, target.current_asset_id, acceptRatio, key, useNow)
      ++uploadRevision.current // Ignore a poll that started before this write returned.
      setReview(next)
    }
    try {
      await send(confirmedRatio)
      return ''
    } catch (e) {
      const { status, detail } = apiFailure(e)
      if (!confirmedRatio && status === 422 && /lệch tỷ lệ/.test(detail)) {
        if (!window.confirm(`${detail} Vẫn dùng ảnh ${file.name} này?`)) return 'Bỏ qua'
        try {
          await send(true)
          return ''
        } catch (e2) { e = e2 }
      }
      return `${file.name}: ${apiFailure(e).detail || friendlyError(e)}`
    }
  }
  async function previewFiles(files: File[], items: PhasedReviewItem[], target?: PhasedReviewItem) {
    if (!files.length || disabled || submitting.current) return
    setSingleUpload(!!target)
    setUseImmediately(true)
    setUploadRows(matchManualImages(files, items, target))
    for (const file of files) {
      const aspectWarning = await manualImageAspectWarning(file)
      setUploadRows(rows => rows.map(row => row.file === file ? { ...row, aspectWarning } : row))
    }
  }

  async function confirmBatchFiles() {
    if (!review || disabled || submitting.current) return
    const rows = validateManualImages(uploadRows, review.items).filter(row => row.item && !row.error)
    if (!rows.length || rows.some(row => row.aspectWarning === undefined)) return
    setUploadRows([])
    submitting.current = true
    setBusy(true); setError(''); setNotice('')
    let done = 0
    const failures: string[] = []
    for (const row of rows) {
      if (!row.item) continue
      const failure = await uploadManual(row.item, row.file, row.aspectWarning === true, useImmediately)
      if (failure && failure !== 'Bỏ qua') failures.push(failure)
      if (!failure) done += 1
    }
    setNotice(`Đã tải ảnh tay ${done}/${rows.length} ảnh.`)
    if (failures.length) setError(failures.join(' · '))
    setBusy(false); submitting.current = false
  }
  /** One click = one ZIP save dialog: the server packs exactly the in-use image
   * of the ticked products. Read-only — no selection or image is changed. */
  async function downloadSelected() {
    if (!review || disabled || zippingRef.current || !downloadable.length) return
    zippingRef.current = true
    setZipping(true); setError('')
    try {
      const { blob, filename } = await phasedAPI.zipImages(batchId, downloadable.map(entry => entry.job_id))
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = filename || `anh-da-chon-${batchId.slice(0, 8)}.zip`
      document.body.appendChild(anchor); anchor.click(); anchor.remove()
      URL.revokeObjectURL(url)
      setNotice(`Đã tải ZIP gồm ${downloadable.length} ảnh.`)
    } catch (e) {
      setError(friendlyError(e))
    } finally { setZipping(false); zippingRef.current = false }
  }

  if (!review) return <section className="production-card phased-review"><h2>Quản lý ảnh</h2><PhasedPauseButton batchId={batchId} lane="image" />{error ? <p role="alert" className="production-error">{error}</p> : <p>Đang tải ảnh…</p>}</section>
  const c = review.counts
  const previewRows = validateManualImages(uploadRows, review.items)
  const validRows = previewRows.filter(row => row.item && !row.error)
  return <section className="production-card phased-review" style={{ ['--phased-aspect' as string]: orientation === 'VERTICAL' ? '9 / 16' : '16 / 9' }}>
    <div className="phased-toolbar phased-management-toolbar">
      <div><h2>Quản lý ảnh <span className="phased-count">{review.total} sản phẩm</span></h2>
        <p>Sẵn sàng {c.READY} · Đang tạo {c.GENERATING + c.NOT_STARTED + c.WAITING} · Đang tạo lại {c.REGENERATING} · Tạo lỗi {c.FAILED + c.UNKNOWN}</p></div>
      <div className="production-actions">{actions}<PhasedPauseButton batchId={batchId} lane="image" /><Button type="button" variant="outline" disabled={busy} onClick={() => void load()}>Làm mới</Button>
        <Button type="button" variant="outline" disabled={disabled || zipping || downloadable.length === 0} title="Tải đúng ảnh đang dùng của các sản phẩm đã chọn, gộp thành một file ZIP" onClick={() => void downloadSelected()}>{zipping ? 'Đang tải ảnh…' : `Tải ảnh đã chọn (${downloadable.length})`}</Button>
        {muse && <><input ref={singleInput} hidden type="file" onChange={e => { const file = e.target.files?.[0]; if (file && uploadTarget.current) void previewFiles([file], review.items, uploadTarget.current); e.target.value = '' }} />
          <input ref={batchInput} hidden type="file" multiple onChange={e => { void previewFiles(Array.from(e.target.files ?? []), review.items); e.target.value = '' }} />
          <Button type="button" variant="outline" disabled={disabled || !review.items.some(entry => entry.can_upload_manual)} onClick={() => batchInput.current?.click()}>Tải ảnh tay hàng loạt</Button></>}
        <Button type="button" disabled={disabled || selectedCount === 0 || pause.videoPaused} onClick={() => void startVideos()}>{continueLabel(selectedCount)}</Button></div>
    </div>
    <div className="phased-select-bar">
      <label className="phased-select-all">
        <input type="checkbox" checked={allSelected} ref={node => { if (node) node.indeterminate = downloadable.length > 0 && !allSelected }}
          disabled={disabled || selectableIds.length === 0} onChange={toggleAll} />
        Chọn tất cả
      </label>
      <small title={`Tải ${downloadable.length}/${selectableIds.length} ảnh · ${selectionLabel(selectedCount, eligibleIds.length)}`} aria-label={`Tải ${downloadable.length}/${selectableIds.length} ảnh · ${selectionLabel(selectedCount, eligibleIds.length)}`}>Đã chọn {downloadable.length}/{selectableIds.length} · Tạo video {selectedCount}/{eligibleIds.length}</small>
    </div>
    {hybrid
      ? <p className="phased-continue ready" role="status">{muse ? 'Chọn sản phẩm rồi bấm Tiếp tục tạo video: ảnh sẽ được chốt rồi chuyển sang tab Quản lý video để chọn tài khoản Muse và bấm Chạy lô.' : 'Chọn sản phẩm rồi bấm Tiếp tục tạo video: ảnh sẽ được chốt và clip Google Vids xếp hàng tự động; theo dõi ở tab Quản lý video.'}</p>
      : <p className={review.can_continue ? 'phased-continue ready' : 'phased-continue'} role="status">
        {review.can_continue ? `${review.eligible_count} sản phẩm có ảnh dùng được. Chỉ sản phẩm đã chọn được tạo clip; dừng khi đủ clip.` : review.continue_block_reason}</p>}
    <AutoRetryControls batchId={batchId} scope="image" onConfig={config => setRetryMax(config.max_attempts)} onSaved={load} />
    {(muse || !hybrid) && <IncludeRefToggle key={batchId} batchId={batchId} />}
    {(!hybrid || muse) && review.video_prompt_mode === 'JSON' && <PromptJSONPanel key={batchId} batchId={batchId}
      jobIds={downloadable.map(entry => entry.job_id)} total={review.items.length}
      prompted={review.items.filter(entry => entry.clips_total > 0).length} disabled={disabled} onApplied={load} onExported={load} />}
    {error && <p role="alert" className="production-notice production-error">{error}</p>}{notice && <p role="status" className="auto-batch-status">{notice}</p>}
    {uploadRows.length > 0 && <Dialog open onOpenChange={value => { if (!value) setUploadRows([]) }}>
      <DialogContent className="w-[calc(100vw-2rem)] sm:max-w-4xl">
        <DialogTitle>{singleUpload ? 'Xác nhận tải ảnh tay' : 'Xem trước ghép ảnh tay'}</DialogTitle>
        <DialogDescription>Kiểm tra sản phẩm từng dòng. Dòng thiếu sản phẩm hoặc bị chặn sẽ bỏ qua. Ảnh lệch 9:16 vẫn giữ nguyên khi xác nhận.</DialogDescription>
        {!singleUpload && <>
          <Button type="button" variant="outline" onClick={() => setUploadRows(rows => pairManualImagesByOrder(rows, review.items))}>Ghép theo thứ tự</Button>
          <small>Sắp theo tên file: file đầu → #01, file tiếp → #02. Có thể đổi lại từng dòng.</small>
        </>}
        <div className="max-h-[45vh] overflow-auto"><table className="w-full text-left"><thead><tr><th>File</th><th>Sản phẩm</th><th>Kết quả ghép</th><th>Tỷ lệ</th></tr></thead><tbody>
          {previewRows.map(({ file, item, error, aspectWarning }, index) => <tr key={`${file.name}-${index}`}>
            <td className="max-w-64 break-all p-2">{file.name}</td>
            <td className="p-2"><select disabled={singleUpload} className="max-w-56 rounded border bg-background p-1" aria-label={`Chọn sản phẩm cho ${file.name}`} value={item?.job_id ?? ''} onChange={event => {
              const target = review.items.find(entry => entry.job_id === event.target.value)
              setUploadRows(rows => rows.map(row => row.file === file ? { ...row, item: target } : row))
            }}>
              <option value="">Bỏ qua</option>
              {review.items.map(entry => <option key={entry.job_id} value={entry.job_id} disabled={!entry.can_upload_manual || entry.clips_started}>
                #{pad(entry.position)} · {entry.original_filename}{(!entry.can_upload_manual || entry.clips_started) ? ' (không thể tải)' : ''}
              </option>)}
            </select></td>
            <td className="p-2">{error || 'Hợp lệ'}</td>
            <td className={aspectWarning ? 'p-2 font-medium text-amber-500' : 'p-2'}>{aspectWarning === undefined ? 'Đang kiểm tra…' : aspectWarning === null ? 'Agent sẽ kiểm tra' : aspectWarning ? 'Lệch 9:16' : '9:16'}</td>
          </tr>)}
        </tbody></table></div>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={useImmediately} onChange={event => setUseImmediately(event.target.checked)} />
          Dùng ngay ảnh vừa tải
        </label>
        <Button type="button" disabled={disabled || !validRows.length || validRows.some(row => row.aspectWarning === undefined)} onClick={() => void confirmBatchFiles()}>Xác nhận tải ảnh</Button>
      </DialogContent>
    </Dialog>}
    <div className="phased-grid">{review.items.map(entry => {
      const shown = shownVersion(entry)
      const selectable = !!entry.selected_asset_id
      return <article key={entry.job_id} className={hybrid ? 'phased-card hybrid' : 'phased-card'} data-state={entry.image_state} data-selected={selected.has(entry.job_id)}>
        <div className="phased-thumb-wrap">
          <button type="button" className="phased-thumb" onClick={() => show(entry)} aria-label={`Xem lớn ảnh #${pad(entry.position)} ${entry.name}`}>
            <Preview version={shown} alt={`Ảnh #${pad(entry.position)}`} broken={!!shown && broken.has(shown.asset_id)} onBroken={() => markBroken(shown?.asset_id)} />
          </button>
          <label className="phased-check" title={selectable ? 'Chọn sản phẩm để tải ảnh; chỉ sản phẩm đủ điều kiện mới tạo video' : 'Sản phẩm chưa có ảnh đang dùng hợp lệ'}>
            <input type="checkbox" checked={selected.has(entry.job_id)} disabled={disabled || !selectable}
              onChange={() => toggle(entry.job_id)} aria-label={`Chọn sản phẩm #${pad(entry.position)} ${entry.name}`} />
          </label>
          <span className="phased-state" data-state={entry.image_state}>{stateLabel[entry.image_state]}</span>
        </div>
        <div className="phased-name-row">
          <strong className="phased-name" title={`${entry.name} · ${entry.original_filename}`}>#{pad(entry.position)} · {entry.original_filename}</strong>
        </div>
        <div className="phased-meta"><small>{shown ? `v${shown.version}/${entry.versions.length}${shown.image_engine === 'MUSE' ? ' · Muse' : shown.image_engine === 'MANUAL' ? ' · Tay' : flowImageLabel(shown.image_model, shown.image_thinking, shown.image_resolution) ? ` · ${flowImageLabel(shown.image_model, shown.image_thinking, shown.image_resolution)}` : ''}${entry.selection === 'MANUAL' ? ' · Đã chọn' : ''}` : '—'}</small>
          <div className="phased-card-actions">
            <div className="phased-card-action-row">
              <Button type="button" size="xs" variant="outline" disabled={imageDisabled || !entry.can_regenerate} title={entry.regenerate_block_reason || undefined} onClick={() => void quickRegenerate(entry)}>Tạo lại</Button>
              {muse && <Button type="button" size="xs" variant="outline" disabled={disabled || !entry.can_upload_manual} title={entry.manual_upload_block_reason || 'Dùng ảnh của bạn thay ảnh Flow cho sản phẩm này'} onClick={() => { uploadTarget.current = entry; singleInput.current?.click() }}>Tải ảnh tay</Button>}
            </div>
            <Button type="button" size="xs" variant="outline" disabled={imageDisabled || !entry.can_regenerate} title={entry.regenerate_block_reason || undefined} onClick={() => show(entry, true)}>Sửa prompt &amp; tạo lại</Button>
            {entry.can_retry_upload && <Button type="button" size="xs" variant="outline" disabled={imageDisabled} title={entry.retry_upload_reason || undefined} onClick={() => void retryUpload(entry)}>Thử lại upload ảnh tham chiếu</Button>}
          </div></div>
        {entry.error && <small className="phased-error">{entry.error}</small>}
        {entry.ai_export_stale && <small role="status" className="phased-hint">Ảnh đã đổi — hãy xuất lại gói ảnh cho AI</small>}
        {shown?.aspect_warning && <small className="phased-hint">Ảnh lệch 9:16 · giữ nguyên ảnh.</small>}
        {shown?.config_warning && <small role="status" className="phased-hint">{shown.config_warning}</small>}
        {entry.auto_count > 0 && <small role="status" className="phased-retry-state">{autoRetryLabel(entry.auto_count, retryMax, autoRetryState(entry.image_state === 'READY', entry.auto_count, retryMax))}</small>}
        {entry.clips_started && <small role="status">{clipLabel(entry)}</small>}
        {!entry.clips_started && hybrid && entry.selection === 'MANUAL' && <small role="status" className="phased-hint">Đã chốt ảnh · tạo clip ở tab Quản lý video.</small>}
        {!entry.clips_started && !entry.ready_for_video && !hybrid && <small className="phased-hint">{entry.video_block_reason}</small>}
      </article>
    })}</div>
    {item && <Dialog open onOpenChange={value => { if (!value && !busy) setOpen(null) }}>
      <DialogContent className="phased-lightbox" onKeyDown={e => { if (e.target instanceof HTMLTextAreaElement) return; if (e.key === 'ArrowLeft') step(-1); if (e.key === 'ArrowRight') step(1) }}>
        <DialogTitle>#{pad(item.position)} · {item.name}</DialogTitle>
        <DialogDescription>{item.original_filename} · {stateLabel[item.image_state]}</DialogDescription>
        <div className="phased-compare">
          <figure><figcaption>Ảnh sản phẩm gốc (Ref)</figcaption><div className="phased-stage">{item.ref_asset_url ? <img src={item.ref_asset_url} alt="Ảnh sản phẩm gốc" /> : <div className="phased-placeholder">Không có ảnh gốc</div>}</div></figure>
          <figure><figcaption>{version?.image_engine === 'MUSE' ? 'Ảnh Muse tạo' : version?.image_engine === 'MANUAL' ? 'Ảnh tải tay' : 'Ảnh Google Flow tạo'} · v{version?.version ?? '-'}{version && version.asset_id === item.selected_asset_id ? ' · Đang dùng' : ''}</figcaption>
            <div className="phased-stage"><Preview version={version} alt={`Ảnh tạo #${pad(item.position)}`} broken={!!version && broken.has(version.asset_id)} onBroken={() => markBroken(version?.asset_id)} /></div></figure>
        </div>
        <div className="phased-controls">
          {item.versions.length > 0 && <div className="phased-versions" aria-label="Các phiên bản ảnh">{item.versions.map(v => <button type="button" key={v.asset_id} aria-pressed={v.asset_id === version?.asset_id} onClick={() => setOpen({ ...open!, assetId: v.asset_id })}>
            v{v.version} · {v.asset_id === item.selected_asset_id ? 'Đang dùng' : versionLabel[v.status]}</button>)}</div>}
          <div className="production-actions">
            {version && version.status === 'READY' && (version.asset_id !== item.selected_asset_id || needsApproval(item, hybrid)) && <Button type="button" disabled={disabled || generating(item) || item.clips_started} onClick={() => void chooseVersion(item, version)}>{version.asset_id === item.selected_asset_id ? 'Chốt ảnh này để tạo clip' : 'Dùng phiên bản này'}</Button>}
            <Button type="button" variant="outline" disabled={imageDisabled || !item.can_regenerate} onClick={() => { const next = !open!.regenerate; if (next) { setPrompt(version?.prompt || item.image_prompt); setRegenImageCfg(seedRegenCfg(item, version)) } setOpen({ ...open!, regenerate: next }) }}>Sửa prompt &amp; tạo lại</Button>
          </div>
        </div>
        {(version?.error || (!item.can_regenerate && item.regenerate_block_reason)) && <small className="phased-hint">{version?.error || item.regenerate_block_reason}</small>}
        {version?.aspect_warning && <small className="phased-hint">Ảnh lệch tỷ lệ khung — Muse vẫn dùng đúng ảnh này, không tự cắt.</small>}
        {version?.config_warning && <small role="status" className="phased-hint">{version.config_warning}</small>}
        {version?.prompt && <details className="phased-hint"><summary>Prompt của v{version.version}{version.image_engine !== 'MUSE' && version.image_engine !== 'MANUAL' && flowImageLabel(version.image_model, version.image_thinking, version.image_resolution) ? ` · ${flowImageLabel(version.image_model, version.image_thinking, version.image_resolution)}` : ''}</summary><pre>{version.prompt}</pre></details>}
        {open?.regenerate && item.can_regenerate && <div className="phased-regenerate">
          {review?.video_engine !== 'GOOGLE_VIDS' && <div className="production-grid"><FlowImageModelFields value={regenImageCfg} disabled={disabled} onChange={setRegenImageCfg} /></div>}
          <label>Prompt tạo ảnh (chỉ áp dụng cho ảnh này)<textarea rows={3} disabled={disabled} value={prompt} onChange={e => setPrompt(e.target.value)} /></label>
          <div className="production-actions"><small>Chỉ tạo lại đúng ảnh này (không ảnh hưởng cấu hình lô hay ảnh khác). Phiên bản cũ được giữ; ảnh mới tự được dùng khi tạo xong.</small>
            <Button type="button" disabled={imageDisabled || !prompt.trim()} onClick={() => void regenerate()}>{busy ? 'Đang gửi…' : 'Tạo lại với cấu hình này'}</Button></div>
        </div>}
        {error && <p role="alert" className="production-error">{error}</p>}{notice && <p role="status" className="phased-hint">{notice}</p>}
        <div className="phased-nav"><Button type="button" variant="outline" disabled={item.job_id === review.items[0]?.job_id} onClick={() => step(-1)}>← Ảnh trước</Button><Button type="button" variant="outline" disabled={busy} onClick={() => setOpen(null)}>Đóng</Button><Button type="button" variant="outline" disabled={item.job_id === review.items[review.items.length - 1]?.job_id} onClick={() => step(1)}>Ảnh sau →</Button></div>
      </DialogContent>
    </Dialog>}
  </section>
}
