import { createContext, useContext } from 'react'

export type UiMode = 'AUTO' | 'CUSTOM' | 'PHASED' | 'HYBRID' | 'MUSE'

export const ALL_UI_MODES: readonly UiMode[] = ['AUTO', 'CUSTOM', 'PHASED', 'HYBRID', 'MUSE']

export const MODE_ROUTE: Record<UiMode, string> = {
  AUTO: '/production/bulk/auto',
  CUSTOM: '/production/bulk/custom',
  PHASED: '/production/bulk/phased',
  HYBRID: '/production/bulk/hybrid',
  MUSE: '/production/bulk/muse',
}

export interface UiConfig {
  modes: UiMode[]
  museOnly: boolean
  loaded: boolean
}

export const DEFAULT_UI_CONFIG: UiConfig = {
  modes: [...ALL_UI_MODES],
  museOnly: false,
  loaded: false,
}

export interface RawUiConfig {
  modes?: unknown
  muse_only?: unknown
}

export function parseUiConfigStrict(raw: RawUiConfig | null | undefined): UiConfig | null {
  if (!raw || !Array.isArray(raw.modes)) return null
  const valid = new Set<string>(ALL_UI_MODES)
  const modes = Array.from(new Set(raw.modes.filter((item): item is UiMode => typeof item === 'string' && valid.has(item))))
  if (!modes.length) return null
  const museOnly = typeof raw.muse_only === 'boolean' ? raw.muse_only : (modes.length === 1 && modes[0] === 'MUSE')
  return { modes, museOnly, loaded: true }
}

export function parseUiConfig(raw: RawUiConfig | null | undefined, loaded = true): UiConfig {
  const parsed = parseUiConfigStrict(raw)
  if (parsed) return { ...parsed, loaded }
  return { modes: [...ALL_UI_MODES], museOnly: false, loaded }
}

export function createBatchHref(modes: readonly UiMode[]): string {
  return modes.length === 1 ? MODE_ROUTE[modes[0]] : '/production/bulk'
}

export const UiConfigContext = createContext<UiConfig>(DEFAULT_UI_CONFIG)

export function useUiConfig(): UiConfig {
  return useContext(UiConfigContext)
}
