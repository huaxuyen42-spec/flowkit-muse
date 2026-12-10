import { useEffect, useReducer, useState } from 'react'
import { Button } from '../components/ui/button'
import { apiFailure, friendlyError } from './autoBatchHelpers'
import { phasedAPI } from './api'
import type { PhasedPauseState } from './types'

export type PauseLane = 'image' | 'video'
type Entry = {
  state: PhasedPauseState | null; error: string; saving: boolean; revision: number
  loading: Promise<void> | null; listeners: Set<() => void>; stop?: () => void
}
// One cache and polling subscription per batch, not per hook consumer.
const entries = new Map<string, Entry>()
function entryFor(batchId: string) {
  if (!entries.has(batchId)) entries.set(batchId, {
    state: null, error: '', saving: false, revision: 0, loading: null, listeners: new Set(),
  })
  return entries.get(batchId)!
}
function publish(entry: Entry) { entry.listeners.forEach(listen => listen()) }
function confirm(entry: Entry, batchId: string, next: PhasedPauseState) {
  if (!next || next.batch_id !== batchId || typeof next.image_paused !== 'boolean'
    || typeof next.video_paused !== 'boolean'
    || (next.updated_at !== null && typeof next.updated_at !== 'string')) {
    throw new Error('Phản hồi trạng thái tạm dừng không hợp lệ.')
  }
  // Equal timestamps are valid: backend timestamps have second precision.
  // The request revision below fences pre-PUT GET responses, including ties.
  if (entry.state?.updated_at && (!next.updated_at || entry.state.updated_at > next.updated_at)) return
  entry.state = next; entry.error = ''; publish(entry)
}
function load(batchId: string, force = false): Promise<void> {
  if (!batchId) return Promise.resolve()
  const entry = entryFor(batchId)
  if (entry.loading && !force) return entry.loading
  const revision = ++entry.revision
  const request = (async () => {
    try {
      const next = await phasedAPI.pauseState(batchId)
      if (revision === entry.revision) confirm(entry, batchId, next)
    } catch {
      if (revision === entry.revision) {
        entry.error = 'Chưa đọc được trạng thái tạm dừng. Trạng thái đã lưu trên backend không thay đổi.'
        publish(entry)
      }
    }
  })()
  entry.loading = request
  void request.finally(() => { if (entry.loading === request) entry.loading = null })
  return request
}

export function usePhasedPauseState(batchId: string) {
  const entry = entryFor(batchId)
  const [, render] = useReducer(value => value + 1, 0)
  useEffect(() => {
    if (!batchId) return
    entry.listeners.add(render)
    if (entry.listeners.size === 1) {
      const refresh = () => { if (!entry.saving) void load(batchId) }
      const timer = window.setInterval(refresh, 10000)
      window.addEventListener('focus', refresh)
      entry.stop = () => { window.clearInterval(timer); window.removeEventListener('focus', refresh) }
      refresh()
    }
    render()
    return () => {
      entry.listeners.delete(render)
      if (!entry.listeners.size) { entry.stop?.(); entry.stop = undefined }
    }
  }, [batchId, entry])
  return {
    state: entry.state, error: entry.error, busy: entry.saving,
    imagePaused: !!entry.state?.image_paused, videoPaused: !!entry.state?.video_paused,
    load: () => load(batchId, true),
  }
}

export function PhasedPauseButton({ batchId, lane, disabled = false }: {
  batchId: string; lane: PauseLane; disabled?: boolean
}) {
  const pause = usePhasedPauseState(batchId)
  const [error, setError] = useState('')
  const image = lane === 'image'
  const paused = image ? pause.imagePaused : pause.videoPaused
  useEffect(() => { setError('') }, [batchId])
  async function toggle() {
    const entry = entryFor(batchId)
    if (!entry.state || disabled || entry.saving) return
    entry.saving = true; ++entry.revision; setError(''); publish(entry)
    try {
      const next = await phasedAPI.setPause(batchId,
        image ? { image_paused: !entry.state.image_paused } : { video_paused: !entry.state.video_paused })
      confirm(entry, batchId, next)
    } catch (cause) {
      const { status } = apiFailure(cause)
      await pause.load()
      setError(!status || status >= 500 || status === 408
        ? 'Chưa xác định được kết quả. Trạng thái đang được đọc lại từ backend; không gửi lặp ngay.'
        : friendlyError(cause))
    } finally { entry.saving = false; publish(entry) }
  }
  return <span className="phased-pause-btn" data-lane={lane}>
    <Button type="button" variant={paused ? 'default' : 'outline'}
      disabled={disabled || pause.busy || !pause.state} aria-pressed={paused}
      title="Chặn lượt gửi mới; request đã gửi vẫn được nhận kết quả."
      onClick={() => void toggle()}>
      {pause.busy ? 'Đang lưu…' : paused
        ? image ? 'Tiếp tục tạo ảnh' : 'Tiếp tục tạo video'
        : image ? 'Tạm dừng tạo ảnh' : 'Tạm dừng tạo video'}
    </Button>
    {pause.state && paused && <span role="status" className="phased-pause-badge">Đang tạm dừng</span>}
    {(error || pause.error) && <small role="alert" className="phased-pause-error">{error || pause.error}</small>}
  </span>
}
