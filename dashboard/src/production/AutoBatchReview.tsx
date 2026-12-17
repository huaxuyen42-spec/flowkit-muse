import { targetLabel } from './flowTargetHelpers'
import type { ReactNode } from 'react'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../components/ui/dialog'
import { applyPreset } from './autoPresetHelpers'
import { executionRemaining } from './autoBatchHelpers'
import { UNRECORDED_MODEL_LABEL, videoModelName } from './api'
import type { AutoBatchDraft, MaterialOption, ProductionExecutionTarget, ProductionInputBatch, ProductionPreset, ProjectOption } from './types'

export function AutoBatchReviewDialog({ title, description, children, busy, blocked, error, confirmLabel, onConfirm, onCancel, trigger }: {
  title: string; description: string; children: ReactNode; busy: boolean; blocked?: boolean; error: string
  confirmLabel: string; onConfirm: () => void; onCancel: () => void; trigger: HTMLElement | null
}) {
  return <Dialog open onOpenChange={open => { if (!open && !busy) onCancel() }}>
    <DialogContent className="auto-batch-review-dialog" showCloseButton={false}
      onInteractOutside={e => e.preventDefault()} onEscapeKeyDown={e => { if (busy) e.preventDefault() }}
      onCloseAutoFocus={e => { e.preventDefault(); (trigger?.isConnected ? trigger : document.querySelector<HTMLButtonElement>('#auto-batch-execution button:not(:disabled)'))?.focus() }}>
      <DialogTitle>{title}</DialogTitle><DialogDescription>{description}</DialogDescription>
      <div className="auto-batch-review-body">{children}{error && <p className="auto-batch-review-warning" role="alert">{error}</p>}</div>
      <div className="auto-batch-dialog-actions"><Button type="button" variant="outline" disabled={busy} onClick={onCancel}>Hủy</Button><Button type="button" disabled={busy || blocked} onClick={onConfirm}>{busy ? 'Đang kiểm tra / gửi…' : confirmLabel}</Button></div>
    </DialogContent>
  </Dialog>
}

