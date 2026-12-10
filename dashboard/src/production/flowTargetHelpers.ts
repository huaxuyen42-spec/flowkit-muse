import type { FlowTarget, RetargetState } from './types'

export const projectDisplayName = (name?: string) => {
  const clean = (name || '').replace(/^Google Flow\s*[–—-]\s*/i, '').trim()
  return !clean || /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(clean)
    ? 'Project chưa có tên' : clean
}

/** Preparation finished but at least one media row did not arrive (tab lost).
 * Only this state may reopen target selection while the switch still locks new
 * work: re-saving prepares media again and never queues a generation. */
export const preparedMediaFailure = (state?: RetargetState | null) =>
  !!state && state.status === 'PREPARED' &&
  state.media.some(item => item.status === 'UNKNOWN' || item.status === 'FAILED')

export const targetKey = (target: FlowTarget) => `tab:${target.connection_id}:${target.tab_id}:${target.account_path}:${target.project_id}`
export const targetLabel = (target?: FlowTarget | null) => target
  ? `${target.project_id} · ${target.selected_url ? 'Chưa xác minh account' : target.account_path + '/'} · tab ${target.tab_id} · phiên ${target.connection_id}`
  : 'Project đã lưu (không khóa tab)'
