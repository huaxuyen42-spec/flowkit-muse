import type { PhasedImageVersion, PhasedReview, PhasedReviewItem } from './types'
import { apiFailure } from './autoBatchHelpers'

const VIDS_ERRORS: Record<string, string> = {
  VIDS_GENERATION_LIMIT: 'Google Vids báo giới hạn tạo video; kiểm tra hạn mức trong LAB.',
  QUOTA_EXHAUSTED: 'Google Vids báo tài khoản đã hết hạn mức tạo video.',
  RATE_LIMITED: 'Google Vids đang giới hạn tần suất yêu cầu.',
  USER_ACTION_REQUIRED: 'Google Vids cần thao tác thủ công trên trang gốc; kiểm tra LAB.',
  PRE_SUBMIT_TIMEOUT: 'Hết thời gian chuẩn bị yêu cầu Google Vids; chưa gửi tạo video.',
  INVALID_VIDEO_REQUEST: 'Yêu cầu tạo video Google Vids không hợp lệ.',
  SAFETY_FILTER_BLOCKED: 'Google Vids chặn yêu cầu theo bộ lọc an toàn.',
  VIDEO_OUTPUT_INVALID: 'Tệp video Google Vids không vượt qua kiểm tra đầu ra.',
  VIDS_SETTINGS_UNCONFIRMED: 'Không thể xác nhận cài đặt tạo video trên Google Vids.',
  VIDS_DURATION_INVALID: 'Thời lượng Google Vids phải là 8 hoặc 10 giây.',
  VIDS_MODEL_INVALID: 'Model Google Vids không hỗ trợ.',
  VIDS_ASPECT_INVALID: 'Khung hình Google Vids không hỗ trợ.',
  VIDS_PROFILE_REQUIRED: 'Lô chưa chọn tài khoản Google Vids.',
  VIDS_PROFILE_UNKNOWN: 'Tài khoản Google Vids đã chọn không tồn tại trên LAB.',
  VIDS_PROFILE_DISABLED: 'Tài khoản Google Vids đã chọn không khả dụng.',
  VIDS_PROMPT_REQUIRED: 'Prompt clip là bắt buộc.',
  VIDS_QUOTA_EXHAUSTED: 'Google Vids báo tài khoản đã hết hạn mức tạo video.',
  VIDS_QUOTA_REACHED: 'Google Vids báo tài khoản đã đạt hạn mức tạo video.',
  VIDS_SUBMISSION_UNKNOWN: 'Chưa xác nhận được kết quả gửi yêu cầu tạo video trên Google Vids.',
  VIDS_SUBMISSION_REJECTED: 'Google Vids từ chối yêu cầu tạo video.',
  VIDS_RESULT_UNCONFIRMED: 'Chưa xác nhận được kết quả tạo video trên Google Vids.',
  VIDS_TASK_MISSING_AT_LAB: 'LAB không tìm thấy task; kết quả tạo video Google Vids chưa được xác nhận.',
  VIDS_TASK_UNRESOLVED: 'Task Google Vids hiện tại chưa có kết quả được xác nhận.',
  VIDS_DOWNLOAD_MISSING: 'Không tải được tệp video Google Vids từ LAB.',
  VIDS_DOWNLOAD_NOT_VIDEO: 'Tệp tải về từ Google Vids không phải video MP4.',
  VIDS_DOWNLOAD_EMPTY: 'Tệp video Google Vids tải về rỗng hoặc quá nhỏ.',
  VIDS_COMPLETED_WITHOUT_VIDEO: 'LAB báo hoàn tất nhưng chưa có tệp video Google Vids.',
  VIDS_INGEST_FAILED: 'Không tiếp nhận được tệp video Google Vids.',
  VIDS_DURATION_MISMATCH: 'Thời lượng video Google Vids không khớp cấu hình.',
  VIDS_ORIENTATION_MISMATCH: 'Khung hình video Google Vids không khớp cấu hình.',
  VIDS_RESOLUTION_MISMATCH: 'Độ phân giải video Google Vids không khớp cấu hình.',
  VIDS_LAB_OFFLINE: 'Không kết nối được Google Vids LAB.',
  VIDS_LAB_UNREACHABLE: 'Không liên lạc được Google Vids LAB; kết quả yêu cầu chưa được xác nhận.',
  VIDS_LAB_REJECTED: 'Google Vids LAB báo lỗi khi xử lý yêu cầu.',
  VIDS_LAB_FAILED: 'Google Vids LAB báo lỗi tạo video.',
  VIDS_LAB_CANCELLED: 'Google Vids LAB báo task đã dừng.',
  VIDS_LAB_PREFLIGHT_FAILED: 'Không xác nhận được trạng thái sẵn sàng của Google Vids LAB.',
  VIDS_SCOPE_UNSUPPORTED: 'LAB chưa hỗ trợ scheduler theo phạm vi hoặc thao tác được yêu cầu.',
  VIDS_SCHEDULER_BUSY: 'LAB scheduler đang chạy; chờ lượt hiện tại kết thúc.',
  VIDS_SCHEDULER_START_FAILED: 'Không xác nhận được việc khởi chạy scheduler Google Vids LAB.',
}

