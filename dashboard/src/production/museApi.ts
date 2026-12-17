import { fetchAPI } from '../api/client'

/** One Muse account as the scheduler sees it (GET .../muse/scheduler). */
export interface MuseAccountView {
  id: string
  label: string | null
  usable: boolean
  reason: string | null
  /** Why the account is refused; only BLOCKED and COOLDOWN are cleared by "Mở khóa". */
  block_code: string | null
  /** Backend decides: quota and gateway-side blocks are not fixable from here. */
  can_unblock: boolean
  occupied: boolean
  open_tasks: number
  capacity: number | null
  cooldown_until: string | null
  limit_reset_known?: boolean | null
  last_assigned: string | null
  quota: { weekly_used_pct?: number; weekly_reset?: string; extra_used_pct?: number; extra_left?: string } | null
}
export interface MuseSchedulerState {
  batch_id: string
  image_engine?: 'FLOW' | 'MUSE'
  running: boolean
  max_workers: number | null
  max_attempts: number
  /** Auto Retry video of the Muse lane: independent from the PHASED lane. */
  retry_enabled: boolean
  retry_max_attempts: number
  retry_interval_seconds: number
  backoff_until: string | null
  started_at: string | null
  finished_at: string | null
  slots: number
  open: number
  counts: { waiting: number; retry_delayed: number; open: number; done: number; needs_operator: number; exhausted: number; unknown: number; no_image: number
    /** JSON-prompt products whose clips do not exist yet. */
    json_waiting?: number }
  avg_clip_seconds: number
  eta_seconds: number
  estimated_capacity: number | null
  gateway_ok: boolean
  warnings: string[]
  accounts: MuseAccountView[]
}
/** Gateway pool entry (GET /api/production/muse/accounts). */
export interface MusePoolAccount {
  id: string; label: string | null; enabled?: boolean; ok?: boolean; busy?: boolean; note?: string | null
  essential_ok?: boolean
  video_limit_kind?: string | null
  video_limit_until?: number | null
  video_limit_reset_known?: boolean
  video_scheduled_task?: boolean
  quota?: MuseAccountView['quota']
}
/** Local muse2api gateway process, as the Flow x Muse tab shows it. */
export interface MuseGatewayState {
  /** stopped | starting | running | foreign */
  state: string
  url: string
  pid: number | null
  detail: string
  running: boolean
  open_tasks?: number
  log_path: string
  log_tail?: string[]
}
export interface MuseTask {
  status: 'PENDING' | 'SUBMITTED' | 'UNKNOWN' | 'COMPLETED' | 'FAILED' | string
  gateway_status?: string | null; gateway_task_id?: string | null
  error_code?: string | null; error_message?: string | null
  scheduled_task?: boolean
  account?: { account_id: string; label: string | null; sent: boolean | null } | null
}

const batchPath = (batchId: string) => `/api/production/input-batches/${batchId}/muse`
const json = (body: unknown) => ({ method: 'POST', body: JSON.stringify(body) })

