import { useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react'
import type { Ref } from 'react'
import { Button } from '../components/ui/button'
import { vidsAPI } from './api'
import type { VidsAccountsResult, VidsProfile } from './types'
import {
  accountStatusLabel, actualLine, backupCandidates,
  identityLabel, quotaLabel, requestedLine, switchLine, accountConfigError,
} from './vidsAccountHelpers'
import './vidsAccounts.css'

const taskStatus: Record<string, string> = {
  PENDING: 'Chờ gửi', SUBMITTED: 'Đã gửi', UNKNOWN: 'Chưa rõ kết quả', COMPLETED: 'Hoàn tất', FAILED: 'Lỗi',
}

/** Issue #8 step 2 — account configuration of ONE Hybrid batch.
 * It persists a primary account, the auto-switch toggle and ordered
 * backups; saving never submits a clip, creates a task or starts the scheduler.
 * Identity comes only from the LAB's verified Google email. */
export interface VidsAccountsHandle { saveForBatch: (batchId: string) => Promise<void> }

export function VidsAccountsPanel({ batchId, compact = false, embedded = false, initialPrimary = '', disabled = false, onPrimaryChange, onSaved, ref }: {
  batchId?: string; compact?: boolean; embedded?: boolean; initialPrimary?: string; disabled?: boolean
  onPrimaryChange?: (profileId: string) => void; onSaved?: (profileId: string) => void; ref?: Ref<VidsAccountsHandle>
}) {
  const [data, setData] = useState<VidsAccountsResult | null>(null)
  const [primary, setPrimary] = useState(initialPrimary)
  const [auto, setAuto] = useState(false)
  const [backups, setBackups] = useState<string[]>([])
  const [picker, setPicker] = useState('')
  const [error, setError] = useState(''), [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [draftLab, setDraftLab] = useState<VidsAccountsResult['lab'] | null>(null)
  // A background refresh must never overwrite edits the operator is making.
  const dirtyRef = useRef(false)
  const savingRef = useRef(false)
  const loadVersion = useRef(0)
  const load = useCallback(async (syncForm = true) => {
    if (!batchId || savingRef.current) return
    const version = ++loadVersion.current
    try {
      const value = await vidsAPI.accounts(batchId)
      if (version !== loadVersion.current) return
      setData(value)
      if (syncForm && !dirtyRef.current) {
        setPrimary(value.profile_id || ''); setAuto(value.auto_switch)
        onPrimaryChange?.(value.profile_id || '')
        setBackups(value.backups.map(backup => backup.profile_id))
      }
      setError('')
    } catch (cause) {
      if (version !== loadVersion.current) return
      setError(cause instanceof Error ? cause.message : 'Chưa đọc được cấu hình tài khoản của lô.')
    }
  // onPrimaryChange only mirrors the authoritative account into the batch draft.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [batchId])
  useEffect(() => {
    const version = loadVersion
    void load(!dirtyRef.current)
    return () => { version.current++ }
  }, [load])
  useEffect(() => { if (!batchId && !dirtyRef.current) setPrimary(initialPrimary) }, [batchId, initialPrimary])
  useEffect(() => {
    if (batchId) return
    let current = true
    vidsAPI.profiles().then(value => {
      if (current) setDraftLab({ ...value, management_url: value.management_url || '' })
    }).catch(() => { if (current) setError('Chưa đọc được tài khoản LAB; chưa lưu được Auto Switch.') })
    return () => { current = false }
  }, [batchId])
  const savedBackups = data?.backups.map(backup => backup.profile_id) || []
  // The switch service may leave ON with an empty backup list after promoting
  // the last backup; that exact stored state stays saveable.
  const emptyBackupOn = !!data && data.auto_switch && savedBackups.length === 0
  const dirty = data ? (primary !== (data.profile_id || '') || auto !== data.auto_switch
    || backups.join('\n') !== savedBackups.join('\n')) : auto || backups.length > 0 || primary !== initialPrimary
  // While auto-switch is ON the service keeps acting after the page load, so
  // the short status is refreshed silently (form edits are never clobbered).
  useEffect(() => {
    if (!batchId || !data?.auto_switch) return
    const timer = setInterval(() => { void load(!dirtyRef.current) }, 15000)
    return () => clearInterval(timer)
  }, [batchId, data?.auto_switch, load])
  const lab = data?.lab || draftLab
  const profiles = lab?.profiles || []
  const candidates = backupCandidates(profiles, primary, backups)
  const knownPrimary = profiles.some(profile => profile.id === primary)
  const optionLabel = (profile: VidsProfile) =>
    `${profile.name} · ${identityLabel(profile)} · ${accountStatusLabel(profile)} · ${quotaLabel(profile)}`
  const change = (apply: () => void) => { dirtyRef.current = true; apply(); setNotice('') }
  const move = (index: number, direction: number) => {
    const target = index + direction
    if (target < 0 || target >= backups.length) return
    const next = [...backups]; [next[index], next[target]] = [next[target], next[index]]
    change(() => setBackups(next))
  }
  async function saveForBatch(id: string) {
    if (!id || savingRef.current || (!data && !draftLab) || (batchId && !data && !dirtyRef.current))
      throw new Error('Chưa đọc xong cấu hình tài khoản; chưa gửi API accounts.')
    const validation = accountConfigError(profiles, primary, auto, backups, emptyBackupOn)
    if (validation) { setError(validation); throw new Error(validation) }
    savingRef.current = true; loadVersion.current++
    setBusy(true); setError(''); setNotice('')
    try {
      const value = await vidsAPI.saveAccounts(id, { profile_id: primary, auto_switch: auto, backup_profile_ids: backups })
      setData(value); setPrimary(value.profile_id || primary); setAuto(value.auto_switch)
      setBackups(value.backups.map(backup => backup.profile_id)); setPicker('')
      dirtyRef.current = false
      setNotice('Đã lưu cấu hình tài khoản cho lô này. Thao tác này không tạo task hay gửi generation nào.')
      onSaved?.(value.profile_id || primary)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Chưa lưu được cấu hình tài khoản.')
      throw cause
    } finally { savingRef.current = false; setBusy(false) }
  }
  useImperativeHandle(ref, () => ({ saveForBatch }))
  const locked = disabled || busy || (batchId ? !data : !draftLab)
  const profileOf = (id: string) => profiles.find(profile => profile.id === id)
  return <section className={`${embedded ? '' : 'production-card '}vids-accounts${compact ? ' vids-accounts-compact' : ''}`} aria-labelledby={`vids-accounts-${batchId || 'draft'}`}>
    <div className="production-heading">
      <h2 id={`vids-accounts-${batchId || 'draft'}`}>Tài khoản Google Vids</h2>
      {!embedded && <span className="auto-batch-badge">{lab?.available ? 'LAB kết nối' : 'LAB offline'}</span>}
    </div>
    {data && !data.lab.available && <p role="alert" className="production-error">
      Không đọc được danh sách tài khoản trên LAB: {data.lab.error}
    </p>}
    <div className="vids-accounts-row">
      <label className="vids-accounts-primary">Tài khoản
        <select disabled={locked} value={primary} onChange={event => change(() => { setPrimary(event.target.value); onPrimaryChange?.(event.target.value) })}>
          <option value="">Chọn tài khoản Google Vids...</option>
          {profiles.map(profile => <option key={profile.id} value={profile.id}>{optionLabel(profile)}</option>)}
          {primary && !knownPrimary && <option value={primary}>Đã lưu: {primary} (LAB không khả dụng)</option>}
        </select>
      </label>
      {batchId && !data && !dirtyRef.current ? <p role="status">Đang đọc Auto Switch đã lưu…</p> : <label className="vids-switch">
        <input type="checkbox" role="switch" checked={auto} disabled={locked}
          onChange={event => change(() => setAuto(event.target.checked))} />
        <span className="vids-switch-track" aria-hidden="true"><span className="vids-switch-thumb" /></span>
        <span className="vids-switch-text">Tự đổi khi hết quota <strong className={auto ? 'on' : undefined}>{auto ? 'Bật' : 'Tắt'}</strong></span>
      </label>}
      {lab?.management_url && <a className="vids-accounts-manage" href={lab.management_url} target="_blank" rel="noreferrer">Quản lý tài khoản</a>}
      {batchId && <Button type="button" disabled={locked} onClick={() => { void saveForBatch(batchId).catch(() => {}) }}>{busy ? 'Đang lưu…' : 'Lưu'}</Button>}
    </div>
    {!batchId && <p role="status">Cấu hình tài khoản là bản nháp; chỉ gửi API accounts sau khi lưu kế hoạch thành công.</p>}
    {switchLine(data?.switch) && <p className={`vids-accounts-switch state-${(data?.switch.state || 'none').toLowerCase()}`} role="status">
      {switchLine(data?.switch)}
    </p>}
    {!auto && backups.length > 0 && <p className="vids-accounts-hint">
      Đã lưu {backups.length} tài khoản dự phòng; bật công tắc để xem và sửa.
    </p>}
    {auto && <div className="vids-accounts-backups">
      <h3>Tài khoản dự phòng · theo thứ tự ưu tiên</h3>
      {backups.length === 0 && <p className="production-notice" role="status">
        Không còn tài khoản dự phòng. Lô vẫn chạy trên tài khoản chính; nếu tài khoản chính hết quota trước khi gửi,
        hệ thống sẽ dừng thay vì chọn lại chính nó.
      </p>}
      <ol>{backups.map((id, index) => <li key={id}>
        <span><strong>{index + 1}. {profileOf(id)?.name || id}</strong>
          <small>{profileOf(id) ? identityLabel(profileOf(id)) : 'Không có trên LAB'}</small></span>
        <span className="vids-accounts-actions">
           <Button type="button" size="xs" variant="outline" disabled={locked || index === 0} onClick={() => move(index, -1)} aria-label={`Đưa ${id} lên`}>Lên</Button>
           <Button type="button" size="xs" variant="outline" disabled={locked || index === backups.length - 1} onClick={() => move(index, 1)} aria-label={`Đưa ${id} xuống`}>Xuống</Button>
           <Button type="button" size="xs" variant="outline" disabled={locked} onClick={() => change(() => setBackups(backups.filter(value => value !== id)))}>Bỏ</Button>
        </span>
      </li>)}</ol>
      <div className="vids-accounts-add">
         <select value={picker} disabled={locked || !candidates.length} onChange={event => setPicker(event.target.value)} aria-label="Chọn tài khoản dự phòng">
          <option value="">{candidates.length ? 'Chọn tài khoản dự phòng...' : 'Không còn tài khoản đã xác minh phù hợp'}</option>
          {candidates.map(profile => <option key={profile.id} value={profile.id}>{profile.name} · {identityLabel(profile)}</option>)}
        </select>
         <Button type="button" size="sm" variant="outline" disabled={locked || !picker || backups.length >= 10}
          onClick={() => change(() => { setBackups([...backups, picker]); setPicker('') })}>Thêm dự phòng</Button>
      </div>
    </div>}
    {error && <p role="alert" className="production-error">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {dirty && !busy && <p className="vids-accounts-dirty" role="status">Có thay đổi chưa lưu.</p>}
    <details className="vids-accounts-history">
      <summary>Lịch sử tài khoản{data?.attempts.length ? ` (${data.attempts.length})` : ''}</summary>
      {!data?.attempts.length ? <p className="production-notice">Lô chưa có attempt Google Vids nào.</p> : <div className="vids-accounts-table-wrap">
        <table className="vids-accounts-table">
          <thead><tr><th>Sản phẩm / clip</th><th>Yêu cầu</th><th>Thực tế</th><th>Trạng thái task</th></tr></thead>
          <tbody>{data.attempts.map(attempt => <tr key={attempt.attempt_id}>
            <td>{attempt.job_name || attempt.job_id}{attempt.clip_position ? ` · Clip ${attempt.clip_position}` : ''}</td>
            <td>{requestedLine(attempt)}{attempt.requested_identity ? null : <small> · chưa lưu danh tính tại thời điểm gửi</small>}</td>
            <td>{actualLine(attempt)}</td>
            <td>{taskStatus[attempt.task_status] || attempt.task_status}{attempt.lab_status ? ` · ${attempt.lab_status}` : ''}</td>
          </tr>)}</tbody>
        </table>
      </div>}
    </details>
  </section>
}