/** Presentation only: keep the original code/message intact for technical details. */
export function vidsErrorPresentation(cause: unknown, code?: string | null) {
  const { detail, message: raw } = apiFailure(cause)
  const text = detail || raw
  const errorCode = code || text.match(/^([A-Z][A-Z0-9_]+)(?::|\s|$)/)?.[1]
  // Match only the known duration message, including the scheduler's fixed suffix.
  const duration = (!errorCode || errorCode === 'VIDS_SETTINGS_UNCONFIRMED')
    && /^(?:VIDS_SETTINGS_UNCONFIRMED:\s*)?Vids 时长设置未生效(?: 请手动处理后再重试；系统不会自动同意协议或切换平台。)?$/.test(text.trim())
  const validation = /^(?:Lô chưa chọn tài khoản Google Vids\.|Job chưa chốt ảnh nguồn ở Quản lý ảnh\.|Ảnh nguồn đã chốt không hợp lệ\.|Prompt clip là bắt buộc\.|Thời lượng Google Vids phải là 8 hoặc 10 giây\.|Số video tạo đồng thời phải (?:là số nguyên|từ 1 trở lên)\.|Chỉ chọn được phiên bản MP4 đã hoàn tất của clip này\.|Phiên bản không thuộc lane Google Vids của clip này\.|Chưa chọn sản phẩm nào để tạo video\.|Có sản phẩm đã chọn không thuộc lô này\.)$/.test(text)
  return {
    message: duration ? 'Không thể xác nhận thời lượng video đã được áp dụng trên Google Vids.'
      : (errorCode && Object.prototype.hasOwnProperty.call(VIDS_ERRORS, errorCode) && VIDS_ERRORS[errorCode]) || (validation ? text : 'Google Vids gặp lỗi; xem chi tiết kỹ thuật để biết thêm.'),
    technical: [code, raw].filter(Boolean).join('\n'),
  }
}

/** Poll only while the agent still owes a result; a settled gallery stays quiet. */
export const polling = (review: PhasedReview | null) => !!review?.items.some(i => i.clip_state === 'GENERATING' || ['GENERATING', 'REGENERATING', 'WAITING'].includes(i.image_state))
export const continueLabel = (count: number) => `Tiếp tục tạo video cho ${count} sản phẩm`
export const clipLabel = (item: PhasedReviewItem) => !item.clips_started ? '' :
  `${item.clip_state === 'READY' ? 'Đã tạo đủ clip' : item.clip_state === 'FAILED' ? 'Clip cần kiểm tra' : 'Đang tạo clip'} · ${item.clips_completed}/${item.clips_total}`
export const generating = (item: PhasedReviewItem) => item.versions.some(v => v.status === 'GENERATING')

/** The version a card shows: the one in use, else the newest finished one, else the newest attempt. */
export function shownVersion(item: PhasedReviewItem): PhasedImageVersion | undefined {
  const candidates = item.versions.filter(v => !v.history_only)
  return item.versions.find(v => v.asset_id === item.selected_asset_id)
    || [...candidates].reverse().find(v => v.status === 'READY') || candidates[candidates.length - 1]
}

/** Hybrid only: Vids clip generation reads approved_image_asset_id, while a READY
 * image is auto-selected (AUTO) until the operator approves it explicitly. PHASED
 * keeps its existing rule where every finished image is used without an approval. */
export const needsApproval = (item: PhasedReviewItem, hybrid: boolean) =>
  hybrid && item.selection !== 'MANUAL' && shownVersion(item)?.status === 'READY'

/** Which selected products may enter the shared "Tiếp tục tạo video" action.
 * PHASED keeps the backend's ready_for_video verdict; HYBRID can approve and
 * submit any product whose shown image is READY and not being regenerated. */
