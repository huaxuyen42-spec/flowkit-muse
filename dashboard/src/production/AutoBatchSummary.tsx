import { targetLabel } from './flowTargetHelpers'
import { jsonVideoPrompts, missingClipPrompts } from './autoBatchHelpers'
import { UNRECORDED_MODEL_LABEL, videoModelName, pickVideoModel, vidsAspectRatio } from './api'
import type { AutoBatchDraft, BatchPageMode, ProductionInputBatch, ProjectOption } from './types'

/** Presentation only: never creates, saves or executes a plan. */
export function AutoBatchSummary({ draft, plan, projects, pendingCount, pendingKol, mode = 'AUTO' }: {
  draft: AutoBatchDraft; plan: ProductionInputBatch | null; projects: ProjectOption[]
  pendingCount: number; pendingKol: boolean; mode?: BatchPageMode
}) {
  const savedCount = plan?.items.length || 0
  const products = savedCount + pendingCount
  const jsonPrompts = (mode === 'PHASED' || mode === 'MUSE') && jsonVideoPrompts(draft)
  const clips = jsonPrompts ? 0 : draft.clip_prompts.length
  const project = projects.find(p => p.id === draft.flowkit_project_id)
  const savedPreset = plan && 'preset_name_at_creation' in plan && typeof plan.preset_name_at_creation === 'string' ? plan.preset_name_at_creation : null
  const preset = draft.applied_preset?.preset_name_at_creation || savedPreset
  const kolReady = !!(pendingKol || plan?.kol_asset || draft.applied_preset?.kol_asset)
  const hybrid = mode === 'HYBRID', muse = mode === 'MUSE', external = hybrid || muse
  const museImage = muse && draft.image_engine === 'MUSE'
  const ratio = vidsAspectRatio(draft.orientation)
  const missing = [
    !draft.name.trim() && 'Tên lô',
    !museImage && !draft.flowkit_project_id && 'Google Flow project',
    !draft.material && 'Phong cách',
    !products && 'Ảnh sản phẩm',
    !draft.image_prompt.trim() && 'Prompt tạo ảnh',
    missingClipPrompts(draft) && 'Prompt cho từng clip',
    draft.kol_enabled && !kolReady && 'Ảnh KOL',
    hybrid && !draft.vids_profile_id && 'Tài khoản Google Vids',
  ].filter(Boolean)
  return <aside className="production-card auto-batch-summary" aria-label="Tóm tắt kế hoạch">
    <span className="auto-batch-eyebrow">LÔ VIDEO CỦA BẠN</span>
    <h2>Tóm tắt kế hoạch</h2>
    {jsonPrompts && <p role="status">Chờ nhập JSON video</p>}
    <div className="auto-batch-totals" aria-live="polite" aria-atomic="true">
      <div><strong>{products}</strong><span>ảnh / job dự kiến</span></div>
      <span className="auto-batch-times" aria-hidden="true">×</span>
      <div><strong>{clips}</strong><span>clip / sản phẩm</span></div>
      <div className="auto-batch-total"><span>Tổng clip dự kiến</span><strong>{products * clips}</strong></div>
    </div>
    <dl className="auto-batch-facts">
      {!museImage && <div><dt>Google Flow project</dt><dd>{project?.name || (draft.flowkit_project_id ? 'Dự án chưa có trong danh sách hoạt động' : 'Chưa chọn')}</dd></div>}
      {!museImage && <div><dt>Tab/account</dt><dd>{targetLabel(draft.flow_target)}</dd></div>}
      {hybrid && <div><dt>Engine ảnh</dt><dd>Google Flow</dd></div>}
      {hybrid && <div><dt>Engine video</dt><dd>Google Vids</dd></div>}
      {hybrid && <div><dt>Tài khoản Vids</dt><dd>{draft.vids_profile_id || 'Chưa chọn'}</dd></div>}
      {hybrid && <div><dt>Model clip</dt><dd>{(draft.vids_model ?? 'OMNI_1080P') === 'OMNI_720P' ? 'Omni 720p' : 'Omni 1080p'}</dd></div>}
      {muse && <div><dt>Engine ảnh</dt><dd>{museImage ? 'Muse' : 'Google Flow'}</dd></div>}
      {muse && <div><dt>Engine video</dt><dd>Muse (nhiều tài khoản)</dd></div>}
      {!external && <div><dt>Video model</dt><dd>{draft.video_model_key ? videoModelName(draft.video_model_key) : UNRECORDED_MODEL_LABEL}</dd></div>}
      <div><dt>Khung hình</dt><dd>{external ? (ratio === '9:16' ? 'Dọc · 9:16' : 'Ngang · 16:9') : draft.orientation === 'VERTICAL' ? 'Dọc · 9:16' : draft.orientation === 'HORIZONTAL' ? 'Ngang · 16:9' : 'Chưa xác định'}</dd></div>
      {hybrid && <div><dt>Thời lượng clip</dt><dd>{draft.vids_duration_sec ?? 8} giây</dd></div>}
      {muse && <div><dt>Thời lượng clip</dt><dd>{draft.muse_duration_sec ?? 8} giây (Muse quyết định)</dd></div>}
      <div><dt>Video cuối dự kiến</dt><dd>{products}</dd></div>
      <div><dt>Preset đã áp dụng</dt><dd>{preset || 'Thiết lập thủ công'}</dd></div>
      <div><dt>Ảnh KOL</dt><dd>{!draft.kol_enabled ? 'Không dùng' : kolReady ? pendingKol ? 'Đang bật · ảnh chờ tải' : 'Đang bật · đã có ảnh' : 'Đang bật · cần chọn ảnh'}</dd></div>
    </dl>
    <p className="auto-batch-file-status">{savedCount} ảnh đã lưu · {pendingCount} ảnh chờ tải</p>
    {!!missing.length && <p className="auto-batch-incomplete">Cần bổ sung: {missing.join(', ')}.</p>}
    {!external && draft.video_model_key && !pickVideoModel(draft.video_model_key) && <p className="auto-batch-incomplete">Model đã lưu không nằm trong các lựa chọn mới. Kiểm tra trước khi chạy.</p>}
    {plan?.materialized_at && <div className="auto-batch-progress">
      <h3>Tiến độ đã lưu</h3>
      <span>Ảnh: {plan.stage_summary.images_completed}/{plan.summary.production_jobs_expected}</span>
      <span>Clip: {plan.stage_summary.clips_completed}/{plan.summary.generated_clips_expected}</span>
      <span>Video cuối: {plan.stage_summary.finals_completed}/{plan.summary.production_jobs_expected}</span>
    </div>}

  </aside>
}
