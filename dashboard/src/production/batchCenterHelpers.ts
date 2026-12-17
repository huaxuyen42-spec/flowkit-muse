import type { AutoBatchDraft, CustomJobDraft, ProductionInputBatch, ReviewMode } from './types'

export type BatchView = 'list' | 'cards'
export const BATCH_VIEW_KEY = 'flowkit.production.batchCenter.view.v1'
export function readBatchView(): BatchView {
  try { return localStorage.getItem(BATCH_VIEW_KEY) === 'list' ? 'list' : 'cards' } catch { return 'cards' }
}
export function saveBatchView(view: BatchView) {
  try { localStorage.setItem(BATCH_VIEW_KEY, view) } catch { /* View still works when storage is unavailable. */ }
}

export const batchStates: Record<string, string> = { DRAFT: 'Lô nháp', READY: 'Chưa bắt đầu', RUNNING: 'Đang sản xuất', WAITING: 'Chờ kết nối / xác minh', ATTENTION: 'Lỗi / cần kiểm tra', REVIEW: 'Chưa hoàn tất / chờ duyệt', COMPLETED: 'Đã hoàn thành' }
export const batchKinds: Record<string, string> = { PHASED: 'Phased Batch', AUTO: 'Auto Batch', HYBRID: 'Hybrid Batch (Flow + Google Vids)', CUSTOM: 'Custom Batch', LEGACY: 'Job độc lập / legacy' }
/** Stable selection identity for a batch. Never key selection by name. */
export const selectionKey = (batch: { kind: string; id: string }) => `${batch.kind}:${batch.id}`
export interface BatchSummary {
  id: string; kind: string; video_engine?: string; name: string; created_at: string; updated_at: string; status: string; next_tab: string
  jobs_total: number; jobs_saved: number; images_completed: number; clips_completed: number; clips_total: number
  finals_completed: number; needs_verification: boolean; note: string; can_clone: boolean
}
export interface BatchConfig { name: string; orientation: string; material: string; image_prompt: string; clip_prompts: string[]; video_model_key: string | null }
export interface BatchGroup { summary: BatchSummary; configs: BatchConfig[]; jobs: { id: string; name: string; status: string; current_stage: string; error: string | null }[] }

export function batchKindKey(batch: Pick<BatchSummary, 'kind' | 'video_engine'>): string {
  return batch.kind === 'HYBRID' && batch.video_engine === 'MUSE' ? 'MUSE' : batch.kind
}
export function batchKindLabel(batch: Pick<BatchSummary, 'kind' | 'video_engine'>): string {
  return batchKindKey(batch) === 'MUSE' ? 'Flow x Muse' : (batchKinds[batch.kind] ?? batch.kind)
}
export function visibleKindOptions(modes: readonly string[]): [string, string][] {
  if (modes.length >= 5) return Object.entries(batchKinds)
  if (modes.length <= 1) return []
  return modes.map(mode => [mode, mode === 'MUSE' ? 'Flow x Muse' : (batchKinds[mode] ?? mode)])
}

const bulkRoute: Record<string, string> = { PHASED: 'phased', AUTO: 'auto', HYBRID: 'hybrid', MUSE: 'muse' }
export function batchHref(batch: BatchSummary) {
  const route = bulkRoute[batchKindKey(batch)]
  if (route) return `/production/bulk/${route}?plan=${encodeURIComponent(batch.id)}&tab=${batch.next_tab}`
  return `/production/groups/${batch.kind}/${encodeURIComponent(batch.id)}`
}
export function cloneHref(batch: BatchSummary) {
  const route = bulkRoute[batchKindKey(batch)]
  return route
    ? `/production/bulk/${route}?clone=${encodeURIComponent(batch.id)}`
    : `/production/bulk/custom?cloneKind=${batch.kind}&clone=${encodeURIComponent(batch.id)}`
}
/** Whitelist configuration only. References are chosen anew; the Flow project and
 *  its verified tab binding are kept (the binding is re-verified before dispatch,
 *  and a stale one is re-discovered instead of silently dropped). */
export function cloneBatchDraft(source: ProductionInputBatch): AutoBatchDraft {
  const mode: ReviewMode = source.review_mode === 'PHASED' || source.review_mode === 'HYBRID' ? source.review_mode : 'AUTO'
  return { name: `${source.name} (bản sao)`, flowkit_project_id: source.flowkit_project_id,
    ...(source.flow_target ? { flow_target: source.flow_target } : {}),
    orientation: source.orientation,
    material: source.material, image_prompt: source.image_prompt, clip_prompts: [...source.clip_prompts],
    kol_enabled: source.kol_enabled, video_model_key: source.video_model_key ?? null,
    ...(source.image_model ? { image_model: source.image_model, image_thinking: source.image_thinking ?? null, image_resolution: source.image_resolution ?? null } : {}),
    ...(mode === 'PHASED' ? { review_mode: mode } : {}),
    ...((mode === 'PHASED' || (mode === 'HYBRID' && source.video_engine === 'MUSE')) && source.video_prompt_mode === 'JSON' ? { video_prompt_mode: 'JSON' as const } : {}),
    ...(mode === 'HYBRID' && source.video_engine === 'MUSE' ? { review_mode: mode, video_engine: 'MUSE' as const, image_engine: source.image_engine ?? 'FLOW', muse_duration_sec: source.muse_duration_sec ?? 8 } : {}),
    ...(mode === 'HYBRID' && source.video_engine !== 'MUSE' ? { review_mode: mode, video_engine: 'GOOGLE_VIDS' as const, vids_profile_id: source.vids_profile_id ?? null, vids_model: source.vids_model ?? 'OMNI_1080P', vids_aspect_ratio: source.vids_aspect_ratio ?? '9:16', vids_duration_sec: source.vids_duration_sec ?? 8 } : {}) }
}

export function cloneCustomRows(configs: BatchConfig[]): CustomJobDraft[] {
  return configs.map(config => ({ client_row_id: crypto.randomUUID(), name: `${config.name} (bản sao)`,
    files: [], flowkit_project_id: '', orientation: config.orientation, material: config.material,
    image_prompt: config.image_prompt, clip_prompts: [...config.clip_prompts] }))
}
