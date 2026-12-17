import { useEffect, useRef, useState } from 'react'
import { createAccountSelectionSync, museAPI, quotaLabel, type MusePoolAccount, type MuseSchedulerState } from './museApi'
import { MuseGatewayControl } from './MuseGatewayControl'
import type { AutoBatchDraft, MuseDuration } from './types'

const DURATIONS: MuseDuration[] = [5, 6, 8, 10]

/** Tab 1, Flow x Muse: clip settings + a read-only view of the Muse account pool.
 * Which accounts a batch uses is chosen in Quản lý video, once the jobs exist.
 * The gateway itself is a button, never a side effect of starting FlowKit. */
export function MuseConfigSection({ draft, disabled, onChange, imageBatchId, active }: {
  draft: AutoBatchDraft; disabled: boolean; onChange: (patch: Partial<AutoBatchDraft>) => void
  imageBatchId?: string; active?: boolean
}) {
  const [pool, setPool] = useState<MusePoolAccount[] | null>(null)
  const [poolError, setPoolError] = useState('')
  const [gatewayOn, setGatewayOn] = useState<boolean | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [draftSelected, setDraftSelected] = useState<string[] | null>(null)
  const [saving, setSaving] = useState(false)
  const [selectionError, setSelectionError] = useState('')
  const syncRef = useRef<ReturnType<typeof createAccountSelectionSync<MuseSchedulerState>> | null>(null)
  useEffect(() => {
    if (!imageBatchId) { syncRef.current?.dispose(); syncRef.current = null; return }
    const sync = createAccountSelectionSync<MuseSchedulerState>({
      save: ids => museAPI.setAccounts(imageBatchId, ids),
      onDraft: (ids, isSaving) => { setDraftSelected(ids); setSaving(isSaving) },
      onSaved: value => setSelected(value.accounts.map(account => account.id)),
      onError: () => setSelectionError('Không lưu được tài khoản của lô.'),
    })
    syncRef.current = sync
    return () => { sync.dispose(); if (syncRef.current === sync) syncRef.current = null }
  }, [imageBatchId])
  useEffect(() => {
    let alive = true
    if (imageBatchId && active) void museAPI.scheduler(imageBatchId).then(value => {
      if (alive && !syncRef.current?.isDirty()) setSelected(value.accounts.map(account => account.id))
    }).catch(() => { if (alive) setSelectionError('Không đọc được tài khoản đã chọn.') })
    return () => { alive = false }
  }, [imageBatchId, active])
  const effectiveSelected = draftSelected ?? selected
  const selectedSet = new Set(effectiveSelected)
  function changeAccount(id: string) {
    if (!imageBatchId) return
    setSelectionError('')
    const next = selectedSet.has(id) ? effectiveSelected.filter(x => x !== id) : [...effectiveSelected, id]
    syncRef.current?.schedule(next, { immediate: false })
  }
  const loadPool = () => museAPI.pool().then(value => { setPool(value); setPoolError('') })
    .catch(() => { setPool(null); setPoolError('muse-off') })
  useEffect(() => {
    let alive = true
    museAPI.gateway().then(value => { if (alive) setGatewayOn(value.running) }).catch(() => { if (alive) setGatewayOn(false) })
    museAPI.pool().then(value => { if (alive) { setPool(value); setPoolError('') } })
      .catch(() => { if (alive) { setPool(null); setPoolError('muse-off') } })
    return () => { alive = false }
  }, [])
  const ready = pool?.filter(a => a.enabled !== false && a.ok !== false && a.essential_ok !== false).length ?? 0
  const off = gatewayOn === false || poolError === 'muse-off'
  return <section className="production-card muse-config">
    <h2><span className="auto-batch-step">2</span> Video bằng Muse</h2>
    <p>{draft.image_engine === 'MUSE' ? 'Ảnh dùng Muse. Tài khoản được chọn dùng chung với Quản lý video.' : 'Ảnh tạo bằng Google Flow. Video Muse dùng ảnh đã chốt.'}</p>
    <div className="production-grid">
      <label>Thời lượng clip<select disabled={disabled} value={draft.muse_duration_sec ?? 8}
        onChange={e => onChange({ muse_duration_sec: Number(e.target.value) as MuseDuration })}>
        {DURATIONS.map(value => <option key={value} value={value}>{value} giây</option>)}
      </select><small>Muse quyết định thời lượng thực tế; bản thử 8 giây cho ra đúng 8,0 giây.</small></label>
    </div>
    <p className="muse-hint">Khung hình clip theo khung hình của lô ({draft.orientation === 'HORIZONTAL' ? '16:9' : '9:16'}).
      {draft.image_engine === 'MUSE' ? ' Tạo job nháp rồi chọn tài khoản tại đây.' : ' Sau khi tạo job nháp, tài khoản dùng được sẽ được chọn sẵn ở tab Quản lý video.'}</p>
    <MuseGatewayControl onStarted={() => { setGatewayOn(true); void loadPool() }} />
    <div className="muse-pool" aria-live="polite">
      <h3>Tài khoản Muse trong gateway {pool ? `· ${ready}/${pool.length} dùng được` : ''}{saving ? ' · đang lưu…' : ''}</h3>
      {off && <p>Muse đang tắt — bấm "Khởi động Muse" để đọc danh sách tài khoản.</p>}
      {pool && !pool.length && !off && <p>Gateway chưa có tài khoản nào. Nhập cookie ở trang quản trị muse2api.</p>}
      {selectionError && <p role="alert">{selectionError}</p>}
      {pool && !!pool.length && <ul>{pool.map(account => <li key={account.id}>
        {imageBatchId ? <label><input type="checkbox" checked={selectedSet.has(account.id)}
          disabled={account.enabled === false || account.ok === false || account.essential_ok === false} onChange={() => changeAccount(account.id)} /> {account.label || account.id}</label>
          : <strong>{account.label || account.id}</strong>}
        <span>{account.enabled === false ? 'Đang tắt' : account.essential_ok === false ? 'Chưa đăng nhập' : account.ok === false ? 'Lỗi đăng nhập' : account.busy ? 'Đang chạy' : 'Sẵn sàng'}</span>
        <small>{quotaLabel(account.quota ?? null)}</small>
      </li>)}</ul>}
    </div>
  </section>
}
