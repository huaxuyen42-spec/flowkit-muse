import { fetchAPI } from '../api/client'
import type { PhasedPauseState } from './types'
import type { AutoBatchDraft, FlowTarget, JobInput, PhasedReview, ProductionJob, ProductionAsset, ProductionBatch, ProductionExecutionTarget, ProductionInputBatch, ProductionInputExecuteResult, RetargetContinue, RetargetPreview, RetargetState, VidsAccountsResult, VidsProfilesResult, VidsSchedulerState, VidsStartResult } from './types'
import type { PromptJSONDocument, PromptJSONPreview, PromptJSONReceipt } from './types'

/** Video models a user may pick for a NEW job. Keys are the backend execution keys
 * (Stage 2B.2); the backend remains the authority on what it will run. */
export const DEFAULT_VIDEO_MODEL = 'veo_3_1_i2v_lite'
export const VIDEO_MODEL_OPTIONS = [
  { key: 'veo_3_1_i2v_lite', name: 'Veo 3.1 Lite', hint: 'khuyên dùng · mặc định' },
  { key: 'veo_3_1_i2v_s_fast_ultra', name: 'Veo 3.1 Fast', hint: '' },
  { key: 'abra_i2v_8s', name: 'Omni 1.1 Flash', hint: '' },
] as const
export const INGREDIENTS_10S_MODEL = 'macaron_cookie_r2v_10s'
export const INGREDIENTS_8S_MODEL = 'macaron_cookie_r2v_8s'
/** Ingredients 8s lane as captured from Flow web (Veo 3.1 Lite Low Priority, two images). */
export const INGREDIENTS_VEO_LITE_LOW_8S_MODEL = 'veo_3_1_r2v_lite_low_priority'
/** Ingredients lanes: PHASED portrait only; never offered outside PHASED. */
export const INGREDIENTS_MODELS: readonly string[] = [INGREDIENTS_10S_MODEL, INGREDIENTS_VEO_LITE_LOW_8S_MODEL]
/** Shown disabled: there is no proven backend key, so it must never reach a payload. */
export const VIDEO_MODEL_QUALITY_PLACEHOLDER = '__quality_unavailable'
/** Recognised on old records only; never offered for new jobs and never the default. */
export const LEGACY_LOW_PRIORITY_MODEL = 'veo_3_1_i2v_lite_low_priority'
export const UNRECORDED_MODEL_LABEL = 'Chưa ghi nhận (mặc định Veo 3.1 Lite khi chạy)'

/** A real, selectable key, or null for anything else (Quality placeholder, legacy, unknown, ''). */
export function pickVideoModel(raw: string): string | null {
  if (INGREDIENTS_MODELS.includes(raw)) return raw
  return VIDEO_MODEL_OPTIONS.find(option => option.key === raw)?.key ?? null
}
/** Short display name for any stored value; display only, it never rewrites the value. */
export function videoModelName(key: string | null | undefined): string {
  if (key === INGREDIENTS_10S_MODEL) return 'Omni 1.2 Ingredients — 10s · 720p · dọc'
  if (key === INGREDIENTS_VEO_LITE_LOW_8S_MODEL) return 'Veo 3.1 Lite Low — 8s · 720p · dọc'
  if (!key) return 'Chưa ghi nhận'
  const known = VIDEO_MODEL_OPTIONS.find(option => option.key === key)
  if (known) return known.name
  if (key === LEGACY_LOW_PRIORITY_MODEL) return 'Veo 3.1 Lite Low Priority (cũ)'
  return `${key} (không rõ)`
}
/** A video-model field for an update: only a user-chosen, changed, non-null value is sent,
 * so viewing or saving other fields can never rewrite a historical NULL/legacy/unknown value. */
export function modelChange(persisted: string | null | undefined, chosen: string | null | undefined): { video_model_key?: string } {
  return chosen && chosen !== (persisted ?? null) ? { video_model_key: chosen } : {}
}
/** Message for a failed single-job action: the backend `detail` when present, with a Vietnamese
 * line for the model freeze (409). Unchanged behavior for every other error. */