export const museAPI = {
  imageCapability: () => fetchAPI<{ enabled: boolean }>('/api/production/muse/image-capability'),
  pool: () => fetchAPI<MusePoolAccount[]>('/api/production/muse/accounts'),
  /** Local gateway process: read-only state, then explicit start/stop. */
  gateway: () => fetchAPI<MuseGatewayState>('/api/production/muse/gateway'),
  startGateway: () => fetchAPI<MuseGatewayState>('/api/production/muse/gateway/start', json({})),
  stopGateway: () => fetchAPI<MuseGatewayState>('/api/production/muse/gateway/stop', json({})),
  scheduler: (batchId: string) => fetchAPI<MuseSchedulerState>(`${batchPath(batchId)}/scheduler`),
  setAccounts: (batchId: string, accountIds: string[]) => fetchAPI<MuseSchedulerState>(`${batchPath(batchId)}/accounts`,
    { method: 'PUT', body: JSON.stringify({ account_ids: accountIds }) }),
  setLimits: (batchId: string, limits: { max_workers?: number | null; max_attempts?: number | null
    retry_enabled?: boolean; retry_max_attempts?: number; retry_interval_seconds?: number }) =>
    fetchAPI<MuseSchedulerState>(`${batchPath(batchId)}/limits`, { method: 'PUT', body: JSON.stringify(limits) }),
  refreshQuota: (batchId: string) => fetchAPI<{ results: Record<string, string>; state: MuseSchedulerState }>(
    `${batchPath(batchId)}/quota-refresh`, json({})),
  start: (batchId: string) => fetchAPI<{ tick: unknown; state: MuseSchedulerState }>(`${batchPath(batchId)}/start`, json({})),
  startSelected: (batchId: string, jobIds: string[]) => fetchAPI<unknown>(`${batchPath(batchId)}/start-selected`, json({ job_ids: jobIds })),
  pause: (batchId: string) => fetchAPI<MuseSchedulerState>(`${batchPath(batchId)}/pause`, json({})),
  unblock: (accountId: string) => fetchAPI<unknown>(`/api/production/muse/accounts/${encodeURIComponent(accountId)}/unblock`, json({})),
  regenerate: (batchId: string, jobId: string, clipId: string, prompt?: string) => {
    const trimmed = prompt?.trim()
    return fetchAPI<unknown>(`${batchPath(batchId)}/jobs/${jobId}/clips/${clipId}/regenerate`, json(trimmed ? { prompt: trimmed } : {}))
  },
  select: (batchId: string, jobId: string, clipId: string, assetId: string) =>
    fetchAPI<unknown>(`${batchPath(batchId)}/jobs/${jobId}/clips/${clipId}/select`, json({ asset_id: assetId })),
  reconcile: (batchId: string, jobId: string, clipId: string, note?: string) =>
    fetchAPI<unknown>(`${batchPath(batchId)}/jobs/${jobId}/clips/${clipId}/reconcile`,
      json({ confirm_no_video: true, ...(note?.trim() ? { note: note.trim() } : {}) })),
}

/** Accounts the gateway can run now: enabled and logged in. */
export function usableAccountIds(pool: MusePoolAccount[]) {
  return pool
    .filter(account => account.enabled !== false && account.ok !== false && account.essential_ok !== false)
    .map(account => account.id)
}

/** "Chọn tất cả" toggles between every usable account and none. */
export function toggleAllAccounts(selected: string[], pool: MusePoolAccount[]) {
  const usable = usableAccountIds(pool)
  const picked = new Set(selected)
  return usable.length && usable.every(id => picked.has(id)) ? [] : usable
}

export interface AccountSelectionSyncOptions<T> {
  save: (ids: string[]) => Promise<T>
  onDraft: (ids: string[] | null, saving: boolean) => void
  onSaved: (result: T, done?: string) => void
  onError: (cause: unknown) => void
  debounceMs?: number
}

export interface AccountFlushResult<T> {
  ok: boolean
  state?: T
  error?: unknown
}

/** Optimistic, serialized account-selection saver:
 * - Every tick updates UI immediately without blocking further ticks.
 * - Rapid ticks coalesce into one PUT after `debounceMs`.
 * - Select-all / clear-all send one immediate PUT.
 * - Newer clicks made while a PUT is in flight are flushed once it finishes
 *   and never overwritten by stale polling responses.
 * - `flush()` awaits all pending/debounced saves before actions like Start. */
