import type { AutoBatchDraft, BatchPageMode, ProductionExecutionTarget, ProductionInputBatch, ProductionInputExecution } from './types'
import { DEFAULT_VIDEO_MODEL } from './api'

const ACTIVE_STATUSES = new Set(['PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'FINALIZING'])

export const emptyDraft: AutoBatchDraft = { name: '', flowkit_project_id: '', orientation: 'HORIZONTAL', material: 'realistic', image_prompt: '', clip_prompts: ['', ''], kol_enabled: false, video_model_key: DEFAULT_VIDEO_MODEL, pending_file_names: [] }

export function jsonVideoPrompts(draft: AutoBatchDraft) {
  // PHASED (Flow clips) or Flow x Muse (HYBRID + MUSE) may take their video prompts as JSON.
  return (draft.review_mode === 'PHASED' || (draft.review_mode === 'HYBRID' && draft.video_engine === 'MUSE')) && draft.video_prompt_mode === 'JSON'
}

export function missingClipPrompts(draft: AutoBatchDraft) {
  return !jsonVideoPrompts(draft) && (!draft.clip_prompts.length || draft.clip_prompts.some(p => !p.trim()))
}

/** The blank, independent draft a deliberate "Tạo lô mới" starts from. A fresh
 * copy of `emptyDraft` (never the shared object); PHASED carries its review_mode
 * so the create payload/fingerprint stay mode-correct, AUTO carries none. HYBRID
 * carries the Vids defaults; the profile stays unset until the user picks one. */
/** The page that owns a stored batch: Flow x Muse is a HYBRID batch on the MUSE engine. */
export function pageModeOf(batch: Pick<ProductionInputBatch, 'review_mode' | 'video_engine'>): BatchPageMode {
  if (batch.review_mode === 'HYBRID') return batch.video_engine === 'MUSE' ? 'MUSE' : 'HYBRID'
  return batch.review_mode === 'PHASED' ? 'PHASED' : 'AUTO'
}
export function newBatchDraft(mode: BatchPageMode): AutoBatchDraft {
  if (mode === 'PHASED') return { ...emptyDraft, review_mode: 'PHASED', image_model: 'NANO_BANANA_3', image_thinking: 'MEDIUM', image_resolution: '1K' }
  // Flow x Muse: a HYBRID batch on the MUSE engine; portrait by default (Muse 9:16).
  if (mode === 'MUSE') return { ...emptyDraft, orientation: 'VERTICAL', review_mode: 'HYBRID', video_engine: 'MUSE', image_engine: 'FLOW', image_model: 'NANO_BANANA_3', image_thinking: 'MEDIUM', image_resolution: '1K', muse_duration_sec: 8 }
  if (mode === 'HYBRID') return { ...emptyDraft, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: null, vids_model: 'OMNI_1080P', vids_aspect_ratio: '9:16', vids_duration_sec: 8 }
  return { ...emptyDraft }
}

export interface ApiFailure { status: number | null; detail: string; message: string }

/** `fetchAPI` throws `API <status>: <body>`. Decode the status and the FastAPI
 * `detail` text without trusting an unparsable body, so error handling can tell
 * an answered API failure apart from a real transport/connection failure. */
export function apiFailure(error: unknown): ApiFailure {
  const message = error instanceof Error ? error.message : String(error ?? '')
  const status = Number(/^API (\d{3}):/.exec(message)?.[1] || '') || null
  let detail = ''
  const body = message.indexOf('{')
  if (body >= 0) {
    try {
      const parsed = JSON.parse(message.slice(body)) as { detail?: unknown } | null
      if (parsed && typeof parsed.detail === 'string') detail = parsed.detail
    } catch { /* not JSON: fall through to the regex/extraction below */ }
  }
  if (!detail) detail = message.match(/"detail"\s*:\s*"([^"]+)"/)?.[1] || (status ? '' : message)
  return { status, detail, message }
}

/** A 409 on an idempotency-guarded create means this key is already bound to
 * different input: a different plan was submitted under the same key. */
export function isIdempotencyConflict(error: unknown) {
  const { status, detail } = apiFailure(error)
  return status === 409 && /idempotency key/i.test(detail)
}

const CONNECTION_ERROR = 'Không hoàn tất được thao tác. Hãy kiểm tra kết nối agent rồi thử lại.'

// Manual-retry target failures carry an allowlisted FLOW_TARGET_* code from the
// backend. Map only those codes to operator guidance; the raw body (which may
// hold connection ids or tab details) is never echoed. Everything else returns
// null so the caller keeps its own message untouched.
const FLOW_TARGET_ERRORS: Record<string, string> = {
  FLOW_TARGET_UNAVAILABLE: 'Chưa có tab Flow hợp lệ cho project này. Mở đúng project trong Chrome trên Extension đang kết nối rồi thử lại.',
  FLOW_TARGET_AMBIGUOUS: 'Đang mở nhiều tab Flow cho project này. Chỉ giữ đúng một tab rồi bấm Tạo lại.',
  FLOW_TARGET_ACCOUNT_MISMATCH: 'Tab Flow cho project này đang dùng tài khoản khác bản đã ràng buộc. Mở lại tab với đúng tài khoản rồi thử lại.',
  FLOW_TARGET_PROJECT_MISMATCH: 'Tab đã ràng buộc thuộc project khác. Chọn lại tab cho project này rồi thử lại.',
}
export function flowTargetError(error: unknown): string | null {
  const { status, detail } = apiFailure(error)
  if (status === 409 || status === 422) {
    for (const code of Object.keys(FLOW_TARGET_ERRORS)) {
      if (detail.startsWith(code) || detail.includes(code)) return FLOW_TARGET_ERRORS[code]
    }
  }
  return null
}

export function friendlyError(error: unknown) {
  const { status, detail } = apiFailure(error)
  if (/active FlowKit project/i.test(detail)) return 'Hãy chọn một dự án Flow đang hoạt động.'
  // Tightened: a broad /material/ also matched the "Materialized input batches…"
  // conflict detail and shadowed its own guidance.
  if (/choose an available image material|material is invalid|material not available/i.test(detail)) return 'Phong cách đã chọn không còn khả dụng. Hãy chọn lại.'
  if (isIdempotencyConflict(error)) return 'Kế hoạch đã thay đổi so với lần gửi trước. Hãy gửi lại để lưu khoá chống trùng mới cho kế hoạch hiện tại.'
  if (/changed by another request|changed; reload before saving/i.test(detail)) return 'Kế hoạch đã được cập nhật ở nơi khác. Trang sẽ tải lại dữ liệu mới nhất.'
  if (/already materialized/i.test(detail)) return 'Lô này đã tạo job ở phiên trước nên không tạo lại được. Hãy tải lại trang để xem trạng thái mới nhất.'
  if (/Materialized input batches/i.test(detail)) return 'Lô này đã tạo job nên không thể chỉnh sửa kế hoạch.'
  if (/Enable KOL before uploading/i.test(detail)) return 'Hãy bật KOL cho kế hoạch này trước khi tải ảnh KOL.'
  if (/No eligible safe jobs remain/i.test(detail)) return 'Không còn job nào đủ điều kiện an toàn cho bước này.'
  if (/preset KOL snapshot is unavailable/i.test(detail)) return 'Ảnh KOL của preset đã áp dụng không còn khả dụng. Hãy chọn lại ảnh KOL.'
  if (/400 MB/i.test(detail)) return 'Mỗi lần tải tối đa 400 MB. Hãy chọn ít ảnh hơn rồi thử lại.'
  if (/20 MB|valid image|JPEG|PNG|WebP/i.test(detail)) {
    // Backend decode errors are filename-specific; surface them instead of a generic text.
    const named = /^[\w .()-]{1,120}\.[\w]{1,10}[\w .()-]*:/.exec(detail)
    return named ? detail : 'Ảnh không hợp lệ. Chỉ dùng JPEG, PNG hoặc WebP, tối đa 20 MB mỗi ảnh.'
  }
  // An answered API error is never a connection problem; only errors with no
  // HTTP status (transport failures, unknown local failures) keep that wording.
  if (status && status >= 500) return `Agent gặp lỗi khi xử lý yêu cầu (mã ${status}). Hãy thử lại sau.`
  if (status && status >= 400) return `Agent đã từ chối yêu cầu (mã ${status}). Hãy kiểm tra lại dữ liệu trên trang rồi thử lại.`
  return CONNECTION_ERROR
}

const IMAGE_MIME = ['image/jpeg', 'image/png', 'image/webp']
// Some browsers report an empty File.type for uncommonly-cased names; the
// filename extension is a secondary hint and the backend verifies real content.
const IMAGE_EXT = /\.(jpe?g|png|webp)$/i

export function validFiles(files: File[]) {
  return files.length <= 100 && files.every(f => f.size > 0 && f.size <= 20 * 1024 * 1024 && (IMAGE_MIME.includes(f.type) || IMAGE_EXT.test(f.name))) && files.reduce((n, f) => n + f.size, 0) <= 400 * 1024 * 1024
}

export function resizeClipPrompts(prompts: string[], count: number) {
  const next = Math.max(1, Math.min(5, count))
  return next > prompts.length ? [...prompts, ...Array(next - prompts.length).fill('')] : prompts.slice(0, next)
}

export function autoBatchSummary(refs: number, clips: number, hasKol = false) {
  return { jobs: refs, images: refs, clips: refs * clips, videos: refs, kol: hasKol ? 1 : 0 }
}

export function isExecutionActive(items: ProductionInputExecution[] = []) {
  return items.some(item => ACTIVE_STATUSES.has(item.status))
}

export function executionRemaining(plan: ProductionInputBatch, target: ProductionExecutionTarget) {
  if (target === 'IMAGE') return plan.summary.generated_images_expected - plan.stage_summary.images_completed
  if (target === 'CLIPS') return plan.summary.generated_clips_expected - plan.stage_summary.clips_completed
  return plan.summary.final_videos_expected - plan.stage_summary.finals_completed
}

export function lastJobError(plan: ProductionInputBatch, execution: ProductionInputExecution) {
  if (execution.coordinator_error) return execution.coordinator_error
  const job = plan.jobs.find(item => item.id === execution.job_id)
  return job?.error || job?.clips.find(clip => clip.error)?.error || job?.generated_image?.metadata.download_error || job?.final_video?.metadata.download_error || ''
}
