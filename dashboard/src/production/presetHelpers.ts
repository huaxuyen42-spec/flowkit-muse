import type { ProductionPresetDraft } from './types'

export const emptyPresetDraft: ProductionPresetDraft = {
  name: '', description: '', orientation: 'HORIZONTAL', material: 'realistic',
  image_prompt: '', clip_prompts: [''], kol_enabled: false,
}

export function resizePresetPrompts(prompts: string[], count: number) {
  const size = Math.max(1, Math.min(5, count))
  return Array.from({ length: size }, (_, index) => prompts[index] || '')
}

export function validatePresetDraft(draft: ProductionPresetDraft) {
  const errors: Record<string, string> = {}
  if (!draft.name.trim()) errors.name = 'Nhập tên preset.'
  else if (draft.name.trim().length > 120) errors.name = 'Tên tối đa 120 ký tự.'
  if (draft.description.length > 2000) errors.description = 'Mô tả tối đa 2.000 ký tự.'
  if (!draft.image_prompt.trim()) errors.image_prompt = 'Nhập prompt tạo ảnh.'
  if (draft.clip_prompts.length < 1 || draft.clip_prompts.length > 5) errors.clip_prompts = 'Preset cần 1–5 clip prompt.'
  else if (draft.clip_prompts.some(prompt => !prompt.trim())) errors.clip_prompts = 'Mỗi clip prompt phải có nội dung.'
  return errors
}

export function friendlyPresetError(error: unknown) {
  const raw = error instanceof Error ? error.message : String(error)
  if (raw.includes('409')) return `Xung đột dữ liệu: ${raw.replace(/^API 409:\s*/, '')}`
  if (raw.includes('413')) return 'Ảnh KOL vượt quá giới hạn tải lên.'
  if (raw.includes('422')) return `Dữ liệu chưa hợp lệ: ${raw.replace(/^API 422:\s*/, '')}`
  return 'Không thể hoàn tất thao tác. Kiểm tra agent và thử lại.'
}
