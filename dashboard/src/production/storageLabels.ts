import type { CleanupCandidateClass, CleanupInventoryItem } from './types'

export const CLASS_TEXT: Record<CleanupCandidateClass, string> = {
  SCOPED_JOB_FILE: 'File thuộc phạm vi Xóa & Dọn dẹp đã xác minh',
  COMPLETED_INTERMEDIATE: 'File trung gian của job hoàn tất — chỉ theo phạm vi đã xác minh',
  OWNER_CONFINED_ORPHAN_REFERENCE: 'Tệp tham chiếu mồ côi trong vùng chủ sở hữu',
  SUPERSEDED_OWNER_FILE: 'Tệp chủ sở hữu đã được thay thế',
  MATERIALIZED_INPUT_ASSET: 'Tài sản đầu vào đã materialize',
  TERMINAL_INPUT_PLAN_METADATA: 'Metadata kế hoạch đầu vào đã kết thúc',
  REPLACED_PRESET_KOL: 'Tệp KOL preset đã được thay thế',
}
export const OWNER_TEXT: Record<string, string> = { PRODUCTION_JOB: 'Job sản xuất', PRODUCTION_INPUT_BATCH: 'Kế hoạch Auto Batch', PRODUCTION_PRESET: 'Preset' }
export const LIFECYCLE_TEXT: Record<string, string> = { DRAFT_INPUT: 'Kế hoạch nháp', JOBS_CREATED: 'Đã tạo job nháp', PARTIALLY_EXECUTED: 'Đang thực thi một phần', COMPLETED: 'Hoàn tất' }

export function ownerLifecycleLabel(item: CleanupInventoryItem): string {
  const base = OWNER_TEXT[item.owner_type] || item.owner_type
  const evidence = item.source_evidence || {}
  const lifecycle = (evidence.owner_lifecycle && typeof evidence.owner_lifecycle === 'object'
    ? evidence.owner_lifecycle : evidence) as Record<string, unknown>
  if (item.owner_type === 'PRODUCTION_JOB') {
    const status = typeof lifecycle.job_status === 'string' ? lifecycle.job_status : null
    return status ? `${base} · ${status}${lifecycle.job_archived === true ? ' · đã lưu trữ' : ''}` : base
  }
  if (item.owner_type === 'PRODUCTION_INPUT_BATCH') {
    const plan = typeof lifecycle.plan_lifecycle === 'string' ? lifecycle.plan_lifecycle : null
    return plan ? `${base} · ${LIFECYCLE_TEXT[plan] || plan}` : base
  }
  if (lifecycle.preset_exists === false) return `${base} · đã xoá`
  return lifecycle.preset_archived === true ? `${base} · đã lưu trữ` : `${base} · đang dùng`
}

export function candidateClassLabel(item: CleanupInventoryItem): string {
  if (!item.candidate_class) return '—'
  return CLASS_TEXT[item.candidate_class] || item.candidate_class
}