export function createAccountSelectionSync<T>(opts: AccountSelectionSyncOptions<T>) {
  const debounceMs = opts.debounceMs ?? 200
  let rev = 0
  let timer: ReturnType<typeof setTimeout> | null = null
  let latest: { ids: string[]; rev: number; done?: string } | null = null
  let activeLoop: Promise<AccountFlushResult<T>> | null = null

  function clearTimer() {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  function startLoop(): Promise<AccountFlushResult<T>> {
    clearTimer()
    if (activeLoop) return activeLoop
    const loop = (async (): Promise<AccountFlushResult<T>> => {
      let lastOutcome: AccountFlushResult<T> = { ok: true }
      while (latest) {
        const next = latest
        latest = null
        try {
          const result = await opts.save(next.ids)
          lastOutcome = { ok: true, state: result }
          if (!latest && next.rev === rev) {
            opts.onSaved(result, next.done)
            opts.onDraft(null, false)
          }
        } catch (cause) {
          lastOutcome = { ok: false, error: cause }
          if (!latest && next.rev === rev) {
            opts.onDraft(null, false)
            opts.onError(cause)
          }
        }
      }
      return lastOutcome
    })().finally(() => {
      if (activeLoop === loop) activeLoop = null
    })
    activeLoop = loop
    return loop
  }

  async function flush(): Promise<AccountFlushResult<T>> {
    clearTimer()
    let outcome: AccountFlushResult<T> = { ok: true }
    while (activeLoop || latest) {
      outcome = await (activeLoop ?? startLoop())
    }
    return outcome
  }

  return {
    schedule(ids: string[], { immediate = false, done }: { immediate?: boolean; done?: string } = {}) {
      const clean = Array.from(new Set(ids))
      rev += 1
      latest = { ids: clean, rev, done }
      opts.onDraft(clean, true)
      clearTimer()
      if (immediate) {
        void startLoop()
      } else {
        timer = setTimeout(() => { timer = null; void startLoop() }, debounceMs)
      }
    },
    flush,
    isDirty() {
      return activeLoop !== null || timer !== null || latest !== null
    },
    dispose() {
      clearTimer()
      latest = null
      rev += 1
    },
  }
}

/** Auto-select may run only after the account pool really loaded: with the
 * gateway off there is no list, and marking the batch as done would leave it
 * with no accounts for good. */
export function shouldAutoSelect(poolLoaded: boolean, busy: boolean) {
  return poolLoaded && !busy
}

/** A batch with no saved accounts gets every usable account pre-selected,
 * once per batch (so a deliberate "bỏ chọn tất cả" sticks after a reload). */
export function autoSelectAccounts(state: Pick<MuseSchedulerState, 'accounts' | 'running'> | null,
  pool: MusePoolAccount[], alreadyDone: boolean) {
  if (!state || alreadyDone || state.running || state.accounts.length) return null
  const usable = usableAccountIds(pool)
  return usable.length ? usable : null
}

/** "2 phút 30 giây" style ETA; 0 = nothing left. */
export function etaLabel(seconds: number) {
  if (!seconds) return 'Không còn clip chờ'
  const minutes = Math.floor(seconds / 60), rest = seconds % 60
  return minutes ? `~${minutes} phút${rest ? ` ${rest} giây` : ''}` : `~${rest} giây`
}

/** Short quota text for an account chip. */
export function quotaLabel(quota: MuseAccountView['quota']) {
  if (!quota || quota.weekly_used_pct === undefined || quota.weekly_used_pct === null) return 'Chưa đọc quota'
  const extra = quota.extra_left ? ` · token: ${quota.extra_left.replace(/ left$/i, '')}` : ''
  return `Tuần ${quota.weekly_used_pct}%${quota.weekly_reset ? ` (reset ${quota.weekly_reset})` : ''}${extra}`
}

/** Vietnamese label for one Muse clip task state. */
export function museTaskLabel(task: MuseTask | null | undefined) {
  if (!task) return null
  const by = task.account?.label ? ` · ${task.account.label}` : ''
  switch (task.status) {
    case 'PENDING': return `Đang gửi${by}`
    case 'SUBMITTED': return `${task.gateway_status === 'processing' ? 'Muse đang tạo' : 'Đã xếp hàng'}${by}`
    case 'COMPLETED': return `Xong${by}`
    case 'UNKNOWN': return `Chưa rõ kết quả${by}`
    case 'FAILED':
      if (task.error_code === 'WEEKLY_VIDEO_LIMIT') return `Hết hạn mức video tuần${by}`
      return `Lỗi${task.error_code ? ` ${task.error_code}` : ''}${by}`
    default: return task.status
  }
}