export const eligibleForVideo = (item: PhasedReviewItem, hybrid: boolean) =>
  item.job_status !== 'COMPLETED' && item.clip_state !== 'READY'
  && !(item.clips_total > 0 && item.clips_completed >= item.clips_total)
  && (hybrid ? !generating(item) && shownVersion(item)?.status === 'READY' : item.ready_for_video)

export const selectionLabel = (selected: number, eligible: number) =>
  `Đã chọn ${selected}/${eligible} sản phẩm đủ điều kiện`

/** One operator-facing state for a HYBRID clip: Đang chờ → Đang chạy → Sẵn sàng / Lỗi. */
export type HybridClip = {
  status: string
  block_reason?: string | null
  vids?: { status: string; lab_status?: string | null; lab_task_id?: string | null } | null
}
export type HybridTone = 'idle' | 'waiting' | 'running' | 'ready' | 'failed' | 'unknown'
const QUEUED_LAB = ['queued', 'retry_wait']

export function hybridClipState(clip: HybridClip): { label: string; tone: HybridTone } {
  const vids = clip.vids
  if (vids) {
    if (vids.status === 'PENDING') return { label: 'Đang chờ', tone: 'waiting' }
    if (vids.status === 'SUBMITTED') {
      // The LAB runs one task at a time: a stored task that is not running yet waits.
      return QUEUED_LAB.includes(vids.lab_status || 'queued')
        ? { label: 'Đang chờ', tone: 'waiting' }
        : { label: 'Đang chạy', tone: 'running' }
    }
    if (vids.status === 'UNKNOWN') return { label: 'Chưa rõ kết quả', tone: 'unknown' }
    if (vids.status === 'FAILED' && clip.status === 'FAILED') return { label: 'Lỗi', tone: 'failed' }
  }
  if (clip.status === 'READY') return { label: 'Sẵn sàng', tone: 'ready' }
  if (clip.status === 'FAILED') return { label: 'Lỗi', tone: 'failed' }
  if (clip.status === 'UNKNOWN') return { label: 'Chưa rõ kết quả', tone: 'unknown' }
  if (clip.status === 'GENERATING' || clip.status === 'REGENERATING') return { label: 'Đang chạy', tone: 'running' }
  return { label: 'Chờ tạo', tone: 'idle' }
}

/** The exact task the backend reuses: submitted, still queued in the LAB, with a stored id. */
export const hybridQueuedTask = (clip: HybridClip) =>
  clip.vids?.status === 'SUBMITTED' && !!clip.vids.lab_task_id
  && QUEUED_LAB.includes(clip.vids.lab_status || 'queued')

/** "Tạo lại" stays enabled for a queued task (one click reuses it and starts the
 * LAB); running/UNKNOWN tasks stay fenced so a duplicate is never submitted. */
export const hybridActionBlock = (clip: HybridClip) =>
  clip.block_reason && !hybridQueuedTask(clip) ? clip.block_reason : null

/** One-line summary of a HYBRID bulk action; the operator sees exactly what the
 * LAB accepted instead of a generic "done". */
export function bulkActionLabel(action: {
  approved?: string[]; submitted?: unknown[]; blocked?: { reason?: string | null }[]
  errors?: unknown[]; scheduler?: { started?: boolean; running?: boolean } | null
}) {
  const parts = [`Đã chốt ${action.approved?.length || 0} ảnh`, `gửi ${action.submitted?.length || 0} clip`]
  if (action.blocked?.length) parts.push(`${action.blocked.length} sản phẩm bị chặn: ${action.blocked[0].reason || 'không rõ lý do'}`)
  if (action.errors?.length) parts.push(`${action.errors.length} lỗi cần kiểm tra`)
  parts.push(action.scheduler?.running ? 'LAB scheduler đang chạy cho lượt này.' : 'LAB scheduler chưa chạy; dùng Tiếp tục task đang chờ ở tab Quản lý video.')
  return parts.join(' · ')
}

/** Follow the work to the video tab only when the LAB accepted every ticked
 * product; anything blocked or errored keeps the operator on the image tab. */
export const canFollowContinue = (action?: { blocked?: unknown[]; errors?: unknown[] } | null) =>
  !action || (!action.blocked?.length && !action.errors?.length)

/** The counter is workers inside one profile, not clips: queued clips wait. */
export const workerHeadline = (scheduler: { active_generations?: number } | null | undefined, maxWorkers: number) =>
  `Đang tạo đồng thời: ${scheduler?.active_generations ?? 0}/${maxWorkers} video`
