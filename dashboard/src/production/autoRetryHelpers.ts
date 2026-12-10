/** Auto Retry display helpers, shared by both management tabs. */

/** Retry-state wording for one item. Empty when Auto Retry never ran for it. */
export function autoRetryLabel(count: number, max: number, state: 'ACTIVE' | 'SUCCESS' | 'EXHAUSTED' | null): string {
  if (!count || !state) return ''
  if (state === 'SUCCESS') return 'Đã thành công'
  if (state === 'EXHAUSTED') return 'Hết lượt retry'
  return `Đang thử lại ${count}/${max}`
}

/** Derive one item's retry state: success when the item is ready, exhausted at
 * the configured maximum, otherwise a round is in flight / waiting. */
export function autoRetryState(ready: boolean, count: number, max: number): 'ACTIVE' | 'SUCCESS' | 'EXHAUSTED' | null {
  if (!count) return null
  if (ready) return 'SUCCESS'
  return count >= max ? 'EXHAUSTED' : 'ACTIVE'
}
