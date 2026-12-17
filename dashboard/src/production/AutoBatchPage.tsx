import { cloneBatchDraft } from './batchCenterHelpers'
import { FlowProjectSelect } from './FlowProjectSelect'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { fetchAPI } from '../api/client'
import { inputBatchAPI, videoPromptBody } from './api'
import { presetAPI } from './presetApi'
import { applyPreset, setDraftKolEnabled } from './autoPresetHelpers'
import type { AutoBatchDraft, BatchPageMode, MaterialOption, ProductionExecutionTarget, ProductionInputBatch, ProductionPreset, ProjectOption } from './types'
import { MuseConfigSection } from './MuseConfigSection'
import { museAPI } from './museApi'
import { MuseVideoReview } from './MuseVideoReview'
import { attachFilePreview } from './filePreview'
import { apiFailure, emptyDraft, executionRemaining, pageModeOf, friendlyError, isExecutionActive, isIdempotencyConflict, jsonVideoPrompts, missingClipPrompts, lastJobError, newBatchDraft, resizeClipPrompts, validFiles } from './autoBatchHelpers'
import { discardAttempt, nextAttemptKey } from './autoBatchIdempotency'
import { waitingLabel } from './waitingLabel'
import { VideoModelSelect } from './ProductionPages'
import { AutoBatchPromptEditor } from './AutoBatchPromptEditor'
import { AutoBatchReviewDialog, AutoBatchPresetPreview, AutoBatchPreRun, AutoBatchEditChanges } from './AutoBatchReview'
import { BatchCleanup } from './BatchCleanup'
import { AutoBatchSummary } from './AutoBatchSummary'
import { PhasedImageReview } from './PhasedImageReview'
import { PhasedVideoReview } from './PhasedVideoReview'
import { usePhasedPauseState } from './PhasedPauseControls'
import { FlowTargetSwitch } from './FlowTargetSwitch'
import { HybridVidsSection } from './HybridVidsSection'
import { HybridLabControl } from './HybridLabControl'
import { VidsAccountsPanel, type VidsAccountsHandle } from './VidsAccountsPanel'
import { workspaceTabs, workspaceTab, PhasedFinalLibrary, type WorkspaceTab } from './phasedWorkspace'
import { defaultFlowImageConfig, FlowImageModelFields } from './FlowImageModelFields'
import './phasedWorkspace.css'
import './autoBatch.css'

const DRAFT_KEY = 'flowkit.production.autoBatch.draft.v1'
const PLAN_KEY = 'flowkit.production.autoBatch.plan.v1'
/** Phased plans keep their own draft/plan slots so the two modes never restore each other's work. */
const STORAGE: Record<BatchPageMode, { draft: string; plan: string }> = {
  AUTO: { draft: DRAFT_KEY, plan: PLAN_KEY },
  PHASED: { draft: 'flowkit.production.phasedBatch.draft.v1', plan: 'flowkit.production.phasedBatch.plan.v1' },
  HYBRID: { draft: 'flowkit.production.hybridBatch.draft.v1', plan: 'flowkit.production.hybridBatch.plan.v1' },
  MUSE: { draft: 'flowkit.production.museBatch.draft.v1', plan: 'flowkit.production.museBatch.plan.v1' },
}
const ROUTE: Record<BatchPageMode, string> = { AUTO: '/production/bulk/auto', PHASED: '/production/bulk/phased', HYBRID: '/production/bulk/hybrid', MUSE: '/production/bulk/muse' }
function storedDraft(key: string): Partial<AutoBatchDraft> {
  try { return JSON.parse(localStorage.getItem(key) || '{}') } catch { return {} }
}
const MATERIALIZE_KEY = 'flowkit.production.autoBatch.materializeKey.v1'
const EXECUTE_KEY = 'flowkit.production.autoBatch.executeKey.v1'
type DraftEdit = { editable: boolean; reason: string | null; restriction: string; revision: string; batch: ProductionInputBatch & { preset_id?: string | null; preset_name_at_creation?: string | null } }
function editDraft(batch: DraftEdit['batch']): AutoBatchDraft {
  return { ...inputBatchAPI.toDraft(batch), applied_preset: batch.preset_id ? { preset_id: batch.preset_id, preset_name_at_creation: batch.preset_name_at_creation || '', preset_kol_asset_id: null, kol_asset: null } : null }
}
type Review = { kind: 'preset'; preset: ProductionPreset; before: string; kol: File | null }
  | { kind: 'edit'; before: AutoBatchDraft; after: AutoBatchDraft }
  | { kind: 'draft' | 'execute'; plan: ProductionInputBatch; target?: ProductionExecutionTarget; runAll?: boolean }
function savedConfig(draft: AutoBatchDraft) { return JSON.stringify(inputBatchAPI.toDraft(draft as ProductionInputBatch)) }
function reviewVersion(plan: ProductionInputBatch) {
  return JSON.stringify({ config: savedConfig(plan), id: plan.id, updated_at: plan.updated_at, materialized_at: plan.materialized_at,
    items: plan.items.map(i => [i.id, i.job_id, i.ref_asset?.id ?? null]), kol: plan.kol_asset?.id,
    summary: plan.summary, stages: plan.stage_summary, execution: plan.execution,
    jobs: plan.jobs.map(j => ({ id: j.id, project: j.flowkit_project_id, model: j.video_model_key, status: j.status, prompt: j.image_prompt, clips: j.clips.map(c => [c.id, c.prompt, c.status]) })) })
}
function missingPlan(plan: ProductionInputBatch, projects: ProjectOption[], mode: BatchPageMode = 'AUTO') {
  return [!plan.name.trim() && 'Tên lô', plan.image_engine !== 'MUSE' && !projects.some(p => p.id === plan.flowkit_project_id) && 'Dự án đang hoạt động',
    !plan.material && 'Phong cách', !plan.items.length && 'Ảnh sản phẩm', !plan.image_prompt.trim() && 'Prompt tạo ảnh',
    missingClipPrompts(plan) && 'Prompt từng clip', plan.kol_enabled && !plan.kol_asset && 'Ảnh KOL',
    mode === 'HYBRID' && !plan.vids_profile_id && 'Tài khoản Google Vids'].filter(Boolean)
}
function draftEndpointError(error: unknown, saving = false) {
  const { status, detail } = apiFailure(error)
  if (status === 404 || status === 405) return 'Agent chưa hỗ trợ chỉnh sửa nháp hoặc lô không còn tồn tại (HTTP ' + status + '). Kiểm tra phiên bản agent; nếu chưa nạp bản mới, cần khởi động lại khi an toàn, rồi bấm Làm mới trạng thái.'
  if (status === 409) return 'Cấu hình đã thay đổi hoặc job không còn được sửa. ' + detail + ' Hủy chỉnh sửa để tải lại dữ liệu đã lưu.'
  if (status === 422) return 'Agent từ chối cấu hình (HTTP 422). Kiểm tra dự án, phong cách và các prompt. Hủy chỉnh sửa để đọc lại dữ liệu.'
  if (status === 401 || status === 403) return 'Agent từ chối quyền truy cập (HTTP ' + status + '). Kiểm tra kết nối và quyền truy cập agent.'
  if (saving) return 'Không xác nhận được việc lưu thay đổi' + (status ? ` (HTTP ${status})` : ' do mất kết nối') + '. Sản xuất vẫn khóa. Hủy chỉnh sửa để đọc lại dữ liệu từ agent; không gửi lại ngay.'
  return (status ? `Không đọc được điều kiện chỉnh sửa (HTTP ${status}).` : 'Không kết nối được agent để kiểm tra chỉnh sửa.') + ' Chưa gửi yêu cầu thay đổi. Kiểm tra agent rồi bấm Làm mới trạng thái.'
}
const targetName: Record<ProductionExecutionTarget, string> = { IMAGE: 'ảnh', CLIPS: 'clip', FINAL: 'video cuối' }