const projectName = (id: string, projects: ProjectOption[]) => `${projects.find(p => p.id === id)?.name || 'Dự án không có trong danh sách hoạt động'} (${id || 'chưa chọn'})`
const aspect = (value: string) => value === 'VERTICAL' ? 'Dọc · 9:16' : value === 'HORIZONTAL' ? 'Ngang · 16:9' : value
const model = (key: string | null | undefined) => key ? `${videoModelName(key)} (${key})` : UNRECORDED_MODEL_LABEL
function PromptValue({ value }: { value: string }) {
  return <details><summary>{value ? value.slice(0, 100) + (value.length > 100 ? '…' : '') : '(Trống / không có)'} · Xem đầy đủ</summary><pre>{value || '(Trống / không có)'}</pre></details>
}
export function AutoBatchPresetPreview({ draft, preset, kolFile, projects, materials }: {
  draft: AutoBatchDraft; preset: ProductionPreset; kolFile: File | null; projects: ProjectOption[]; materials: MaterialOption[]
}) {
  const proposed = applyPreset(draft, preset)
  const rows: { name: string; before: string; after: string; critical?: boolean; prompt?: boolean }[] = []
  function add(name: string, before: string, after: string, critical = false, prompt = false) {
    if (before !== after) rows.push({ name, before, after, critical, prompt })
  }
  add('Google Flow project', projectName(draft.flowkit_project_id, projects), projectName(proposed.flowkit_project_id, projects), true)
  add('Video model', model(draft.video_model_key), model(proposed.video_model_key), true)
  if (draft.review_mode === 'HYBRID') {
    add('Google Vids model', draft.vids_model || 'OMNI_1080P', proposed.vids_model || 'OMNI_1080P', true)
    add('Thời lượng Google Vids', String(draft.vids_duration_sec ?? 8), String(proposed.vids_duration_sec ?? 8))
  }
  add('Khung hình', aspect(draft.orientation), aspect(proposed.orientation), true)
  add('Số clip mỗi sản phẩm', String(draft.clip_prompts.length), String(proposed.clip_prompts.length), true)
  add('Phong cách', materials.find(m => m.id === draft.material)?.name || draft.material, materials.find(m => m.id === proposed.material)?.name || proposed.material)
  add('Prompt tạo ảnh', draft.image_prompt, proposed.image_prompt, false, true)
  for (let i = 0; i < Math.max(draft.clip_prompts.length, proposed.clip_prompts.length); i++) add(`Clip Prompt ${i + 1}`, draft.clip_prompts[i] ?? '', proposed.clip_prompts[i] ?? '', false, true)
  const kol = (enabled: boolean, asset?: { id: string; metadata: { filename?: string } } | null) => `${enabled ? 'Bật' : 'Tắt'} · ${asset ? `${asset.metadata.filename || 'Ảnh KOL'} (${asset.id})` : 'Không có ảnh'}`
  add('KOL', kol(draft.kol_enabled, draft.applied_preset?.kol_asset) + (kolFile ? ` · Ảnh chờ tải: ${kolFile.name}` : draft.pending_kol_name ? ` · Tệp cần chọn lại: ${draft.pending_kol_name}` : ''), kol(proposed.kol_enabled, proposed.applied_preset?.kol_asset), true)
  add('Preset gắn với lô', draft.applied_preset ? `${draft.applied_preset.preset_name_at_creation} (${draft.applied_preset.preset_id})` : 'Chưa có', `${preset.name} (${preset.id})`)
  return <>
    <p className="auto-batch-review-warning">Account, Project, Chrome Tab, ảnh sản phẩm và tên lô được giữ nguyên. Preset cũ chưa lưu model sẽ giữ model hiện tại.</p>
    {preset.archived_at && <p className="auto-batch-review-warning">Preset đã lưu trữ. Hãy kiểm tra trước khi dùng.</p>}
    {kolFile && <p>Áp dụng sẽ bỏ ảnh KOL đang chờ tải và dùng cấu hình KOL của preset.</p>}
    {!rows.length ? <p role="status">Cấu hình hiện tại đã khớp preset; không có thay đổi.</p> : <div className="auto-batch-changes">{rows.map(row => <section key={row.name} className={row.critical ? 'critical' : ''}><h3>{row.name}{row.critical && <span> · Quan trọng</span>}</h3><div><div><small>Hiện tại</small>{row.prompt ? <PromptValue value={row.before} /> : <p>{row.before}</p>}</div><span aria-hidden="true">→</span><div><small>Sau khi áp dụng</small>{row.prompt ? <PromptValue value={row.after} /> : <p>{row.after}</p>}</div></div></section>)}</div>}
  </>
}

