import { useEffect, useState } from 'react'
import { vidsAspectRatio, vidsAPI } from './api'
import type { ReactNode } from 'react'
import type { AutoBatchDraft, VidsDuration, VidsModel, VidsProfile, VidsProfilesResult } from './types'

/** Tab-1 Google Vids configuration (Hybrid V1). Reads the LAB profile list through the
 * agent's read-only proxy; FlowKit never stores cookies/tokens and never sends generation.
 * When the LAB is offline the saved configuration stays selectable and the error is shown —
 * no automatic account switch, no hard failure of the whole batch.
 * The aspect ratio is NOT chosen here: one common selection (Khung hình, Thông tin chung)
 * drives the Flow image, the Vids clip and the Final alike. */
export function HybridVidsSection({ draft, disabled, accounts, onChange, refreshKey = 0 }: {
  draft: AutoBatchDraft; disabled: boolean; accounts: ReactNode; onChange: (patch: Partial<AutoBatchDraft>) => void; refreshKey?: number
}) {
  const [profiles, setProfiles] = useState<VidsProfile[]>([])
  const [available, setAvailable] = useState<boolean | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let current = true
    vidsAPI.profiles().then((result: VidsProfilesResult) => {
      if (!current) return
      setAvailable(result.available)
      setProfiles(result.profiles || [])
      setError(result.available ? '' : result.error || 'Google Vids LAB không khả dụng.')
    }).catch(() => { if (current) { setAvailable(false); setError('Google Vids LAB không kết nối được. Cấu hình đã lưu vẫn được giữ.') } })
    return () => { current = false }
  }, [refreshKey])
  return <section className="production-card hybrid-vids-config">
    <div className="production-heading"><h2><span className="auto-batch-step">2</span> Google Vids (tạo clip)</h2><span className="auto-batch-badge">{available === false ? 'LAB offline' : available ? 'LAB kết nối' : 'Đang kiểm tra LAB…'}</span></div>
    <p>Clip sẽ được tạo bằng Google Vids từ ảnh đã chốt. Chọn đúng một tài khoản thực thi; số clip và prompt A–E quản lý như Phased ở phần trên.</p>
    {accounts}
    <div className="production-grid">
      <label>Video Model<select disabled={disabled} value={draft.vids_model ?? 'OMNI_1080P'} onChange={e => onChange({ vids_model: e.target.value as VidsModel })}>
        <option value="OMNI_1080P">Omni 1080p</option>
        <option value="OMNI_720P">Omni 720p</option>
      </select></label>
      <label>Thời lượng clip<select disabled={disabled} value={draft.vids_duration_sec ?? 8} onChange={e => onChange({ vids_duration_sec: Number(e.target.value) as VidsDuration })}>
        <option value={8}>8 giây</option>
        <option value={10}>10 giây</option>
      </select></label>
    </div>
    <p className="production-notice">Khung hình video dùng chung một lựa chọn với ảnh Flow và video cuối: <strong>{vidsAspectRatio(draft.orientation) === '9:16' ? 'Dọc · 9:16' : 'Ngang · 16:9'}</strong> (đổi ở mục Khung hình phía trên).</p>
    {error && available === false && <p role="alert" className="production-error">{error}</p>}
    {available && <p className="production-notice">Có {profiles.length} tài khoản từ Google Vids LAB. FlowKit không lưu cookie/token; mọi thao tác chạy qua LAB và chỉ đọc danh sách tài khoản.</p>}
  </section>
}