function safeDraft(key = DRAFT_KEY): AutoBatchDraft {
  try { return { ...emptyDraft, ...JSON.parse(localStorage.getItem(key) || '{}') } } catch { return emptyDraft }
}
function keyFor(name: string) {
  let key = localStorage.getItem(name)
  if (!key) { key = crypto.randomUUID(); localStorage.setItem(name, key) }
  return key
}
function FileThumb({ file }: { file: File }) {
  const ref = useRef<HTMLImageElement>(null)
  useEffect(() => { if (ref.current) return attachFilePreview(ref.current, file) }, [file])
  return <img ref={ref} alt="Ảnh chờ tải lên" />
}
function actionKey(plan: ProductionInputBatch, target: ProductionExecutionTarget) {
  const completed = target === 'IMAGE' ? plan.stage_summary.images_completed : target === 'CLIPS' ? plan.stage_summary.clips_completed : plan.stage_summary.finals_completed
  return keyFor(`${EXECUTE_KEY}.${plan.id}.${target}.${completed}`)
}
function stateText(done: boolean, status: string, active: boolean, error?: string | null) {
  if (done) return 'Hoàn tất'
  if (status === 'FAILED') return 'Lỗi'
  if (status === 'WAITING_CONNECTION') return waitingLabel(error)
  if (active) return 'Đang chạy'
  return 'Chờ chạy'
}
export function AutoBatchPage({ mode = 'AUTO' }: { mode?: BatchPageMode } = {}) {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const tab = workspaceTab(searchParams.get('tab'))
  // Per-mode slots deliberately shadow the AUTO constants so every storage call below is mode-scoped.
  // PHASED and HYBRID share the four-tab phased workspace; HYBRID only adds the Vids config section.
  // MUSE (Flow x Muse) is a HYBRID batch on the Muse engine: same four tabs, its own
  // Tab 1 section and Tab 3 scheduler; the Google Vids sections stay HYBRID-only.
  const phased = mode !== 'AUTO', hybrid = mode === 'HYBRID', muse = mode === 'MUSE', external = hybrid || muse
  const { draft: DRAFT_KEY, plan: PLAN_KEY } = STORAGE[mode]
  const [labRevision, setLabRevision] = useState(0)
  const labReady = useCallback(() => setLabRevision(value => value + 1), [])
  // A phased/hybrid draft carries review_mode into its create payload and idempotency fingerprint.
  const cloneId = searchParams.get('clone')
  const [draft, setDraft] = useState<AutoBatchDraft>(() => cloneId ? newBatchDraft(mode)
    : muse ? { ...newBatchDraft('MUSE'), ...storedDraft(DRAFT_KEY), review_mode: 'HYBRID', video_engine: 'MUSE' }
    : phased ? { ...safeDraft(DRAFT_KEY), review_mode: mode as 'PHASED' | 'HYBRID' } : safeDraft(DRAFT_KEY))
  const [plan, setPlan] = useState<ProductionInputBatch | null>(null)
  const accountsRef = useRef<VidsAccountsHandle>(null)
  const [accountsDraftKey, setAccountsDraftKey] = useState(0)
  const [museImagesEnabled, setMuseImagesEnabled] = useState(false)
  useEffect(() => {
    if (muse) void museAPI.imageCapability().then(value => setMuseImagesEnabled(value.enabled)).catch(() => setMuseImagesEnabled(false))
  }, [muse])
  const [projects, setProjects] = useState<ProjectOption[]>([]), [materials, setMaterials] = useState<MaterialOption[]>([])
  const [files, setFiles] = useState<File[]>([]), [kolFile, setKolFile] = useState<File | null>(null)
  const [actionBusy, setBusy] = useState(false), [error, setError] = useState(''), [success, setSuccess] = useState('')
  const [cleanupLocked, setCleanupLocked] = useState(false)
  const [restoredPlanId, setRestoredPlanId] = useState(() => {
    if (typeof window === 'undefined' || cloneId) return ''
    const requested = new URLSearchParams(window.location.search).get('plan')
    try { return requested || localStorage.getItem(PLAN_KEY) || '' } catch { return requested || '' }
  })
  const busy = actionBusy || cleanupLocked
  const [presets, setPresets] = useState<ProductionPreset[]>([]), [selectedPresetId, setSelectedPresetId] = useState(''), [presetError, setPresetError] = useState('')
  const [editing, setEditing] = useState(false), [editInfo, setEditInfo] = useState<DraftEdit | null>(null), [editFailed, setEditFailed] = useState(false)
  const [editError, setEditError] = useState('')
  const [review, setReview] = useState<Review | null>(null), [reviewError, setReviewError] = useState('')
  const [draftUnknown, setDraftUnknown] = useState(false)
  const [uncertain, setUncertain] = useState(false), [monitorId, setMonitorId] = useState('')
  const submitLock = useRef(false), reviewTrigger = useRef<HTMLElement | null>(null)
  const refreshing = useRef(false)
  const materialized = !!plan?.materialized_at
  const readOnly = materialized && !editing
  const active = !!plan && isExecutionActive(plan.execution)
  const draftGate = materialized && plan!.jobs.every(j => j.status === 'DRAFT')
    && (!!editError || !editInfo?.editable || editInfo.batch.id !== plan!.id || editInfo.batch.updated_at !== plan!.updated_at)
  const executionLocked = busy || uncertain || draftUnknown || editing || editFailed || active || draftGate
  // Phased: only never-started jobs go through the batch run; a failed image uses its own "Tạo lại".
  const phasedPending = plan ? plan.execution.filter(item => item.status === 'DRAFT' && !item.image_completed).length : 0
  const pauseState = usePhasedPauseState(phased && plan?.materialized_at ? plan.id : '')
  // Once a phased batch has started, image management replaces the long setup form.
  const phasedStarted = phased && !!plan?.materialized_at && phasedPending < plan.execution.length
  function changeTab(next: WorkspaceTab) {
    setSearchParams(previous => {
      const query = new URLSearchParams(previous)
      query.set('tab', next)
      if (plan) query.set('plan', plan.id)
      return query
    }, { replace: true })
  }
  const refresh = useCallback(async (id: string) => {
    const value = await inputBatchAPI.get(id)
    setPlan(value); setDraft(inputBatchAPI.toDraft(value))
    return value
  }, [])

  useEffect(() => {
    Promise.all([fetchAPI<ProjectOption[]>('/api/projects'), fetchAPI<MaterialOption[]>('/api/materials')]).then(([ps, ms]) => {
      const active = ps.filter(p => p.status === 'ACTIVE'); setProjects(active); setMaterials(ms)
      setDraft(value => ({ ...value, material: value.material || ms[0]?.id || 'realistic' }))
    }).catch(() => setError('Chưa tải được dự án và phong cách. Hãy kiểm tra agent rồi tải lại trang.'))
    presetAPI.list(false).then(setPresets).catch(() => setPresetError('Chưa tải được danh sách preset. Auto Batch vẫn có thể dùng thủ công.'))
    if (cloneId) {
      setBusy(true)
      inputBatchAPI.get(cloneId).then(source => {
        const owner = pageModeOf(source)
        if (owner !== mode) { navigate(`${ROUTE[owner]}?clone=${encodeURIComponent(cloneId)}`, { replace: true }); return }
        const copy = cloneBatchDraft(source)
        localStorage.removeItem(PLAN_KEY)
        localStorage.setItem(DRAFT_KEY, JSON.stringify(copy))
        setPlan(null); setRestoredPlanId(''); setDraft(copy); setFiles([]); setKolFile(null)
        setSuccess('Đã mở bản nhập mới, chưa lưu hoặc tạo media. Project và tab Flow được giữ nguyên và sẽ được xác minh lại khi chạy; hãy chọn lại ảnh sản phẩm và KOL; preset không được tự áp dụng.')
        navigate(ROUTE[mode], { replace: true })
      }).catch(() => setError('Không đọc được cấu hình lô gốc. Chưa sao chép dữ liệu.')).finally(() => setBusy(false))
      return
    }
    const requested = new URLSearchParams(window.location.search).get('plan')
    const id = requested || localStorage.getItem(PLAN_KEY)
    if (id) inputBatchAPI.get(id).then(value => { const owner = pageModeOf(value); if (owner !== mode) { if (!requested) localStorage.removeItem(PLAN_KEY); navigate(`${ROUTE[owner]}?plan=${value.id}`, { replace: true }); return } if (requested) localStorage.setItem(PLAN_KEY, value.id); setPlan(value); setDraft(inputBatchAPI.toDraft(value)); if (!value.materialized_at || localStorage.getItem(`${MATERIALIZE_KEY}.pending.${value.id}`)) { setDraftUnknown(true); void reconcileMaterialization(value) } }).catch(() => { if (requested) setError('Không mở được kế hoạch được yêu cầu từ trang Storage & Cleanup. Kế hoạch có thể đã bị xoá hoặc không còn khả dụng.'); else if (!localStorage.getItem(`flowkit.production.batchCleanup.pending.v1.${id}`)) localStorage.removeItem(PLAN_KEY) })
  }, [])
  useEffect(() => {
    if (plan) return
    const timer = setTimeout(() => localStorage.setItem(DRAFT_KEY, JSON.stringify({ ...draft, pending_file_names: files.map(f => f.name), pending_kol_name: kolFile?.name })), 250)
    return () => clearTimeout(timer)
  }, [draft, DRAFT_KEY, files, kolFile, plan])
  useEffect(() => {
    if ((!plan && (draft.name || files.length)) || (plan && !readOnly)) {
      const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = '' }
      window.addEventListener('beforeunload', warn); return () => window.removeEventListener('beforeunload', warn)
    }
  }, [draft.name, files.length, plan, readOnly])
  useEffect(() => {
    if (!plan?.materialized_at || !active) return
    const timer = window.setInterval(async () => {
      if (refreshing.current) return
      refreshing.current = true
      try { await refresh(plan.id) } catch { /* keep persisted state and retry on the next tick */ } finally { refreshing.current = false }
    }, 3000)
    return () => window.clearInterval(timer)
  }, [active, plan?.id, plan?.materialized_at, refresh])

  useEffect(() => {
    if (!plan?.materialized_at || editing) return
    let current = true
    fetchAPI<DraftEdit>(`/api/production/input-batches/${plan.id}/draft-edit`).then(value => { if (current) { setEditInfo(value); setEditError('') } })
      .catch(e => { if (current) { setEditInfo(null); setEditError(draftEndpointError(e)) } })
    return () => { current = false }
  }, [plan, editing])
  async function beginEdit() {
    if (!plan || busy || uncertain || draftUnknown) return
    setBusy(true); setError('')
    try {
      const value = await fetchAPI<DraftEdit>(`/api/production/input-batches/${plan.id}/draft-edit`)
      setEditInfo(value); setEditError('')
      if (!value.editable) { setError(value.reason || 'Chưa đủ điều kiện chỉnh sửa.'); return }
      setPlan(value.batch); setDraft(editDraft(value.batch)); setFiles([]); setKolFile(null); setEditing(true); setEditFailed(false); setSuccess('')
    } catch (e) { setEditInfo(null); setEditError(draftEndpointError(e)) }
    finally { setBusy(false) }
  }
  async function cancelEdit() {
    if (!plan || busy) return
    setBusy(true)
    try {
      const value = await fetchAPI<DraftEdit>(`/api/production/input-batches/${plan.id}/draft-edit`)
      setPlan(value.batch); setDraft(inputBatchAPI.toDraft(value.batch)); setEditInfo(value); setEditing(false); setEditFailed(false); setEditError(''); setError(''); setSuccess('Đã tải lại cấu hình đã lưu.')
    } catch (e) { setEditFailed(true); setEditError(draftEndpointError(e)); setError('Chưa đọc lại được cấu hình đã lưu. Sản xuất vẫn khóa.') }
    finally { setBusy(false) }
  }
  const clipCount = draft.clip_prompts.length
  const jsonPrompts = (mode === 'PHASED' || muse) && jsonVideoPrompts(draft)
  const effectiveKolAsset = plan?.kol_asset || draft.applied_preset?.kol_asset
  const invalid = !draft.name.trim() || (draft.image_engine !== 'MUSE' && !draft.flowkit_project_id) || !draft.material || !draft.image_prompt.trim() || missingClipPrompts(draft) || (!plan && !files.length) || (draft.kol_enabled && !(effectiveKolAsset || kolFile)) || (mode === 'HYBRID' && !draft.vids_profile_id)
  const unsaved = !!plan && (savedConfig(draft) !== savedConfig(plan) || !!files.length || !!kolFile)
  const step = materialized && !editing ? 3 : plan && !unsaved ? 2 : 1
  function reviewFocus() { reviewTrigger.current = document.activeElement instanceof HTMLElement ? document.activeElement : null }
  function update<K extends keyof AutoBatchDraft>(key: K, value: AutoBatchDraft[K]) { setDraft(current => ({ ...current, [key]: value })) }
  function toggleJsonPrompts(enabled: boolean) {
    setDraft(current => ({ ...current, review_mode: muse ? 'HYBRID' : 'PHASED', video_prompt_mode: enabled ? 'JSON' : 'COMMON',
      clip_prompts: current.clip_prompts.length ? current.clip_prompts : ['', ''] }))
  }
  // Deliberate "Tạo lô mới": blank the form and land on the clean route so a finished/started
  // batch never blocks a new one. Drops ONLY this mode's own restore pointer + local draft
  // (never the whole storage, never the other mode's slots); makes no backend call and never
  // deletes the saved batch — it stays reachable via Danh sách video or an explicit ?plan= URL.
  function startNewBatch() {
    if (busy) return
    if (unsaved && !window.confirm('Bắt đầu lô mới? Thay đổi chưa lưu của lô hiện tại sẽ bị bỏ. Lô đã lưu trước đó vẫn còn và có thể mở lại từ Danh sách video.')) return
    try { localStorage.removeItem(PLAN_KEY); localStorage.removeItem(DRAFT_KEY) } catch { /* blocked storage: the state reset below still yields a clean form */ }
    discardAttempt()
    setPlan(null); setRestoredPlanId(''); setDraft(newBatchDraft(mode)); setAccountsDraftKey(value => value + 1)
    setFiles([]); setKolFile(null)
    setEditing(false); setEditInfo(null); setEditFailed(false); setEditError('')
    setUncertain(false); setDraftUnknown(false)
    setReview(null); setReviewError(''); setPresetError(''); setSelectedPresetId(''); setMonitorId('')
    setError(''); setSuccess('')
    navigate(ROUTE[mode], { replace: true })
  }
  async function saveAsPreset() {
    if (busy || plan || jsonPrompts || !draft.image_prompt.trim() || missingClipPrompts(draft)) return
    const name = window.prompt('Tên preset mới:')?.trim()
    if (!name) return
    if (draft.kol_enabled && !kolFile) { setPresetError('Để lưu KOL thành preset mới, hãy chọn lại tệp KOL để tạo quyền sở hữu độc lập.'); return }
    setBusy(true); setPresetError(''); setSuccess('')
    try {
      const presetImgCfg = draft.image_engine === 'MUSE' ? {} : { image_model: draft.image_model ?? null, image_thinking: draft.image_thinking ?? null, image_resolution: draft.image_resolution ?? null }
      let created = await presetAPI.create({ name, description: '', orientation: draft.orientation, material: draft.material || 'realistic', image_prompt: draft.image_prompt, clip_prompts: [...draft.clip_prompts], kol_enabled: false, ...presetImgCfg, video_model_key: draft.video_model_key, vids_model: draft.vids_model, vids_aspect_ratio: draft.vids_aspect_ratio, vids_duration_sec: draft.vids_duration_sec })
      if (draft.kol_enabled) {
        if (kolFile) created = await presetAPI.uploadKol(created.id, kolFile)
        else if (draft.applied_preset?.kol_asset) throw new Error('Để lưu KOL thành preset mới, hãy chọn lại tệp KOL; dữ liệu preset hiện tại không được chia sẻ quyền sở hữu.')
        else throw new Error('Hãy chọn ảnh KOL trước khi lưu preset.')
      }
      setPresets(current => [created, ...current]); setSelectedPresetId(created.id)
      setSuccess(`Đã lưu preset mới: ${created.name}. Lô hiện tại không thay đổi.`)
    } catch (e) { setPresetError(friendlyError(e)) } finally { setBusy(false) }
  }
  async function updateAppliedPreset() {
    const applied = draft.applied_preset
    if (!applied || busy || plan || jsonPrompts || !window.confirm(`Cập nhật preset “${applied.preset_name_at_creation}” bằng cấu hình hiện tại? Lịch sử đã tạo không thay đổi.`)) return
    setBusy(true); setPresetError(''); setSuccess('')
    try {
      const live = await presetAPI.get(applied.preset_id)
      const presetImgCfg = draft.image_engine === 'MUSE' ? {} : { image_model: draft.image_model ?? null, image_thinking: draft.image_thinking ?? null, image_resolution: draft.image_resolution ?? null }
      let changed = await presetAPI.update(live, { name: live.name, description: live.description || '', orientation: draft.orientation, material: draft.material || 'realistic', image_prompt: draft.image_prompt, clip_prompts: [...draft.clip_prompts], kol_enabled: draft.kol_enabled && Boolean(live.kol_asset), ...presetImgCfg, video_model_key: draft.video_model_key, vids_model: draft.vids_model, vids_aspect_ratio: draft.vids_aspect_ratio, vids_duration_sec: draft.vids_duration_sec })
      if (draft.kol_enabled && kolFile) changed = await presetAPI.uploadKol(changed.id, kolFile)
      if (!draft.kol_enabled && changed.kol_asset) changed = await presetAPI.removeKol(changed.id)
      setPresets(current => current.map(p => p.id === changed.id ? changed : p))
      setDraft(current => applyPreset(current, changed)); setKolFile(null)
      setSuccess(`Đã cập nhật preset: ${changed.name}. Lịch sử cũ vẫn giữ snapshot riêng.`)
    } catch (e) { setPresetError(friendlyError(e)) } finally { setBusy(false) }
  }
  async function applySelectedPreset() {
    if (!selectedPresetId || busy || (plan && !editing) || submitLock.current) return
    reviewFocus(); submitLock.current = true; setBusy(true); setPresetError(''); setReviewError('')
    try {
      const preset = await presetAPI.get(selectedPresetId)
      if (preset.archived_at) { setPresetError('Preset này đã được lưu trữ. Hãy chọn preset đang hoạt động.'); return }
      setReview({ kind: 'preset', preset, before: JSON.stringify(draft), kol: kolFile })
    } catch (e) { setPresetError(friendlyError(e)) } finally { setBusy(false); submitLock.current = false }
  }
  function changeClipCount(count: number) {
    const next = Math.max(1, Math.min(5, count))
    if (next < clipCount && draft.clip_prompts.slice(next).some(p => p.trim()) && !window.confirm('Các prompt clip phía sau sẽ bị xoá. Bạn có muốn tiếp tục?')) return
    update('clip_prompts', resizeClipPrompts(draft.clip_prompts, next))
  }
  function chooseFiles(next: File[]) {
    if (!validFiles(next)) { setError('Chọn tối đa 100 ảnh mỗi lần, JPEG/PNG/WebP, tối đa 20 MB/ảnh và tổng dưới 400 MB.'); return }
    setError(''); setFiles(next)
  }
  async function savePlan(e: React.FormEvent) {
    e.preventDefault(); if (invalid || busy || uncertain || draftUnknown) return
    if (editing && editInfo) {
      if (editFailed) return
      reviewFocus(); setReviewError(''); setReview({ kind: 'edit', before: editDraft(editInfo.batch), after: structuredClone(draft) }); return
    }
    setBusy(true); setError(''); setSuccess('')
    try {
      let current = plan
      if (!current) {
        // One attempt per exact create payload: an edited plan gets a new key,
        // while a retry of the same payload keeps the previous key.
        current = await inputBatchAPI.create(draft, nextAttemptKey(draft, files, draft.kol_enabled ? kolFile : null).key)
        localStorage.setItem(PLAN_KEY, current.id); setPlan(current)
      } else {
        current = await inputBatchAPI.update(current.id, draft, current.updated_at, current.video_model_key); setPlan(current)
      }
      if (files.length) { current = await inputBatchAPI.uploadRefs(current.id, files); setFiles([]) }
      if (draft.kol_enabled && kolFile) { current = await inputBatchAPI.uploadKol(current.id, kolFile); setKolFile(null) }
      current = (await refresh(current.id)) || current
      if (mode === 'HYBRID') {
        try {
          if (!accountsRef.current) throw new Error('Chưa đọc được cấu hình tài khoản Google Vids.')
          await accountsRef.current.saveForBatch(current.id)
        } catch (cause) {
          setError(`Kế hoạch đã lưu, nhưng cấu hình tài khoản chưa lưu: ${friendlyError(cause)} Kiểm tra mục Google Vids và bấm Lưu tại đó.`)
          return
        }
      }
      localStorage.removeItem(DRAFT_KEY); setSuccess('Đã lưu kế hoạch trên agent. Tải lại trang sẽ không tạo lô hoặc tải ảnh trùng.')
    } catch (e) {
      // A key already bound to different input can never succeed again: drop it so
      // the operator's next save sends this plan with a defensible new key.
      if (isIdempotencyConflict(e)) discardAttempt()
      const { status } = apiFailure(e)
      const unknown = !status || status >= 500 || status === 408
      if (unknown) setUncertain(true)
      const message = unknown ? 'Chưa xác định kết quả lưu kế hoạch. Không gửi lại ngay; kiểm tra dữ liệu đã lưu và trạng thái kết nối trước.' : friendlyError(e)
      setError(message); if (plan && /nơi khác/.test(message)) await refresh(plan.id)
    } finally { setBusy(false) }
  }
  async function removeItem(id: string) {
    if (!plan || busy || !window.confirm('Bỏ ảnh sản phẩm này khỏi lô?')) return
    setBusy(true); setError(''); try { setPlan(await inputBatchAPI.removeItem(plan.id, id)) } catch (e) { setError(friendlyError(e)) } finally { setBusy(false) }
  }
  async function moveItem(index: number, direction: number) {
    if (!plan || busy) return
    const ids = plan.items.map(i => i.id), target = index + direction
    if (target < 0 || target >= ids.length) return
    ;[ids[index], ids[target]] = [ids[target], ids[index]]
    setBusy(true); try { setPlan(await inputBatchAPI.reorder(plan.id, ids)) } catch (e) { setError(friendlyError(e)) } finally { setBusy(false) }
  }
  async function toggleKol(enabled: boolean) {
    if (!plan) { setDraft(current => setDraftKolEnabled(current, enabled)); if (!enabled) setKolFile(null); return }
    if (!enabled && plan.kol_asset && !window.confirm('Bỏ ảnh KOL khỏi kế hoạch này?')) return
    setBusy(true); setError('')
    try {
      let current = plan
      if (!enabled && current.kol_asset) current = await inputBatchAPI.removeKol(current.id)
      current = await inputBatchAPI.update(current.id, { ...draft, kol_enabled: enabled }, current.updated_at, current.video_model_key)
      setPlan(current); setDraft(inputBatchAPI.toDraft(current)); if (!enabled) setKolFile(null)
    } catch (e) { setError(friendlyError(e)) } finally { setBusy(false) }
  }
  async function openBatchReview(kind: 'draft' | 'execute', target?: ProductionExecutionTarget, runAll = false) {
    if (!plan || busy || submitLock.current || uncertain || draftUnknown || editing || editFailed || (kind === 'draft' && (invalid || unsaved || readOnly)) || (kind === 'execute' && (!readOnly || executionLocked))) return
    reviewFocus(); submitLock.current = true; setBusy(true); setError(''); setReviewError('')
    try {
      const latest = await inputBatchAPI.get(plan.id)
      setPlan(latest); setDraft(inputBatchAPI.toDraft(latest))
      setReview({ kind, plan: latest, target, runAll })
    } catch { setError('Chưa đọc được trạng thái đã lưu. Chưa gửi yêu cầu tạo job hoặc chạy sản xuất.') }
    finally { setBusy(false); submitLock.current = false }
  }
  function materialize() { void openBatchReview('draft') }
  function execute(target: ProductionExecutionTarget, runAll = false) { void openBatchReview('execute', target, runAll) }
  async function reconcileMaterialization(value: ProductionInputBatch) {
    try {
      const result = await fetchAPI<{ batch_id: string; state: string; batch: ProductionInputBatch | null }>(`/api/production/input-batches/${value.id}/materialization-status`)
      if (result.batch_id !== value.id || !result.batch || result.batch.id !== value.id || !['MATERIALIZED', 'NOT_MATERIALIZED'].includes(result.state)) throw new Error('Unresolved materialization')
      setPlan(result.batch)
      if (result.state === 'MATERIALIZED') setDraft(inputBatchAPI.toDraft(result.batch))
      setDraftUnknown(false); localStorage.removeItem(`${MATERIALIZE_KEY}.pending.${value.id}`)
      setError(''); setSuccess(result.state === 'MATERIALIZED' ? 'Job nháp đã tạo.' : 'Kế hoạch đã lưu. Agent xác nhận chưa tạo job nháp.')
      return result.state
    } catch {
      setDraftUnknown(true); setError('Chưa xác định được kết quả — cần kiểm tra. Chưa đối soát được với agent; giữ khóa tạo nháp. Kiểm tra agent đã nạp bản mới rồi làm mới trạng thái.')
      return 'UNKNOWN'
    }
  }
  async function inspectStatus() {
    if (!plan || busy) return
    setBusy(true)
    try {
      const latest = await inputBatchAPI.get(plan.id); setPlan(latest)
      if (!unsaved) setDraft(editing ? editDraft(latest) : inputBatchAPI.toDraft(latest))
      if (!editing && !uncertain && (draftUnknown || !latest.materialized_at)) { await reconcileMaterialization(latest); return }
      setSuccess(uncertain ? 'Đã đọc trạng thái; kết quả lần gửi trước vẫn cần xác minh.' : 'Đã cập nhật trạng thái.'); if (editing && latest.materialized_at) {
        const value = await fetchAPI<DraftEdit>(`/api/production/input-batches/${latest.id}/draft-edit`)
        setEditError('')
        // Preserve the original edit revision: read-only refresh must not bless stale edits.
        if (!value.editable) { setEditFailed(true); setError(value.reason || 'Job không còn được chỉnh sửa.') }
      }
    }
    catch (e) { setError(editing ? draftEndpointError(e) : 'Chưa đọc được trạng thái. Giữ nguyên kế hoạch; chưa gửi thêm yêu cầu.') } finally { setBusy(false) }
  }
  const reviewMissing = review && (review.kind === 'draft' || review.kind === 'execute') ? missingPlan(review.plan, projects, mode) : []
  const presetChangesKol = review?.kind === 'preset' && editing && (review.preset.kol_enabled !== plan?.kol_enabled || !!review.preset.kol_asset)
  const reviewBlocked = review?.kind === 'preset' ? presetChangesKol : review?.kind === 'edit' ? editFailed || invalid : review?.kind === 'draft' ? draftUnknown || !!review.plan.materialized_at || !!reviewMissing.length
    : review?.kind === 'execute' ? uncertain || draftUnknown || editing || editFailed || draftGate || !review.plan.materialized_at || isExecutionActive(review.plan.execution) || !!reviewMissing.length || !review.target || executionRemaining(review.plan, review.target) <= 0
      || (review.target === 'CLIPS' && review.plan.stage_summary.images_completed < review.plan.summary.production_jobs_expected)
      || (review.target === 'FINAL' && !review.runAll && review.plan.stage_summary.clips_completed < review.plan.summary.generated_clips_expected) : false
  async function confirmReview() {
    if (!review || busy || submitLock.current || reviewBlocked) return
    submitLock.current = true; setBusy(true); setReviewError('')
    let submitted = false, accepted = false
    try {
      if (review.kind === 'edit') {
        if (!plan || !editInfo || JSON.stringify(draft) !== JSON.stringify(review.after)) { setReviewError('Nội dung đã thay đổi. Hủy và kiểm tra lại.'); return }
        const value = await fetchAPI<DraftEdit>(`/api/production/input-batches/${plan.id}/draft-edit`, {
          method: 'PATCH', body: JSON.stringify({ ...inputBatchAPI.toDraft(review.after as ProductionInputBatch),
            ...(review.after.image_engine === 'MUSE' ? { flowkit_project_id: null, flow_target: null, image_model: null, image_thinking: null, image_resolution: null } : {}),
            ...videoPromptBody(review.after),
            expected_revision: editInfo.revision, preset_id: review.after.applied_preset?.preset_id || null,
            preset_name_at_creation: review.after.applied_preset?.preset_name_at_creation || null }),
        })
        setPlan(value.batch); setDraft(inputBatchAPI.toDraft(value.batch)); setEditInfo(value); setEditing(false); setEditFailed(false); setEditError(''); setReview(null)
        setSuccess('Đã lưu toàn bộ job nháp. Chưa chạy sản xuất.'); return
      }
      if (review.kind === 'preset') {
        const latest = await presetAPI.get(review.preset.id)
        if (latest.archived_at) { setReviewError('Preset đã được lưu trữ. Hủy và chọn preset khác.'); return }
        if (JSON.stringify(latest) !== JSON.stringify(review.preset) || JSON.stringify(draft) !== review.before || kolFile !== review.kol || selectedPresetId !== review.preset.id) {
          setReview({ kind: 'preset', preset: latest, before: JSON.stringify(draft), kol: kolFile })
          setReviewError('Cấu hình hoặc preset đã thay đổi. Hãy đọc preview mới và xác nhận lại.'); return
        }
        setDraft(current => applyPreset(current, review.preset)); setKolFile(null)
        setSuccess(`Đã áp dụng preset: ${review.preset.name}. Bạn có thể chỉnh sửa riêng cho lô này.`); setReview(null)
        return
      }
      const latest = await inputBatchAPI.get(review.plan.id)
      if (reviewVersion(latest) !== reviewVersion(review.plan)) {
        setPlan(latest); setDraft(inputBatchAPI.toDraft(latest)); setReview({ ...review, plan: latest })
        setReviewError('Trạng thái đã thay đổi. Hãy kiểm tra dữ liệu mới trước khi xác nhận lại.'); return
      }
      if (review.kind === 'draft') {
        submitted = true
        localStorage.setItem(`${MATERIALIZE_KEY}.pending.${latest.id}`, '1'); setDraftUnknown(true)
        const value = await inputBatchAPI.materialize(latest.id, `production-materialize:${latest.id}`); accepted = true
        if (value.id !== latest.id || !value.materialized_at || !value.jobs.length || value.jobs.length !== value.items.length) throw new Error('Incomplete draft receipt')
        setDraftUnknown(false); localStorage.removeItem(`${MATERIALIZE_KEY}.pending.${latest.id}`)
        setPlan(value); setDraft(inputBatchAPI.toDraft(value)); localStorage.removeItem(DRAFT_KEY)
        setSuccess(`Job nháp đã tạo (${value.jobs.length}). Chưa chạy sản xuất.`)
      } else if (review.target) {
        submitted = true
        const result = await inputBatchAPI.execute(latest.id, review.target, actionKey(latest, review.target)); accepted = true
        setMonitorId(result.batch.id)
        if (phased && review.target === 'IMAGE') changeTab('images')
        setSuccess(`Đã gửi ${result.eligible_count} job tạo ${targetName[review.target]}; bỏ qua ${result.excluded_count} job không cần hoặc chưa đủ điều kiện.`)
        await refresh(latest.id)
      }
      setReview(null)
    } catch (e) {
      if (review.kind === 'edit') {
        setEditFailed(true); setReview(null); setError(draftEndpointError(e, true)); return
      }
      if (review.kind === 'preset' || !submitted) { setReviewError('Chưa xác minh được dữ liệu mới nhất. Chưa áp dụng hoặc gửi yêu cầu.'); return }
      const { status } = apiFailure(e)
      const unknown = !status || status >= 500 || status === 408
      if (review.kind === 'draft') {
        setDraftUnknown(unknown || accepted)
        if (!unknown && !accepted) localStorage.removeItem(`${MATERIALIZE_KEY}.pending.${review.plan.id}`)
        setError(unknown || accepted ? 'Chưa xác định được kết quả — cần kiểm tra. Bấm Làm mới trạng thái để đối soát; không gửi lại ngay.' : `Tạo job nháp thất bại (HTTP ${status}). ${friendlyError(e)}`)
        setReview(null); return
      }
      setUncertain(accepted || unknown)
      setError(accepted ? 'Agent đã nhận yêu cầu, nhưng chưa đọc lại được tiến độ. Kiểm tra trạng thái, không gửi lại ngay.'
        : unknown ? 'Chưa xác định agent đã nhận yêu cầu hay chưa. Không gửi lại ngay. Đọc trạng thái lô và từng job trước khi quyết định.' : friendlyError(e))
      setReview(null)
      await refresh(review.plan.id).catch(() => undefined)
    } finally { setBusy(false); submitLock.current = false }
  }

  return <div className="production auto-batch"><Link to="/production">← Danh sách video</Link><div className="production-heading"><div><span className="auto-batch-eyebrow">{muse ? 'FLOW X MUSE' : mode === 'HYBRID' ? 'HYBRID BATCH' : phased ? 'PHASED BATCH' : 'AUTO BATCH'}</span><h1>Tạo nhiều video — {muse ? 'Flow x Muse' : mode === 'HYBRID' ? 'Hybrid — Flow + Google Vids' : phased ? 'Theo giai đoạn' : 'Tự động'}</h1><p>{muse ? 'Tạo ảnh bằng Google Flow trước. Ảnh đã chốt được Muse dùng để tạo clip; nhiều tài khoản Muse chạy song song, mỗi tài khoản một video.' : mode === 'HYBRID' ? 'Tạo ảnh bằng Google Flow trước. Ảnh đã chốt sẽ do Google Vids dùng để tạo clip ở giai đoạn tiếp theo; bản này hỗ trợ đến bước quản lý ảnh.' : phased ? 'Tạo ảnh cho cả lô trước. Ảnh tạo xong được dùng ngay; chỉ cần tạo lại ảnh chưa đạt rồi mới sang bước tạo video.' : 'Một ảnh sản phẩm, một video. Thiết lập một lần cho cả lô.'}</p></div>{(plan || restoredPlanId) && <Button type="button" variant="outline" disabled={busy} onClick={startNewBatch}>Tạo lô mới</Button>}</div>
    {draft.pending_file_names?.length && !plan && !files.length ? <div className="production-notice">Bản nháp trước có {draft.pending_file_names.length} ảnh chưa tải. Trình duyệt không thể khôi phục nội dung tệp; hãy chọn lại: {draft.pending_file_names.join(', ')}.</div> : null}

    {phased && <nav className="phased-workspace-tabs" role="tablist" aria-label="Giai đoạn của lô">
      {workspaceTabs.map(([key, label]) => <button key={key} type="button" role="tab" id={`tab-${key}`} aria-selected={tab === key}
        aria-controls={`panel-${key}`} onClick={() => changeTab(key)}>{label}</button>)}
    </nav>}
    {/* Shared by both Quản lý ảnh and Quản lý video: one switch covers the whole
        batch, so the button cannot live inside either tab panel. */}
    {phased && !hybrid && plan?.materialized_at && plan.review_mode === 'PHASED' && <FlowTargetSwitch batchId={plan.id}
      currentTarget={plan.flow_target ?? null}
      jobNames={Object.fromEntries(plan.jobs.map(job => [job.id, job.name]))}
      disabled={busy || uncertain || actionBusy || cleanupLocked}
      onChanged={() => void refresh(plan.id)} />}
    {/* Task 14A: legacy drafts-cleanup panel is hidden from the Phased/Auto
        workspace (batch deletion now lives in the Batch Center). `hidden` is
        self-overridden inside BatchCleanup whenever a cleanup is still pending,
        so unresolved recovery and its lock are never lost. */}
    {(plan?.id || restoredPlanId) && <BatchCleanup key={plan?.id || restoredPlanId} id={plan?.id || restoredPlanId} available={!!plan} hidden
      blocked={actionBusy || uncertain || draftUnknown || editing || editFailed || unsaved || !!review}
      onLockChange={setCleanupLocked} onRemoved={() => navigate('/production')} />}
    {phased && <div role="tabpanel" id="panel-images" aria-labelledby="tab-images" hidden={tab !== 'images'}>
    {plan?.materialized_at ? <div id="auto-batch-execution"><PhasedImageReview batchId={plan.id} muse={muse} orientation={plan.orientation} locked={busy || uncertain || editing}
      onContinued={() => changeTab('videos')}
      refreshKey={JSON.stringify(plan.execution.map(item => [item.job_id, item.status, item.image_completed]))}
      actions={<>{phasedPending > 0 && !pauseState.imagePaused && <Button type="button" disabled={executionLocked} onClick={() => execute('IMAGE')}>Tạo ảnh còn lại ({phasedPending})</Button>}
        </>} /></div> : <p className="production-card">Chưa có ảnh. Thiết lập lô trong tab Cấu hình lô.</p>}
    </div>}
    {phased && <div role="tabpanel" id="panel-videos" aria-labelledby="tab-videos" hidden={tab !== 'videos'}>
      {plan?.materialized_at && muse ? <MuseVideoReview key={plan.id} batchId={plan.id} orientation={plan.orientation} active={tab === 'videos'} onFinalizing={() => { changeTab('finals'); void refresh(plan.id) }} />
        : plan?.materialized_at ? <PhasedVideoReview key={plan.id} batchId={plan.id} pauseEnabled={!hybrid} orientation={plan.orientation} phased={plan.review_mode === 'PHASED'} onReset={() => void refresh(plan.id)} active={tab === 'videos'} onFinalizing={() => { changeTab('finals'); void refresh(plan.id) }} /> : <p className="production-card">Chưa có clip.</p>}
    </div>}
    {phased && <div role="tabpanel" id="panel-finals" aria-labelledby="tab-finals" hidden={tab !== 'finals'}><PhasedFinalLibrary orientation={plan?.orientation || draft.orientation} jobs={plan?.jobs || []} /></div>}
    {!phased && plan?.materialized_at && <PhasedFinalLibrary orientation={plan.orientation} jobs={plan.jobs} />}
    <form onSubmit={savePlan} id={phased ? 'panel-config' : undefined} role={phased ? 'tabpanel' : undefined} aria-labelledby={phased ? 'tab-config' : undefined} hidden={phased && tab !== 'config'}>
      {hybrid && <HybridLabControl onReady={labReady} />}
      <fieldset className="phased-config-fields" disabled={phasedStarted}>
      {phasedStarted && <p className="production-notice">Lô đã bắt đầu. Cấu hình chỉ đọc.</p>}
      <div className="auto-batch-layout"><div className="auto-batch-main">
      <section className="production-card"><ol className="auto-batch-workflow" aria-label="Các bước sản xuất">{['Thiết lập lô', 'Kiểm tra & tạo job nháp', phased ? 'Tạo & kiểm tra ảnh' : 'Xác nhận & chạy sản xuất'].map((name, i) => <li key={name} aria-current={step === i + 1 ? 'step' : undefined}>{i + 1}. {name}</li>)}</ol><h2><span className="auto-batch-step">1</span> Thông tin chung</h2><label>Tên lô<input required disabled={busy || readOnly} value={draft.name} onChange={e => update('name', e.target.value)} placeholder="Ví dụ: Sản phẩm mùa hè" /></label>
    {!readOnly && <section className="auto-batch-preset"><div className="production-heading"><div><h3>Preset · cấu hình dùng lại</h3><p>Chọn preset, rồi bấm Áp dụng để điền cấu hình.</p></div><Link to="/production/presets">Quản lý preset</Link></div>
      <div className="production-grid"><label>Preset đang hoạt động<select disabled={busy || (!!plan && !editing)} value={selectedPresetId} onChange={e => setSelectedPresetId(e.target.value)}><option value="">Chọn preset...</option>{presets.map(p => <option key={p.id} value={p.id}>{p.name} · {p.orientation === 'VERTICAL' ? '9:16' : '16:9'} · {p.clip_prompts.length} clip · {p.kol_enabled ? 'Có KOL' : 'Không KOL'}</option>)}</select></label>
      <div className="production-actions"><Button type="button" disabled={busy || (!!plan && !editing) || !selectedPresetId} onClick={applySelectedPreset}>Áp dụng preset</Button><Button type="button" variant="outline" disabled={busy || !!plan} onClick={saveAsPreset}>Lưu thành preset mới</Button>{draft.applied_preset && <Button type="button" variant="outline" disabled={busy || !!plan} onClick={updateAppliedPreset}>Cập nhật preset</Button>}</div></div>
      {draft.applied_preset && <p className="production-notice">Đã áp dụng preset: <strong>{draft.applied_preset.preset_name_at_creation}</strong>. Các thay đổi bên dưới chỉ thuộc lô hiện tại.</p>}
      {presetError && <p role="alert" className="production-error">{presetError}</p>}
    </section>}
        <div className="production-grid">{draft.image_engine !== 'MUSE' && <FlowProjectSelect onPending={setBusy} projects={projects} value={draft.flowkit_project_id} binding={draft.flow_target} disabled={busy || readOnly} onProject={p => setProjects(current => [...current.filter(item => item.id !== p.id), p])} onChange={(id, binding) => setDraft(current => ({ ...current, flowkit_project_id: id, flow_target: binding }))} />}
        <label>Khung hình<select disabled={busy || readOnly} value={draft.orientation} onChange={e => update('orientation', e.target.value)}><option value="HORIZONTAL">Ngang (16:9)</option><option value="VERTICAL">Dọc (9:16)</option></select></label>
        {muse ? <label>Engine tạo ảnh<select value={draft.image_engine ?? 'FLOW'} disabled={busy || readOnly} onChange={e => setDraft(current => (e.target.value === 'MUSE'
          ? { ...current, image_engine: 'MUSE', flowkit_project_id: '', flow_target: null, image_model: null, image_thinking: null, image_resolution: null }
          : { ...current, image_engine: 'FLOW', flowkit_project_id: '', flow_target: null, ...(current.image_model ? {} : defaultFlowImageConfig()) }))}>
          <option value="FLOW">Flow</option><option value="MUSE" disabled={!museImagesEnabled}>{museImagesEnabled ? 'Muse' : 'Muse (chưa bật)'}</option>
        </select></label> : mode === 'PHASED' ? null : <label>Phong cách<select required disabled={busy || readOnly} value={draft.material} onChange={e => update('material', e.target.value)}>{materials.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label>}
        {((muse && draft.image_engine !== 'MUSE') || mode === 'PHASED') && <FlowImageModelFields value={draft} disabled={busy || readOnly} allowLegacyUnset={!!plan && !draft.image_model} onChange={patch => setDraft(current => ({ ...current, ...patch }))} />}
        {/* Hybrid clips are Google Vids: the Flow video model is hidden and the
            persisted value is left untouched; Omni 1080p/720p lives in the Vids section. */}
        {!external && <VideoModelSelect value={draft.video_model_key} ingredients={phased} persisted={plan ? plan.video_model_key ?? null : undefined} disabled={busy || readOnly} onChange={value => update('video_model_key', value)} hint={draft.video_model_key === 'macaron_cookie_r2v_10s' ? '10 giây/clip · 720p dọc · một ảnh đã chọn tại Tab 2, đóng băng khi Tiếp tục tạo clip. Cần chọn hướng dọc và Flow target.' : undefined} />}</div>
      </section>
      {mode === 'HYBRID' && <HybridVidsSection draft={draft} disabled={busy || readOnly} refreshKey={labRevision}
        accounts={restoredPlanId && !plan ? <p role="status">Đang đọc tài khoản của kế hoạch…</p> : <VidsAccountsPanel key={accountsDraftKey} ref={accountsRef} batchId={plan?.id} embedded
          initialPrimary={draft.vids_profile_id || ''} disabled={busy || (!!restoredPlanId && !plan)}
          onPrimaryChange={profileId => setDraft(current => ({ ...current, vids_profile_id: profileId || null }))}
          onSaved={profileId => {
            setPlan(current => current ? { ...current, vids_profile_id: profileId } : current)
            setDraft(current => ({ ...current, vids_profile_id: profileId }))
          }} />}
        onChange={patch => setDraft(current => ({ ...current, ...patch }))} />}
      {muse && <MuseConfigSection draft={draft} imageBatchId={materialized && plan?.image_engine === 'MUSE' ? plan.id : undefined} active={tab === 'config'} disabled={busy || readOnly} onChange={patch => setDraft(current => ({ ...current, ...patch }))} />}
      <section className="production-card"><div className="production-heading"><h2><span className="auto-batch-step">{external ? '3' : '2'}</span> Ảnh sản phẩm (Ref A)</h2><span className="auto-batch-badge">{(plan?.items.length || 0) + files.length} ảnh đã chọn</span></div><p>Mỗi ảnh tạo một job nháp. Thứ tự ảnh là thứ tự video trong lô.</p>
        {!materialized && <label className="production-picker auto-batch-upload"><span className="production-primary">{plan ? 'Tải thêm ảnh' : 'Chọn ảnh sản phẩm'}</span><input className="sr-only" type="file" accept="image/jpeg,image/png,image/webp" multiple disabled={busy} onChange={e => { chooseFiles([...files, ...Array.from(e.target.files || [])]); e.target.value = '' }} /><span className="production-selection">{files.length ? `${files.length} ảnh chờ tải` : 'Chưa có ảnh chờ tải'}</span><small>JPEG, PNG hoặc WebP · tối đa 20 MB/ảnh · 100 ảnh và dưới 400 MB mỗi lượt tải</small></label>}
        <div className="production-references production-auto-refs">{plan?.items.map((item, i) => <div key={item.id}>{item.ref_asset?.file_url ? <img src={item.ref_asset.file_url} alt={`Ref A ${i + 1}`} /> : <span className="production-selection">Ảnh gốc không có sẵn</span>}<strong>#{i + 1}</strong><span className="production-filename" title={item.original_filename}>{item.original_filename}</span>{!materialized && <div className="production-ref-actions"><Button type="button" variant="outline" disabled={busy || i === 0} onClick={() => moveItem(i, -1)}>Lên</Button><Button type="button" variant="outline" disabled={busy || i === plan.items.length - 1} onClick={() => moveItem(i, 1)}>Xuống</Button><Button type="button" variant="outline" disabled={busy} onClick={() => removeItem(item.id)}>Bỏ</Button></div>}</div>)}
          {files.map((file, i) => <div key={`${file.name}-${file.lastModified}-${i}`}><FileThumb file={file} /><strong>#{(plan?.items.length || 0) + i + 1}</strong><span className="production-filename" title={file.name}>{file.name}</span><Button type="button" variant="outline" disabled={busy} onClick={() => setFiles(files.filter((_, n) => n !== i))}>Bỏ</Button></div>)}</div>
      </section>
      <section className="production-card"><h2><span className="auto-batch-step">{external ? '4' : '3'}</span> Prompt dùng chung</h2><p>Mỗi sản phẩm dùng các prompt dưới đây, theo đúng thứ tự clip.</p><AutoBatchPromptEditor label="Prompt tạo ảnh" disabled={busy || readOnly} value={draft.image_prompt} onChange={value => update('image_prompt', value)} placeholder="Mô tả hành động, bối cảnh và ánh sáng; ảnh mẫu giữ hình ảnh sản phẩm." />
        {(mode === 'PHASED' || muse) && <label className="production-check"><input type="checkbox" checked={jsonPrompts} disabled={busy || readOnly || materialized} onChange={e => toggleJsonPrompts(e.target.checked)} /> Nhập prompt video bằng JSON</label>}
        {jsonPrompts && <p role="status" className="production-notice">Prompt video sẽ được nhập bằng JSON sau khi hoàn tất tạo ảnh.</p>}
        {!jsonPrompts && <><div className="auto-batch-clip-heading"><h3>Chuyển động video</h3><label>Số clip<input type="number" min={1} max={5} required disabled={busy || readOnly} value={clipCount} onChange={e => changeClipCount(Number(e.target.value))} /></label></div>
        {draft.clip_prompts.map((prompt, i) => <AutoBatchPromptEditor key={i} label={`Clip Prompt ${i + 1}`} disabled={busy || readOnly} value={prompt} onChange={value => update('clip_prompts', draft.clip_prompts.map((p, n) => n === i ? value : p))} />)}</>}
      </section>
      <details className="production-card auto-batch-advanced" open={draft.kol_enabled || !!kolFile}><summary><span><span className="auto-batch-step">{external ? '5' : '4'}</span> KOL & tùy chọn</span><span className="auto-batch-badge">{draft.kol_enabled ? 'Đang bật KOL' : 'Không dùng KOL'}</span></summary><div className="auto-batch-advanced-body"><p>Ảnh KOL dùng chung cho cả lô. Không bắt buộc.</p>{editing && <p className="production-warning">Ảnh sản phẩm, thứ tự ảnh và ảnh/cấu hình KOL được giữ nguyên sau khi tạo job nháp. Preset đổi KOL sẽ không được áp dụng.</p>}<label className="production-check"><input type="checkbox" disabled={busy || readOnly || editing} checked={draft.kol_enabled} onChange={e => void toggleKol(e.target.checked)} /> Dùng ảnh KOL</label>
        {draft.kol_enabled && <div>{effectiveKolAsset && <div className="production-references"><div><img src={effectiveKolAsset.file_url} alt="Ảnh KOL" /><span>{plan?.kol_asset ? 'KOL hiện tại' : draft.applied_preset?.kol_asset ? 'KOL từ preset đã áp dụng' : 'KOL chờ tải'}</span></div></div>}{!materialized && <label className="production-picker"><span className="production-primary">{plan?.kol_asset ? 'Thay ảnh KOL' : 'Chọn một ảnh KOL'}</span><input className="sr-only" type="file" accept="image/jpeg,image/png,image/webp" disabled={busy} onChange={e => { const file = e.target.files?.[0]; if (file && validFiles([file])) setKolFile(file); else if (file) setError('Ảnh KOL phải là JPEG, PNG hoặc WebP và không quá 20 MB.'); e.target.value = '' }} /></label>}{kolFile && <div className="production-references"><div><FileThumb file={kolFile} /><span className="production-filename">{kolFile.name}</span><Button type="button" variant="outline" onClick={() => setKolFile(null)}>Bỏ ảnh chờ tải</Button></div></div>}</div>}
      </div></details>
      <section className="production-card auto-batch-plan-actions"><h2>Lưu & xác nhận kế hoạch</h2>
      {error && <div role="alert" className="production-notice production-error">{error}</div>}{success && <p role="status" className="auto-batch-status">{success}</p>}
      {unsaved && <p role="status">Có thay đổi chưa lưu. Lưu kế hoạch trước khi tiếp tục.</p>}
      {(uncertain || draftUnknown) && <p className="production-warning">Chưa xác định được kết quả — cần kiểm tra.</p>}
      {materialized && <p className="auto-batch-status">{editing ? 'Đang chỉnh sửa · lưu hoặc hủy trước khi chạy.' : editInfo?.editable ? 'Job nháp sẵn sàng để chỉnh sửa hoặc chạy.' : editError ? '' : editInfo?.reason || 'Đang kiểm tra điều kiện chỉnh sửa…'}</p>}
      {editError && <p role="alert" className="production-error">{editError}</p>}
      {plan && <div className="auto-batch-secondary"><button type="button" disabled={busy} onClick={inspectStatus}>Làm mới trạng thái</button>{monitorId && <Link to={`/production/batches/${monitorId}`}>Theo dõi lượt chạy</Link>}{readOnly && <><a href="#auto-batch-execution">Xem tiến độ</a><button type="button" disabled={busy} onClick={() => { localStorage.removeItem(PLAN_KEY); discardAttempt(); localStorage.removeItem(MATERIALIZE_KEY); navigate('/production') }}>Về trang Sản xuất</button></>}</div>}
      <div className="production-actions auto-batch-save-actions">{!readOnly && <Button size="lg" variant={step === 2 ? "outline" : "default"} type="submit" disabled={busy || invalid || uncertain || draftUnknown || editFailed}>{actionBusy ? 'Đang lưu…' : editing ? 'Lưu thay đổi' : plan ? 'Lưu thay đổi và ảnh' : 'Lưu kế hoạch'}</Button>}{plan && !materialized && <Button size="lg" type="button" disabled={busy || invalid || unsaved || uncertain || draftUnknown || !plan.items.length} onClick={materialize}>Xác nhận tạo job nháp</Button>}{editing && <Button type="button" variant="outline" disabled={busy} onClick={cancelEdit}>Hủy chỉnh sửa</Button>}{readOnly && <Button type="button" variant="outline" disabled={busy || uncertain || draftUnknown || draftGate || !editInfo?.editable} onClick={beginEdit}>Chỉnh sửa kế hoạch</Button>}{materialized && (phased
        ? <Button size="lg" type="button" disabled={executionLocked || !phasedPending || pauseState.imagePaused} onClick={() => execute('IMAGE')}>Tạo ảnh toàn lô</Button>
        : <Button size="lg" type="button" disabled={executionLocked || executionRemaining(plan!, 'FINAL') <= 0} onClick={() => execute('FINAL', true)}>Kiểm tra & chạy sản xuất</Button>)}</div>
      </section>
      </div>
      <AutoBatchSummary draft={draft} plan={plan} projects={projects} pendingCount={files.length} pendingKol={!!kolFile} mode={mode} />
      </div>
      {phased ? null : plan?.materialized_at && <section id="auto-batch-execution" className="production-card production-execution"><h2>Trạng thái từng job</h2><div className="production-actions production-stage-actions"><Button type="button" variant="outline" disabled={executionLocked || executionRemaining(plan, 'IMAGE') <= 0} onClick={() => execute('IMAGE')}>Tạo ảnh hàng loạt</Button><Button type="button" variant="outline" disabled={executionLocked || plan.stage_summary.images_completed < plan.summary.production_jobs_expected || executionRemaining(plan, 'CLIPS') <= 0} onClick={() => execute('CLIPS')}>Tạo clip hàng loạt</Button><Button type="button" variant="outline" disabled={executionLocked || plan.stage_summary.clips_completed < plan.summary.generated_clips_expected || executionRemaining(plan, 'FINAL') <= 0} onClick={() => execute('FINAL')}>Ghép video hàng loạt</Button></div><div className="production-execution-list">{plan.execution.map((item, index) => { const job = plan.jobs.find(value => value.id === item.job_id); const lastError = lastJobError(plan, item); return <article key={item.job_id}><strong><Link to={`/production/${item.job_id}`}>#{index + 1} {job?.name || 'Job'}</Link></strong><span>Ảnh: {stateText(item.image_completed, item.status, active, job?.error)}</span><span>Clip: {item.clips_completed}/{item.clips_expected} · {stateText(item.clips_completed === item.clips_expected, item.status, active, job?.error)}</span><span>Video cuối: {stateText(item.final_completed, item.status, active, job?.error)}</span>{lastError && <small>Lỗi gần nhất: {lastError}</small>}</article> })}</div></section>}
      </fieldset>
    </form>
    {review && <AutoBatchReviewDialog title={review.kind === 'preset' ? 'Kiểm tra thay đổi preset' : review.kind === 'edit' ? 'Kiểm tra thay đổi job nháp' : review.kind === 'draft' ? 'Kiểm tra & tạo job nháp' : 'Xác nhận chạy sản xuất'}
      description={review.kind === 'preset' ? 'Chỉ áp dụng sau khi bạn xác nhận các thay đổi dưới đây.' : 'Cấu hình này được đọc từ kế hoạch đã lưu trên agent.'}
      busy={busy} blocked={reviewBlocked} error={reviewError} trigger={reviewTrigger.current} onCancel={() => setReview(null)} onConfirm={() => void confirmReview()}
      confirmLabel={review.kind === 'preset' ? 'Áp dụng thay đổi' : review.kind === 'edit' ? 'Lưu thay đổi' : review.kind === 'draft' ? 'Tạo job nháp' : 'Xác nhận chạy'}>
      {review.kind === 'edit' ? <AutoBatchEditChanges before={review.before} after={review.after} projects={projects} /> : review.kind === 'preset' ? <><AutoBatchPresetPreview draft={draft} preset={review.preset} kolFile={kolFile} projects={projects} materials={materials} />{presetChangesKol && <p role="alert">Preset này thay đổi ảnh/cấu hình KOL đã gắn vào job. Không thể áp dụng sau khi tạo nháp; hãy sửa các prompt và cấu hình trực tiếp.</p>}</> : <><AutoBatchPreRun plan={review.plan} projects={projects} target={review.target} runAll={review.runAll} />{!!reviewMissing.length && <p role="alert">Cần bổ sung: {reviewMissing.join(', ')}.</p>}{reviewBlocked && <p role="alert">Chưa đủ điều kiện cho thao tác này hoặc trạng thái đã thay đổi. Hủy và kiểm tra trạng thái lô.</p>}</>}
    </AutoBatchReviewDialog>}
  </div>
}
