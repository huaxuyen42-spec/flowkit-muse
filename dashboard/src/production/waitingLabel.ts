/* Maps the backend's persisted WAITING_CONNECTION error markers
   (agent/db/production_workflow.py) to distinct operator states, so an
   uncertain remote outcome is never mislabelled as a connection problem. */
export type WaitingKind = 'UNKNOWN' | 'VERIFYING' | 'CONNECTION'

const OUTCOME_UNKNOWN = 'Outcome unclear'
const VERIFYING = 'Verifying the existing'

export function waitingKind(error: string | null | undefined): WaitingKind {
  if (error?.startsWith(OUTCOME_UNKNOWN)) return 'UNKNOWN'
  if (error?.startsWith(VERIFYING)) return 'VERIFYING'
  return 'CONNECTION'
}

export function waitingLabel(error: string | null | undefined): string {
  const kind = waitingKind(error)
  if (kind === 'UNKNOWN') return 'Cần xác minh tác vụ trước khi thử lại'
  if (kind === 'VERIFYING') return 'Đang xác minh kết quả trước đó'
  return 'Chờ kết nối'
}