export function uploadMessage(error: unknown) {
  const text = error instanceof Error ? error.message : ''
  if (/cannot change after clip generation/i.test(text)) return 'Không thể đổi model video sau khi đã bắt đầu tạo clip.'
  const match = text.match(/"detail"\s*:\s*"([^"]+)"/)
  return match?.[1] || 'Không tải được ảnh. Kiểm tra agent và kết nối, rồi thử lại. Bản nháp vẫn được giữ.'
}
export const jobCreateBody = (form: { name: string; project: string; prompt: string; orientation: string; material: string; clips: string[]; videoModel: string; flowTarget?: FlowTarget | null }): JobInput => ({
  name: form.name, flowkit_project_id: form.project, image_prompt: form.prompt, orientation: form.orientation, material: form.material,
  ...(form.flowTarget !== undefined ? { flow_target: form.flowTarget } : {}), video_model_key: form.videoModel, clips: form.clips.map((prompt, i) => ({ position: i + 1, prompt })),
})

export const productionAPI = {
  list: (status = '', search = '') => {
    const query = new URLSearchParams({ limit: '100' })
    if (status) query.set('status', status)
    if (search.trim()) query.set('search', search.trim())
    return fetchAPI<ProductionJob[]>(`/api/production/jobs?${query}`)
  },
  get: (id: string) => fetchAPI<ProductionJob>(`/api/production/jobs/${id}`),
  update: (id: string, body: Partial<JobInput>) => fetchAPI<ProductionJob>(`/api/production/jobs/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  duplicate: (id: string) => fetchAPI<ProductionJob>(`/api/production/jobs/${id}/duplicate`, { method: 'POST' }),
  archive: (id: string) => fetchAPI<ProductionJob>(`/api/production/jobs/${id}/archive`, { method: 'POST' }),
  unarchive: (id: string) => fetchAPI<ProductionJob>(`/api/production/jobs/${id}/archive`, { method: 'DELETE' }),
  delete: (id: string) => fetchAPI<void>(`/api/production/jobs/${id}`, { method: 'DELETE' }),
  create: (body: JobInput) => fetchAPI<ProductionJob>('/api/production/jobs', { method: 'POST', body: JSON.stringify(body) }),
  upload: (id: string, files: File[]) => {
    const body = new FormData()
    files.forEach(file => body.append('files', file))
    return fetchAPI<ProductionJob>(`/api/production/jobs/${id}/references`, { method: 'POST', body })
  },
  remove: (id: string, asset: string) => fetchAPI<ProductionJob>(`/api/production/jobs/${id}/references/${asset}`, { method: 'DELETE' }),
  run: (id: string) => fetchAPI<ProductionJob>(`/api/production/jobs/${id}/run`, { method: 'POST' }),
  eligible: () => fetchAPI<{ count: number; job_ids: string[] }>('/api/production/batches/eligible'),
  batches: () => fetchAPI<ProductionBatch[]>('/api/production/batches'),
  batch: (id: string) => fetchAPI<ProductionBatch>(`/api/production/batches/${id}`),
  createBatch: (jobIds: string[], runAll = false) => fetchAPI<ProductionBatch>('/api/production/batches', {
    method: 'POST', body: JSON.stringify({ job_ids: jobIds, run_all: runAll, idempotency_key: crypto.randomUUID() }),
  }),
}
/** Hybrid uses ONE common aspect ratio: the batch orientation drives the Flow image,
 * the Vids clip and the Final alike. The stored vids_aspect_ratio column is derived
 * bookkeeping, never a second user choice. Default VERTICAL matches the backend default. */
export const vidsAspectRatio = (orientation?: string | null) => orientation === 'HORIZONTAL' ? '16:9' : '9:16'
/** Hybrid-only Google Vids fields, only ever sent for a HYBRID batch so AUTO/PHASED
 * payloads stay byte-identical to their pre-hybrid shape. */
export const isMuseDraft = (draft: Pick<AutoBatchDraft, 'review_mode' | 'video_engine'>) =>
  draft.review_mode === 'HYBRID' && draft.video_engine === 'MUSE'
/** Modes whose video prompts may come from a JSON document (PHASED, Flow x Muse). */
export const jsonCapable = (draft: Pick<AutoBatchDraft, 'review_mode' | 'video_engine'>) =>
  draft.review_mode === 'PHASED' || isMuseDraft(draft)
/** Flow x Muse fields: a HYBRID batch on the MUSE engine. The clip aspect ratio
 * follows the batch orientation, exactly like the Vids lane. Accounts are chosen
 * per batch in Quản lý video, never stored in the plan. */
export const museBody = (draft: AutoBatchDraft) => (
  isMuseDraft(draft) ? {
    video_engine: 'MUSE' as const,
    muse_aspect_ratio: vidsAspectRatio(draft.orientation),
    muse_duration_sec: draft.muse_duration_sec ?? 8,
  } : {})
export const vidsBody = (draft: AutoBatchDraft) => (
  isMuseDraft(draft) ? museBody(draft) : draft.review_mode === 'HYBRID' ? {
    video_engine: 'GOOGLE_VIDS' as const,
    vids_profile_id: draft.vids_profile_id || null,
    vids_model: draft.vids_model ?? 'OMNI_1080P',
    vids_aspect_ratio: vidsAspectRatio(draft.orientation),
    vids_duration_sec: draft.vids_duration_sec ?? 8,
  } : {})
export const flowImageBody = (draft: Pick<AutoBatchDraft, 'image_engine' | 'image_model' | 'image_thinking' | 'image_resolution'>) => {
  if (draft.image_engine === 'MUSE') return {}
  if (!draft.image_model) return {}
  return {
    image_model: draft.image_model,
    ...(draft.image_thinking ? { image_thinking: draft.image_thinking } : {}),
    ...(draft.image_resolution ? { image_resolution: draft.image_resolution } : {}),
  }
}
export const inputBatchBody = (draft: AutoBatchDraft) => ({
  name: draft.name.trim(), flowkit_project_id: draft.flowkit_project_id, flow_target: draft.flow_target, orientation: draft.orientation,
  material: draft.material || 'realistic', image_prompt: draft.image_prompt, ...videoPromptBody(draft), kol_enabled: draft.kol_enabled,
  ...flowImageBody(draft),
  ...(draft.video_engine === 'MUSE' ? { material: 'realistic', image_engine: draft.image_engine ?? 'FLOW',
    ...(draft.image_engine === 'MUSE' ? { flowkit_project_id: null, flow_target: null } : {}) } : {}),
  video_model_key: draft.video_model_key ?? null,
  preset_id: draft.applied_preset?.preset_id || null,
  preset_name_at_creation: draft.applied_preset?.preset_name_at_creation || null,
  preset_kol_asset_id: draft.kol_enabled ? draft.applied_preset?.preset_kol_asset_id || null : null,
  ...(draft.review_mode === 'PHASED' ? { review_mode: 'PHASED' } : {}),
  ...(draft.review_mode === 'HYBRID' ? { review_mode: 'HYBRID' } : {}),
  ...vidsBody(draft),
})
export const videoPromptBody = (draft: AutoBatchDraft) => ({
  clip_prompts: jsonCapable(draft) && draft.video_prompt_mode === 'JSON' ? [] : [...draft.clip_prompts],
  ...(jsonCapable(draft) ? { video_prompt_mode: draft.video_prompt_mode ?? 'COMMON' } : {}),
})
const uploadBody = (files: File[]) => { const body = new FormData(); files.forEach(file => body.append('files', file)); return body }
export const inputBatchAPI = {
  get: (id: string) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}`),
  create: (draft: AutoBatchDraft, key: string) => fetchAPI<ProductionInputBatch>('/api/production/input-batches', { method: 'POST', headers: { 'Idempotency-Key': key }, body: JSON.stringify(inputBatchBody(draft)) }),
  update: (id: string, draft: AutoBatchDraft, updatedAt: string, persistedModel?: string | null) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}`, { method: 'PATCH', body: JSON.stringify({ name: draft.name.trim(), flowkit_project_id: draft.image_engine === 'MUSE' ? null : draft.flowkit_project_id, flow_target: draft.image_engine === 'MUSE' ? null : draft.flow_target, orientation: draft.orientation, material: draft.material || 'realistic', image_prompt: draft.image_prompt, ...videoPromptBody(draft), kol_enabled: draft.kol_enabled, ...modelChange(persistedModel, draft.video_model_key), ...vidsBody(draft), ...(draft.image_engine === 'MUSE' ? { image_model: null, image_thinking: null, image_resolution: null } : draft.image_model !== undefined ? { image_model: draft.image_model ?? null, image_thinking: draft.image_thinking ?? null, image_resolution: draft.image_resolution ?? null } : {}), ...(draft.video_engine === 'MUSE' ? { material: 'realistic', image_engine: draft.image_engine ?? 'FLOW' } : {}), expected_updated_at: updatedAt }) }),
  uploadRefs: (id: string, files: File[]) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}/ref-a`, { method: 'POST', body: uploadBody(files) }),
  uploadKol: (id: string, file: File) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}/kol`, { method: 'PUT', body: uploadBody([file]) }),
  removeItem: (id: string, itemId: string) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}/items/${itemId}`, { method: 'DELETE' }),
  removeKol: (id: string) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}/kol`, { method: 'DELETE' }),
  reorder: (id: string, itemIds: string[]) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}/items/order`, { method: 'PATCH', body: JSON.stringify({ item_ids: itemIds }) }),
  materialize: (id: string, key: string) => fetchAPI<ProductionInputBatch>(`/api/production/input-batches/${id}/materialize`, { method: 'POST', headers: { 'Idempotency-Key': key } }),
  execute: (id: string, target: ProductionExecutionTarget, key: string) => fetchAPI<ProductionInputExecuteResult>(`/api/production/input-batches/${id}/execute`, { method: 'POST', body: JSON.stringify({ target, idempotency_key: key }) }),
  // The unsaved check re-runs toDraft on the draft itself, so this must be idempotent:
  // a hydrated HYBRID draft keeps its mode marker or its vids fields drop out and the
  // comparison never clears. JSON PHASED also keeps its marker; COMMON stays marker-free.
  toDraft: (batch: ProductionInputBatch): AutoBatchDraft => ({ name: batch.name, flowkit_project_id: batch.flowkit_project_id, flow_target: batch.flow_target, orientation: batch.orientation, material: batch.material, image_prompt: batch.image_prompt, clip_prompts: batch.clip_prompts, kol_enabled: batch.kol_enabled, video_model_key: batch.video_model_key ?? null,
    ...(batch.image_model ? { image_model: batch.image_model, image_thinking: batch.image_thinking ?? null, image_resolution: batch.image_resolution ?? null } : {}),
    ...(batch.review_mode === 'PHASED' && batch.video_prompt_mode === 'JSON' ? { review_mode: 'PHASED' as const, video_prompt_mode: 'JSON' as const } : {}),
    ...(batch.review_mode === 'HYBRID' && batch.video_engine === 'MUSE' ? { review_mode: 'HYBRID' as const, video_engine: 'MUSE' as const, image_engine: batch.image_engine ?? 'FLOW', muse_duration_sec: batch.muse_duration_sec ?? 8, ...(batch.video_prompt_mode === 'JSON' ? { video_prompt_mode: 'JSON' as const } : {}) } : {}),
    ...(batch.review_mode === 'HYBRID' && batch.video_engine !== 'MUSE' ? { review_mode: 'HYBRID' as const, video_engine: 'GOOGLE_VIDS' as const, vids_profile_id: batch.vids_profile_id ?? null, vids_model: batch.vids_model ?? 'OMNI_1080P', vids_aspect_ratio: vidsAspectRatio(batch.orientation), vids_duration_sec: batch.vids_duration_sec ?? 8 } : {}) }),
}

