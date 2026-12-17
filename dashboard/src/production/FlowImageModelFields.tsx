import type { FlowImageModel, FlowImageResolution, FlowImageThinking } from './types'

export const DEFAULT_FLOW_IMAGE_MODEL: FlowImageModel = 'NANO_BANANA_3'
export const DEFAULT_FLOW_IMAGE_THINKING: FlowImageThinking = 'MEDIUM'
export const DEFAULT_FLOW_IMAGE_RESOLUTION: FlowImageResolution = '1K'

export interface FlowImageConfig {
  image_model?: FlowImageModel | null
  image_thinking?: FlowImageThinking | null
  image_resolution?: FlowImageResolution | null
}

export const FLOW_IMAGE_MODEL_OPTIONS: {
  value: FlowImageModel
  label: string
  shortLabel: string
  thinking: boolean
  resolution2k: boolean
}[] = [
  { value: 'NANO_BANANA_3', label: 'Nano Banana 3', shortLabel: 'Banana 3', thinking: true, resolution2k: true },
  { value: 'NANO_BANANA_2_1', label: 'Nano Banana 2.1', shortLabel: 'Banana 2.1', thinking: true, resolution2k: false },
  { value: 'NANO_BANANA_2_LITE', label: 'Nano Banana 2 Lite', shortLabel: 'Banana 2 Lite', thinking: false, resolution2k: false },
]

/** Retired models kept read-only for legacy batches, presets, and historical versions. */
const LEGACY_FLOW_IMAGE_MODELS: Partial<Record<FlowImageModel, { label: string; shortLabel: string }>> = {
  NANO_BANANA_PRO: { label: 'Nano Banana Pro (cũ)', shortLabel: 'Banana Pro' },
}

export const FLOW_IMAGE_THINKING_OPTIONS: { value: FlowImageThinking; label: string }[] = [
  { value: 'LOW', label: 'Thấp' },
  { value: 'MEDIUM', label: 'Trung bình' },
  { value: 'HIGH', label: 'Cao' },
]

export const FLOW_IMAGE_RESOLUTION_OPTIONS: { value: FlowImageResolution; label: string }[] = [
  { value: '1K', label: '1K' },
  { value: '2K', label: '2K' },
]

export function flowImageCapabilities(model?: FlowImageModel | null) {
  const found = FLOW_IMAGE_MODEL_OPTIONS.find(option => option.value === model)
  return found ? { thinking: found.thinking, resolution2k: found.resolution2k } : { thinking: false, resolution2k: false }
}

export function defaultFlowImageConfig(): Required<FlowImageConfig> {
  return {
    image_model: DEFAULT_FLOW_IMAGE_MODEL,
    image_thinking: DEFAULT_FLOW_IMAGE_THINKING,
    image_resolution: DEFAULT_FLOW_IMAGE_RESOLUTION,
  }
}

export function normalizeFlowImageSelection(
  model: FlowImageModel,
  thinking?: FlowImageThinking | null,
  resolution?: FlowImageResolution | null,
): { image_model: FlowImageModel; image_thinking: FlowImageThinking | null; image_resolution: FlowImageResolution | null } {
  const caps = flowImageCapabilities(model)
  return {
    image_model: model,
    image_thinking: caps.thinking ? (thinking ?? DEFAULT_FLOW_IMAGE_THINKING) : null,
    image_resolution: caps.resolution2k ? (resolution ?? DEFAULT_FLOW_IMAGE_RESOLUTION) : null,
  }
}

export function flowImageLabel(
  model?: FlowImageModel | null,
  thinking?: FlowImageThinking | null,
  resolution?: FlowImageResolution | null,
): string | null {
  if (!model) return null
  const opt = FLOW_IMAGE_MODEL_OPTIONS.find(item => item.value === model)
  const legacy = LEGACY_FLOW_IMAGE_MODELS[model]
  const parts = [opt ? opt.shortLabel : legacy ? legacy.shortLabel : model]
  if (opt?.thinking && thinking) {
    const th = FLOW_IMAGE_THINKING_OPTIONS.find(item => item.value === thinking)
    parts.push(th ? th.label : thinking)
  }
  if (opt?.resolution2k && resolution) parts.push(resolution)
  return parts.join(' · ')
}

export function FlowImageModelFields({
  value,
  disabled = false,
  allowLegacyUnset = false,
  onChange,
}: {
  value: FlowImageConfig
  disabled?: boolean
  /** Keep null selectable on legacy stored batches/presets without silently changing them. */
  allowLegacyUnset?: boolean
  onChange: (patch: { image_model: FlowImageModel | null; image_thinking: FlowImageThinking | null; image_resolution: FlowImageResolution | null }) => void
}) {
  const currentModel = value.image_model ?? (allowLegacyUnset ? null : DEFAULT_FLOW_IMAGE_MODEL)
  const caps = flowImageCapabilities(currentModel)
  const isLegacyModel = !!currentModel && !FLOW_IMAGE_MODEL_OPTIONS.some(option => option.value === currentModel)
  return <>
    <label>Model tạo ảnh (Flow)
      <select
        disabled={disabled}
        value={currentModel ?? ''}
        onChange={e => {
          const next = e.target.value as FlowImageModel | ''
          if (!next) {
            onChange({ image_model: null, image_thinking: null, image_resolution: null })
            return
          }
          onChange(normalizeFlowImageSelection(next, value.image_thinking, value.image_resolution))
        }}
      >
        {allowLegacyUnset && !currentModel && <option value="">Mặc định hệ thống (lô cũ)</option>}
        {isLegacyModel && currentModel && <option value={currentModel}>{LEGACY_FLOW_IMAGE_MODELS[currentModel]?.label ?? currentModel}</option>}
        {FLOW_IMAGE_MODEL_OPTIONS.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    </label>
    {currentModel && caps.thinking && <label>Mức tư duy
      <select
        disabled={disabled}
        value={value.image_thinking ?? DEFAULT_FLOW_IMAGE_THINKING}
        onChange={e => onChange(normalizeFlowImageSelection(currentModel, e.target.value as FlowImageThinking, value.image_resolution))}
      >
        {FLOW_IMAGE_THINKING_OPTIONS.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    </label>}
    {currentModel && caps.resolution2k && <label>Độ phân giải ảnh
      <select
        disabled={disabled}
        value={value.image_resolution ?? DEFAULT_FLOW_IMAGE_RESOLUTION}
        onChange={e => onChange(normalizeFlowImageSelection(currentModel, value.image_thinking, e.target.value as FlowImageResolution))}
      >
        {FLOW_IMAGE_RESOLUTION_OPTIONS.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    </label>}
  </>
}
