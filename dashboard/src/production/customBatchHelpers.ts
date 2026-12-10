import type { CustomDefaults, CustomJobDraft, ProductionPreset } from './types'

export const CUSTOM_STORAGE_KEY = 'production.bulk.custom.v2'
export const CUSTOM_MAX_JOBS = 100
const allowed = new Set(['name', 'image_prompt', 'clip_prompts', 'flowkit_project_id', 'orientation', 'material'])

export const newCustomJob = (defaults: CustomDefaults): CustomJobDraft => ({
  client_row_id: crypto.randomUUID(), name: '', image_prompt: defaults.image_prompt, files: [],
  flowkit_project_id: defaults.flowkit_project_id, flow_target: defaults.flow_target, orientation: defaults.orientation,
  material: defaults.material, clip_prompts: [...defaults.clip_prompts],
  preset_id: defaults.applied_preset?.preset_id || null,
  preset_name_at_creation: defaults.applied_preset?.preset_name_at_creation || null,
  preset_kol_asset_id: defaults.applied_preset?.preset_kol_asset_id || null,
})

export function applyCustomPreset(preset: ProductionPreset): Omit<CustomDefaults, 'flowkit_project_id' | 'flow_target'> {
  return {
    orientation: preset.orientation,
    material: preset.material,
    image_prompt: preset.image_prompt,
    clip_prompts: [...preset.clip_prompts],
    ...(preset.video_model_key != null ? { video_model_key: preset.video_model_key } : {}),
    applied_preset: {
      preset_id: preset.id,
      preset_name_at_creation: preset.name,
      preset_kol_asset_id: preset.kol_enabled ? preset.kol_asset?.id || null : null,
      kol_asset: preset.kol_enabled && preset.kol_asset ? { ...preset.kol_asset, metadata: { ...preset.kol_asset.metadata } } : null,
    },
  }
}

export const duplicateCustomJob = (job: CustomJobDraft): CustomJobDraft => ({
  ...job, client_row_id: crypto.randomUUID(), name: `${job.name || 'Video'} (bản sao)`, files: [...job.files], clip_prompts: [...job.clip_prompts],
})

export function validateCustomJobs(jobs: CustomJobDraft[]) {
  const errors: string[] = []
  if (!jobs.length) errors.push('Cần ít nhất một video.')
  if (jobs.length > CUSTOM_MAX_JOBS) errors.push(`Mỗi lần chỉ lưu tối đa ${CUSTOM_MAX_JOBS} video.`)
  jobs.forEach((job, index) => {
    const label = `Video ${index + 1}`
    if (!job.name.trim()) errors.push(`${label} chưa có tên.`)
    if (!job.image_prompt.trim()) errors.push(`${label} chưa có prompt tạo ảnh.`)
    if (!job.flowkit_project_id) errors.push(`${label} chưa chọn Flow project.`)
    if (job.clip_prompts.length < 1 || job.clip_prompts.length > 5) errors.push(`${label} cần từ 1 đến 5 prompt clip.`)
    job.clip_prompts.forEach((prompt, clip) => { if (!prompt.trim()) errors.push(`Prompt clip ${clip + 1} của ${label} đang trống.`) })
  })
  return errors
}

export function parseCustomJson(text: string, defaults: CustomDefaults): CustomJobDraft[] {
  if (new Blob([text]).size > 1024 * 1024) throw new Error('JSON không được vượt quá 1 MB.')
  let parsed: unknown
  try { parsed = JSON.parse(text) } catch { throw new Error('JSON không hợp lệ. Hãy kiểm tra dấu phẩy và dấu ngoặc.') }
  if (!Array.isArray(parsed) || !parsed.length || parsed.length > CUSTOM_MAX_JOBS) throw new Error(`JSON phải là mảng từ 1 đến ${CUSTOM_MAX_JOBS} video.`)
  return parsed.map((raw, index) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error(`Video ${index + 1} phải là một object.`)
    const row = raw as Record<string, unknown>
    const unknown = Object.keys(row).filter(key => !allowed.has(key))
    if (unknown.length) throw new Error(`Video ${index + 1} có trường không được phép: ${unknown.join(', ')}.`)
    if (!Array.isArray(row.clip_prompts) || row.clip_prompts.length < 1 || row.clip_prompts.length > 5 || row.clip_prompts.some(value => typeof value !== 'string' || !value.trim())) throw new Error(`Video ${index + 1} cần 1–5 clip_prompts không trống.`)
    for (const key of ['name', 'image_prompt'] as const) if (typeof row[key] !== 'string' || !row[key].trim()) throw new Error(`Video ${index + 1} thiếu ${key}.`)
    const orientation = row.orientation ?? defaults.orientation
    if (orientation !== 'HORIZONTAL' && orientation !== 'VERTICAL') throw new Error(`Video ${index + 1} có orientation không hợp lệ.`)
    for (const key of ['flowkit_project_id', 'material'] as const) if (row[key] !== undefined && typeof row[key] !== 'string') throw new Error(`Video ${index + 1} có ${key} không hợp lệ.`)
    return { client_row_id: crypto.randomUUID(), name: (row.name as string).trim(), image_prompt: (row.image_prompt as string).trim(), files: [],
      clip_prompts: (row.clip_prompts as string[]).map(value => value.trim()), flowkit_project_id: (row.flowkit_project_id as string | undefined) || defaults.flowkit_project_id,
      flow_target: defaults.flow_target,
      orientation, material: (row.material as string | undefined) || defaults.material,
      preset_id: defaults.applied_preset?.preset_id || null, preset_name_at_creation: defaults.applied_preset?.preset_name_at_creation || null,
      preset_kol_asset_id: defaults.applied_preset?.preset_kol_asset_id || null } as CustomJobDraft
  })
}

export const recoveryValue = (defaults: CustomDefaults, jobs: CustomJobDraft[]) => JSON.stringify({ version: 2, saved_at: Date.now(), defaults, jobs: jobs.map(({ files, ...job }) => ({ ...job, file_hints: files.map(file => ({ name: file.name, size: file.size, type: file.type })) })) })