const phasedPath = (id: string) => `/api/production/input-batches/${id}/phased`
export const vidsAPI = {
  /** Read-only LAB profile list. `available:false` keeps the saved config editable
   * offline — never a hard failure. */
  profiles: () => fetchAPI<VidsProfilesResult>('/api/production/vids/profiles'),
  /** Task 03A: submit/regenerate ONE Hybrid clip; an optional prompt is
   * request-local (this version only). Returns the refreshed Tab-3 review. */
  generate: (batchId: string, jobId: string, clipId: string, prompt?: string) => fetchAPI<unknown>(
    `/api/production/input-batches/${batchId}/vids/jobs/${jobId}/clips/${clipId}/generate`,
    { method: 'POST', body: JSON.stringify(prompt?.trim() ? { prompt: prompt.trim() } : {}) }),
  /** Task 03A: choose which completed Vids MP4 version the clip uses. */
  select: (batchId: string, jobId: string, clipId: string, assetId: string) => fetchAPI<unknown>(
    `/api/production/input-batches/${batchId}/vids/jobs/${jobId}/clips/${clipId}/select`,
    { method: 'POST', body: JSON.stringify({ asset_id: assetId }) }),
  /** Task 03A: generate only the clips that have no Vids version yet. */
  continueBatch: (batchId: string) => fetchAPI<unknown>(
    `/api/production/input-batches/${batchId}/vids/continue`, { method: 'POST', body: '{}' }),
  /** Bulk "Tạo lại các clip lỗi": one new attempt per terminally FAILED Vids
   * clip, every submission queued first, then ONE scoped scheduler start. */
  retryFailed: (batchId: string) => fetchAPI<unknown>(
    `/api/production/input-batches/${batchId}/vids/retry-failed`, { method: 'POST', body: '{}' }),
  /** Shared video action (HYBRID): approve the exact selected images, submit
   * only missing clips and start the LAB scheduler scoped to this turn. */
  startBatch: (batchId: string, jobIds: string[]) => fetchAPI<VidsStartResult>(
    `/api/production/input-batches/${batchId}/vids/start`,
    { method: 'POST', body: JSON.stringify({ job_ids: jobIds }) }),
  /** Resume LAB tasks already waiting for this batch; never creates a task.
   * Returns the refreshed video review plus the resumed scope summary. */
  resumeBatch: (batchId: string) => fetchAPI<unknown>(
    `/api/production/input-batches/${batchId}/vids/resume`, { method: 'POST', body: '{}' }),
  /** Read-only LAB scheduler state for this batch (never starts anything). */
  scheduler: (batchId: string) => fetchAPI<VidsSchedulerState>(
    `/api/production/input-batches/${batchId}/vids/scheduler`),
  /** Max Workers of this batch: saved per batch and hot-applied to this batch's
   * running LAB scope. Lowering never aborts a generation already in flight. */
  concurrency: (batchId: string, maxWorkers: number) => fetchAPI<VidsSchedulerState>(
    `/api/production/input-batches/${batchId}/vids/concurrency`,
    { method: 'PUT', body: JSON.stringify({ max_workers: maxWorkers }) }),
  /** Poll every active Vids task of the batch and finalize verified MP4s. */
  poll: (batchId: string) => fetchAPI<unknown>(`/api/production/input-batches/${batchId}/vids/poll`, { method: 'POST', body: '{}' }),
  /** Issue #8 step 2: stored primary account, auto-switch toggle, ordered
   * backups and requested-vs-actual account of every attempt. Read-only. */
  accounts: (batchId: string) => fetchAPI<VidsAccountsResult>(`/api/production/input-batches/${batchId}/vids/accounts`),
  /** Storage only: saves this batch's account configuration. Creates no task
   * and never dispatches; the toggle stays inert until step 3. */
  saveAccounts: (batchId: string, body: { profile_id: string; auto_switch: boolean; backup_profile_ids: string[] }) =>
    fetchAPI<VidsAccountsResult>(`/api/production/input-batches/${batchId}/vids/accounts`,
      { method: 'PUT', body: JSON.stringify(body) }),
}
function downloadFilename(headers: Headers): string | null {
  const disposition = headers.get('content-disposition') || ''
  let fallback: string | null = null
  // Consume quoted values whole: a batch name may contain semicolons.
  for (const [, parameter, quoted, bare] of disposition.matchAll(/;\s*(filename\*?)\s*=\s*(?:"([^"]*)"|([^;\s]+))/gi)) {
    if (parameter.toLowerCase() === 'filename') {
      fallback = quoted || bare || null
      continue
    }
    const encoded = bare?.match(/^UTF-8'[^']*'(.+)$/i)?.[1]
    if (!encoded) continue
    try { return decodeURIComponent(encoded) }
    catch { /* Legacy or malformed headers can still supply an ASCII name. */ }
  }
  return fallback
}