export function AutoBatchPreRun({ plan, projects, target, runAll }: {
  plan: ProductionInputBatch; projects: ProjectOption[]; target?: ProductionExecutionTarget; runAll?: boolean
}) {
  return <>
    <dl className="auto-batch-review-facts">
      <div><dt>Tên lô</dt><dd>{plan.name}</dd></div>
      {plan.image_engine === 'MUSE'
        ? <div><dt>Engine ảnh</dt><dd>Muse</dd></div>
        : <><div><dt>Google Flow project</dt><dd>{projectName(plan.flowkit_project_id, projects)}</dd></div>
          <div><dt>Tab/account</dt><dd>{targetLabel(plan.flow_target)}</dd></div></>}
      <div><dt>Video model đã lưu</dt><dd>{model(plan.video_model_key)}</dd></div>
      <div><dt>Khung hình / phong cách</dt><dd>{aspect(plan.orientation)} · {plan.material}</dd></div>
      <div><dt>Ảnh sản phẩm / job dự kiến</dt><dd>{plan.items.length} / {plan.summary.production_jobs_expected}</dd></div>
      <div><dt>Clip mỗi job / tổng clip</dt><dd>{plan.clip_prompts.length} / {plan.summary.generated_clips_expected}</dd></div>
      <div><dt>Video cuối dự kiến</dt><dd>{plan.summary.final_videos_expected}</dd></div>
      <div><dt>Prompt tạo ảnh</dt><dd>{plan.image_prompt.trim() ? 'Đã có' : 'Còn thiếu'}</dd></div>
      <div><dt>Prompt clip</dt><dd>{plan.clip_prompts.filter(p => p.trim()).length}/{plan.clip_prompts.length} đã có</dd></div>
      <div><dt>KOL</dt><dd>{plan.kol_enabled ? plan.kol_asset ? `Bật · ${plan.kol_asset.metadata.filename || plan.kol_asset.id}` : 'Bật · thiếu ảnh' : 'Không dùng'}</dd></div>
    </dl>
    {target ? <p className="auto-batch-review-warning"><strong>{runAll ? 'Chạy toàn bộ đến video cuối' : target === 'IMAGE' ? 'Tạo ảnh hàng loạt' : target === 'CLIPS' ? 'Tạo clip hàng loạt' : 'Ghép video hàng loạt'}</strong>: còn {executionRemaining(plan, target)} {target === 'IMAGE' ? 'ảnh' : target === 'CLIPS' ? 'clip' : 'video cuối'} theo dữ liệu đã lưu. Agent chỉ gửi các job đủ điều kiện và tiếp tục từ trạng thái hiện tại; các bước còn thiếu có thể dùng quota Google Flow.</p> : <p>Tạo job nháp không chạy tạo ảnh hoặc video. Sau khi tạo, bạn có thể chỉnh sửa nếu toàn bộ job vẫn chưa bắt đầu sản xuất.</p>}
    {!!plan.jobs.length && <details><summary>Kiểm tra cấu hình từng job đã lưu ({plan.jobs.length})</summary>{plan.jobs.map(job => <p key={job.id}>{job.name} · {projectName(job.flowkit_project_id, projects)} · {model(job.video_model_key)} · {job.clips.length} clip · {job.status}</p>)}</details>}
  </>
}

export function AutoBatchEditChanges({ before, after, projects }: { before: AutoBatchDraft; after: AutoBatchDraft; projects: ProjectOption[] }) {
  const rows = [
    ['Tên lô', before.name, after.name],
    ['Google Flow project', projectName(before.flowkit_project_id, projects), projectName(after.flowkit_project_id, projects)],
    ['Tab/account', targetLabel(before.flow_target), targetLabel(after.flow_target)],
    ['Video model', model(before.video_model_key), model(after.video_model_key)],
    ['Khung hình', aspect(before.orientation), aspect(after.orientation)],
    ['Phong cách', before.material, after.material],
    ['Số clip mỗi job', String(before.clip_prompts.length), String(after.clip_prompts.length)],
    ['Prompt tạo ảnh', before.image_prompt, after.image_prompt],
    ...Array.from({ length: Math.max(before.clip_prompts.length, after.clip_prompts.length) }, (_, i) => [`Clip Prompt ${i + 1}`, before.clip_prompts[i] || '(Không có)', after.clip_prompts[i] || '(Không có)']),
    ['Preset', before.applied_preset?.preset_name_at_creation || 'Không có', after.applied_preset?.preset_name_at_creation || 'Không có'],
  ].filter(([, a, b]) => a !== b)
  return <><p>Giữ nguyên các job, ảnh sản phẩm, thứ tự và KOL. Chỉ lưu cấu hình; không chạy generation.</p><div className="auto-batch-changes">{rows.length ? rows.map(([name, a, b]) => <section key={name}><h3>{name}</h3><div><div><small>Đã lưu</small><PromptValue value={a} /></div><span>→</span><div><small>Sau khi lưu</small><PromptValue value={b} /></div></div></section>) : <p>Không có thay đổi cấu hình.</p>}</div></>
}
