import { fetchAPI } from '../api/client'
import type { ProductionPreset, ProductionPresetDraft } from './types'

const base = '/api/production/presets'
const key = () => crypto.randomUUID()
const body = (draft: ProductionPresetDraft) => ({
  name: draft.name.trim(),
  description: draft.description.trim() || null,
  orientation: draft.orientation,
  material: draft.material,
  image_prompt: draft.image_prompt.trim(),
  clip_count: draft.clip_prompts.length,
  clip_prompts: draft.clip_prompts.map(prompt => prompt.trim()),
  kol_enabled: draft.kol_enabled,
  image_model: draft.image_model ?? null,
  image_thinking: draft.image_thinking ?? null,
  image_resolution: draft.image_resolution ?? null,
  video_model_key: draft.video_model_key ?? null,
  vids_model: draft.vids_model ?? null,
  vids_aspect_ratio: draft.vids_aspect_ratio ?? null,
  vids_duration_sec: draft.vids_duration_sec ?? null,
})

export const presetAPI = {
  list: (includeArchived = true) => fetchAPI<ProductionPreset[]>(`${base}?include_archived=${includeArchived}`),
  get: (id: string) => fetchAPI<ProductionPreset>(`${base}/${id}`),
  create: (draft: ProductionPresetDraft) => fetchAPI<ProductionPreset>(base, { method: 'POST', headers: { 'Idempotency-Key': key() }, body: JSON.stringify(body(draft)) }),
  update: (preset: ProductionPreset, draft: ProductionPresetDraft) => fetchAPI<ProductionPreset>(`${base}/${preset.id}`, { method: 'PATCH', body: JSON.stringify({ ...body(draft), expected_updated_at: preset.updated_at }) }),
  duplicate: (id: string, name: string) => fetchAPI<ProductionPreset>(`${base}/${id}/duplicate`, { method: 'POST', headers: { 'Idempotency-Key': key() }, body: JSON.stringify({ name: name.trim() }) }),
  archive: (id: string) => fetchAPI<ProductionPreset>(`${base}/${id}/archive`, { method: 'POST' }),
  restore: (id: string) => fetchAPI<ProductionPreset>(`${base}/${id}/archive`, { method: 'DELETE' }),
  remove: (id: string) => fetchAPI<void>(`${base}/${id}`, { method: 'DELETE' }),
  uploadKol: (id: string, file: File) => { const data = new FormData(); data.append('files', file); return fetchAPI<ProductionPreset>(`${base}/${id}/kol`, { method: 'PUT', headers: { 'Idempotency-Key': key() }, body: data }) },
  removeKol: (id: string) => fetchAPI<ProductionPreset>(`${base}/${id}/kol`, { method: 'DELETE' }),
}
