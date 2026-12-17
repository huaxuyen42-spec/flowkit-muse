import type { AutoBatchDraft, ProductionPreset } from './types'
import { defaultFlowImageConfig, normalizeFlowImageSelection } from './FlowImageModelFields'

export function hasMeaningfulAutoConfig(draft: AutoBatchDraft) {
  return Boolean(draft.name.trim() || draft.image_prompt.trim() || draft.clip_prompts.some(prompt => prompt.trim()) || draft.kol_enabled)
}

export function applyPreset(draft: AutoBatchDraft, preset: ProductionPreset): AutoBatchDraft {
  const isV2FlowScope = (draft.review_mode === 'PHASED' || (draft.review_mode === 'HYBRID' && draft.video_engine === 'MUSE'))
    && draft.image_engine !== 'MUSE'
  const flowImagePatch = isV2FlowScope
    ? (preset.image_model
      ? normalizeFlowImageSelection(preset.image_model, preset.image_thinking, preset.image_resolution)
      : defaultFlowImageConfig())
    : (preset.image_model ? normalizeFlowImageSelection(preset.image_model, preset.image_thinking, preset.image_resolution) : {})
  return {
    ...draft,
    orientation: preset.orientation,
    material: preset.material,
    image_prompt: preset.image_prompt,
    clip_prompts: [...preset.clip_prompts],
    ...flowImagePatch,
    ...(preset.video_model_key != null ? { video_model_key: preset.video_model_key } : {}),
    ...(preset.vids_model != null ? { vids_model: preset.vids_model } : {}),
    ...(preset.vids_aspect_ratio != null ? { vids_aspect_ratio: preset.vids_aspect_ratio } : {}),
    ...(preset.vids_duration_sec != null ? { vids_duration_sec: preset.vids_duration_sec } : {}),
    kol_enabled: preset.kol_enabled,
    pending_kol_name: undefined,
    applied_preset: {
      preset_id: preset.id,
      preset_name_at_creation: preset.name,
      preset_kol_asset_id: preset.kol_asset?.id || null,
      kol_asset: preset.kol_asset ? { ...preset.kol_asset, metadata: { ...preset.kol_asset.metadata } } : null,
    },
  }
}

export function setDraftKolEnabled(draft: AutoBatchDraft, enabled: boolean): AutoBatchDraft {
  return {
    ...draft,
    kol_enabled: enabled,
    applied_preset: !enabled && draft.applied_preset ? {
      ...draft.applied_preset,
      preset_kol_asset_id: null,
      kol_asset: null,
    } : draft.applied_preset,
  }
}
