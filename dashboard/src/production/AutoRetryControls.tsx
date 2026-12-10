import { useEffect, useRef, useState } from 'react'
import { fetchAPI } from '../api/client'
import { Button } from '../components/ui/button'
import type { PhasedAutoRetryConfig } from './types'
import './phasedReview.css'

/** Shared Auto Retry controls. Each management tab has its own ON/OFF switch;
 * retry count, interval and video abandon timeout are persisted per batch. */
export function AutoRetryControls({ batchId, scope, onConfig, onSaved }: {
  batchId: string; scope: 'image' | 'video'; onConfig?: (config: PhasedAutoRetryConfig) => void; onSaved?: () => void
}) {
  const [config, setConfig] = useState<PhasedAutoRetryConfig | null>(null)
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  const saving = useRef(false)
  useEffect(() => {
    let alive = true
    fetchAPI<PhasedAutoRetryConfig>(`/api/production/input-batches/${batchId}/phased/auto-retry`)
      .then(value => { if (alive) { setConfig(value); onConfig?.(value) } })
      .catch(() => { if (alive) setError('Chưa đọc được cấu hình Auto Retry.') })
    return () => { alive = false }
  }, [batchId]) // eslint-disable-line react-hooks/exhaustive-deps
  if (!config) return error ? <p role="alert" className="phased-hint">{error}</p> : null
  const switchKey = scope === 'image' ? 'image_enabled' : 'video_enabled'
  const abandonSettingValid = Number.isInteger(config.video_abandon_after_seconds)
    && config.video_abandon_after_seconds >= 60
  async function save(changes: Partial<Omit<PhasedAutoRetryConfig, 'batch_id'>>) {
    if (saving.current) return
    saving.current = true
    setBusy(true); setError('')
    try {
      // Send only the edited fields, never another tab's cached switch.
      const saved = await fetchAPI<PhasedAutoRetryConfig>(`/api/production/input-batches/${batchId}/phased/auto-retry`, {
        method: 'PUT',
        body: JSON.stringify(changes),
      })
      setConfig(saved); onConfig?.(saved); onSaved?.()
    } catch (cause) {
      setError(`Chưa xác nhận lưu cấu hình Auto Retry. ${cause instanceof Error ? cause.message : 'Vui lòng tải lại để kiểm tra trạng thái backend.'}`)
    } finally { saving.current = false; setBusy(false) }
  }
  return <div className="phased-auto-retry" aria-busy={busy}>
    <label className="phased-retry-switch">Auto Retry {scope === 'image' ? 'ảnh' : 'video'}
      <input className="phased-retry-toggle" type="checkbox" role="switch" aria-label={`Auto Retry ${scope === 'image' ? 'ảnh' : 'video'}`}
        checked={config[switchKey]} disabled={busy} onChange={e => void save({ [switchKey]: e.target.checked })} />
      <span className="phased-retry-onoff" data-enabled={config[switchKey]}>{config[switchKey] ? 'ON' : 'OFF'}</span>
    </label>
    <label>Số lần retry tối đa<input type="number" min={1} max={50} disabled={busy} value={config.max_attempts}
      onChange={e => setConfig({ ...config, max_attempts: Number(e.target.value) })} /></label>
    <label>Khoảng cách retry (giây)<input type="number" min={5} max={3600} disabled={busy} value={config.interval_seconds}
      onChange={e => setConfig({ ...config, interval_seconds: Number(e.target.value) })} /></label>
    {scope === 'video' && <>
      <label>Bỏ lượt sau (giây)<input type="number" min={60} step={1} disabled={busy}
        value={config.video_abandon_after_seconds}
        onChange={e => setConfig({ ...config, video_abandon_after_seconds: Number(e.target.value) })} /></label>
      <small className="phased-hint">Chưa thấy media ID: bỏ lượt sau {config.video_abandon_after_seconds} giây từ lúc gửi. Nếu đã thấy đúng hạn, chờ tối đa {Math.max(300, config.video_abandon_after_seconds)} giây.</small>
    </>}
    <Button type="button" variant="outline" disabled={busy || (scope === 'video' && !abandonSettingValid)}
      onClick={() => void save({ max_attempts: config.max_attempts, interval_seconds: config.interval_seconds,
        ...(scope === 'video' ? { video_abandon_after_seconds: config.video_abandon_after_seconds } : {}),
      })}>{busy ? 'Đang lưu…' : 'Lưu cấu hình retry'}</Button>
    <small className="phased-hint">Hai giá trị số dùng chung cho cả Quản lý ảnh và Quản lý video.</small>
    {error && <small role="alert" className="phased-error">{error}</small>}
  </div>
}
