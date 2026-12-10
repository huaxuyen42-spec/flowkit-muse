import { useEffect, useRef, useState } from 'react'
import { fetchAPI } from '../api/client'
import './phasedReview.css'

type Config = { batch_id: string; include_ref: boolean }

/** One per-batch switch: send the original product photo as video ingredient 2.
 * Read by the backend at dispatch, so changing it after "Tiếp tục tạo video" applies to the next send. */
export function IncludeRefToggle({ batchId }: { batchId: string }) {
  const [config, setConfig] = useState<Config | null>(null)
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  const saving = useRef(false)
  useEffect(() => {
    let alive = true
    fetchAPI<Config>(`/api/production/input-batches/${batchId}/phased/video-ingredient`)
      .then(value => { if (alive) setConfig(value) })
      .catch(() => { if (alive) setError('Chưa đọc được cấu hình ảnh gốc cho video.') })
    return () => { alive = false }
  }, [batchId])
  if (!config) return error ? <p role="alert" className="phased-hint">{error}</p> : null
  async function save(include_ref: boolean) {
    if (saving.current) return
    saving.current = true
    setBusy(true); setError('')
    try {
      setConfig(await fetchAPI<Config>(`/api/production/input-batches/${batchId}/phased/video-ingredient`, {
        method: 'PUT', body: JSON.stringify({ include_ref }),
      }))
    } catch (cause) {
      setError(`Chưa lưu được. ${cause instanceof Error ? cause.message : 'Vui lòng tải lại để kiểm tra.'}`)
    } finally { saving.current = false; setBusy(false) }
  }
  return <div className="phased-auto-retry" aria-busy={busy}>
    <label className="phased-retry-switch">Gửi kèm ảnh sản phẩm gốc khi tạo video
      <input className="phased-retry-toggle" type="checkbox" role="switch" aria-label="Gửi kèm ảnh sản phẩm gốc khi tạo video"
        checked={config.include_ref} disabled={busy} onChange={e => void save(e.target.checked)} />
      <span className="phased-retry-onoff" data-enabled={config.include_ref}>{config.include_ref ? 'ON' : 'OFF'}</span>
    </label>
    <small className="phased-hint">Ảnh 1 = ảnh đã duyệt, ảnh 2 = ảnh sản phẩm gốc. Áp dụng cho cả lô.</small>
    {error && <small role="alert" className="phased-error">{error}</small>}
  </div>
}