export const phasedAPI = {
  pauseState: (id: string) => fetchAPI<PhasedPauseState>(`${phasedPath(id)}/pause`),
  setPause: (id: string, patch: { image_paused?: boolean; video_paused?: boolean }) =>
    fetchAPI<PhasedPauseState>(`${phasedPath(id)}/pause`, { method: 'PUT', body: JSON.stringify(patch) }),
  uploadManual: async (batchId: string, jobId: string, file: File, expected: string | null, confirmedRatio: boolean, key: string, useImmediately: boolean) => {
    const query = new URLSearchParams({ confirmed_ratio: String(confirmedRatio), use_immediately: String(useImmediately) })
    if (expected) query.set('expected_asset_id', expected)
    const form = new FormData()
    form.append('file', file)
    const response = await fetch(`${phasedPath(batchId)}/jobs/${jobId}/image/upload?${query}`, {
      method: 'POST', headers: { 'Idempotency-Key': key }, body: form,
    })
    if (!response.ok) throw new Error(`API ${response.status}: ${await response.text()}`)
    return await response.json() as PhasedReview
  },
  exportAI: async (id: string, jobIds: string[]) => {
    const res = await fetch(`${phasedPath(id)}/prompt-json/export`, { method: 'POST',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ job_ids: jobIds }) })
    if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`)
    return { blob: await res.blob(), filename: downloadFilename(res.headers) || `goi-anh-ai-${id}.zip`,
      included: Number(res.headers.get('X-Included-Count')), skipped: res.headers.get('X-Skipped-Jobs') || '' }
  },
  previewJSON: (id: string, document: PromptJSONDocument) => fetchAPI<PromptJSONPreview>(`${phasedPath(id)}/prompt-json/preview`, {
    method: 'POST', body: JSON.stringify(document),
  }),
  applyJSON: (id: string, body: { document: PromptJSONDocument; preview_fingerprint: string; confirmed: true }, key: string) =>
    fetchAPI<PromptJSONReceipt>(`${phasedPath(id)}/prompt-json/apply`, { method: 'POST', headers: { 'Idempotency-Key': key }, body: JSON.stringify(body) }),
  jsonReceipt: (id: string, key: string) => fetchAPI<{ applied: boolean; receipt: PromptJSONReceipt | null }>(`${phasedPath(id)}/prompt-json/receipts/${key}`),
  // An explicit (even empty) selection is always sent so the server can reject
  // it; only an omitted argument keeps the legacy "all eligible" request.
  continueClips: (id: string, jobIds?: string[]) => fetchAPI<PhasedReview>(`${phasedPath(id)}/continue-clips`,
    jobIds !== undefined ? { method: 'POST', body: JSON.stringify({ job_ids: jobIds }) } : { method: 'POST' }),
  review: (id: string) => fetchAPI<PhasedReview>(`${phasedPath(id)}/review`),
  select: (id: string, jobId: string, assetId: string) => fetchAPI<PhasedReview>(`${phasedPath(id)}/jobs/${jobId}/image/select`, { method: 'POST', body: JSON.stringify({ asset_id: assetId }) }),
  regenerate: (
    id: string,
    jobId: string,
    expectedAssetId: string | null,
    imagePrompt?: string,
    acceptUnknown = false,
    imageOptions?: { image_model?: string | null; image_thinking?: string | null; image_resolution?: string | null },
  ) => fetchAPI<PhasedReview>(`${phasedPath(id)}/jobs/${jobId}/image/regenerate`, {
    method: 'POST',
    body: JSON.stringify({
      expected_asset_id: expectedAssetId,
      ...(imagePrompt !== undefined ? { image_prompt: imagePrompt } : {}),
      ...(acceptUnknown ? { accept_unknown: true } : {}),
      ...(imageOptions?.image_model ? {
        image_model: imageOptions.image_model,
        ...(imageOptions.image_thinking ? { image_thinking: imageOptions.image_thinking } : {}),
        ...(imageOptions.image_resolution ? { image_resolution: imageOptions.image_resolution } : {}),
      } : {}),
    }),
  }),
  /** One ZIP download of the in-use image of the given products: the server
   * packs and names the files, so the browser shows one save dialog. GET-only;
   * products without a usable image are skipped server-side. */
  zipImages: (id: string, jobIds: string[]) =>
    fetch(`${phasedPath(id)}/images/zip?job_ids=${jobIds.join(',')}`)
      .then(async res => {
        if (!res.ok) throw new Error(`API ${res.status}: ${await res.text().catch(() => res.statusText)}`)
        const filename = downloadFilename(res.headers)
        return { blob: await res.blob(), filename }
      }),
}

const retargetPath = (id: string) => `/api/production/input-batches/${id}/retarget`
/** Mid-flight Flow target switch. Preview is read-only; apply only pins the target
 * and prepares media; continue is the ONE explicit action that queues new work. */
export const retargetAPI = {
  state: (id: string) => fetchAPI<RetargetState>(retargetPath(id)),
  preview: (id: string, target: FlowTarget) => fetchAPI<RetargetPreview>(`${retargetPath(id)}/preview`, {
    method: 'POST', body: JSON.stringify({ target }),
  }),
  apply: (id: string, target: FlowTarget, revision: number, key: string) => fetchAPI<RetargetState>(`${retargetPath(id)}/apply`, {
    method: 'POST', body: JSON.stringify({ target, revision, idempotency_key: key }),
  }),
  continue: (id: string, revision: number) => fetchAPI<RetargetContinue>(`${retargetPath(id)}/continue`, {
    method: 'POST', body: JSON.stringify({ revision }),
  }),
  retryMedia: (id: string, assetId: string) => fetchAPI<RetargetState>(`${retargetPath(id)}/media/${assetId}/retry`, { method: 'POST' }),
}

export const assetURL = (asset: ProductionAsset) => asset.file_url || `/api/production/assets/${asset.id}/file`
export const defaultClips = () => ['', '']
export const addClip = (clips: string[]) => clips.length < 5 ? [...clips, ''] : clips
export const removeClip = (clips: string[], index: number) => clips.length > 1 ? clips.filter((_, i) => i !== index) : clips
export function moveClip(clips: string[], index: number, direction: number) {
  const result = [...clips], target = index + direction
  if (target >= 0 && target < result.length) [result[index], result[target]] = [result[target], result[index]]
  return result
}
export async function saveDraft(body: JobInput, files: File[], existingId: string | null, onCreated: (id: string) => void) {
  const id = existingId || (await productionAPI.create(body)).id
  onCreated(id)
  if (files.length) await productionAPI.upload(id, files)
  return id
}
