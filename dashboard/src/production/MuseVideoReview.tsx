import { Play, Pause } from 'lucide-react'
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { fetchAPI } from '../api/client'
import { Button } from '../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../components/ui/dialog'
import { ClipPreview } from './ClipPreview'
import { clipRatio, previewReady } from './clipPreviewController'
import { chosenClipVersion, hybridFinalCount, hybridFinalHint } from './PhasedVideoReview'
import { autoSelectAccounts, createAccountSelectionSync, etaLabel, museAPI, museTaskLabel, quotaLabel, shouldAutoSelect, toggleAllAccounts, usableAccountIds, type MusePoolAccount, type MuseSchedulerState, type MuseTask } from './museApi'
import { MuseGatewayControl } from './MuseGatewayControl'
import './clipPreview.css'
import './phasedReview.css'
import './museReview.css'

type Version = { asset_id: string; version: number; status: string; url: string | null; prompt?: string | null }
type Clip = { clip_id: string; name: string; position: number; status: string; selected_asset_id: string | null
  block_reason: string | null; prompt?: string | null; muse?: MuseTask | null; versions: Version[] }
type Group = { job_id: string; name: string; position: number; source_url: string; ready: boolean; clips: Clip[]
  final_state?: string; video_engine?: string }
type Review = { groups: Group[]; eligible_count?: number }
const labels: Record<string, string> = { NOT_STARTED: 'Chờ tạo', GENERATING: 'Đang tạo', READY: 'Sẵn sàng', FAILED: 'Tạo lỗi',
  REGENERATING: 'Đang tạo lại', UNKNOWN: 'Chưa rõ kết quả' }

function message(cause: unknown, fallback: string) {
  return cause instanceof Error && cause.message ? cause.message : fallback
}

/** Tab 3 for Flow x Muse batches. The server owns scheduling and Auto Retry. */
export function MuseVideoReview({ batchId, orientation, active, onFinalizing }: {
  batchId: string; orientation: string; active: boolean; onFinalizing?: () => void
}) {
  const [review, setReview] = useState<Review>({ groups: [] })
  const [state, setState] = useState<MuseSchedulerState | null>(null)
  const [pool, setPool] = useState<MusePoolAccount[]>([])
  const [poolLoaded, setPoolLoaded] = useState(false)
  const [poolOff, setPoolOff] = useState(false)
  const [workers, setWorkers] = useState('')
  const [draftAccounts, setDraftAccounts] = useState<string[] | null>(null)
  const [savingAccounts, setSavingAccounts] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<ReactNode>(''), [notice, setNotice] = useState('')
  const [preview, setPreview] = useState(false)
  const [open, setOpen] = useState<{ job: string; clip: string; asset: string | null } | null>(null)
  const [editing, setEditing] = useState<{ job: string; clip: string } | null>(null)
  const [editPrompt, setEditPrompt] = useState('')
  const [reconciling, setReconciling] = useState<{ job: string; clip: string; name: string } | null>(null)
  const [reconcileNote, setReconcileNote] = useState('')
  const [retryCount, setRetryCount] = useState('3'), [retryGap, setRetryGap] = useState('30')
  const retrySeeded = useRef(false)
  const pending = useRef(false)
  const stateEpoch = useRef(0)
  const accountSync = useRef<ReturnType<typeof createAccountSelectionSync<MuseSchedulerState>> | null>(null)
  useEffect(() => {
    const sync = createAccountSelectionSync<MuseSchedulerState>({
      save: ids => museAPI.setAccounts(batchId, ids),
      onDraft: (ids, saving) => { setDraftAccounts(ids); setSavingAccounts(saving) },
      onSaved: (next, done) => { stateEpoch.current += 1; setState(next); if (done) setNotice(done) },
      onError: cause => setError(message(cause, 'Chưa lưu được tài khoản cho lô. Kiểm tra gateway Muse rồi thử lại.')),
    })
    accountSync.current = sync
    return () => { sync.dispose(); if (accountSync.current === sync) accountSync.current = null }
  }, [batchId])
  const base = `/api/production/input-batches/${batchId}/phased`

  const load = useCallback(async () => {
    const epoch = stateEpoch.current
    const [value, scheduler] = await Promise.all([
      fetchAPI<Review>(`${base}/videos`), museAPI.scheduler(batchId).catch(() => null)])
    setReview(value)
    if (scheduler && epoch === stateEpoch.current && !accountSync.current?.isDirty()) setState(scheduler)
  }, [base, batchId])
  useEffect(() => {
    let alive = true
    const tick = () => {
      if (alive && !pending.current) {
        void load().catch(() => alive && setError('Chưa đọc được trạng thái clip. Không tự gửi lại generation.'))
        void loadPool(() => alive)
      }
    }
    tick()
    const timer = window.setInterval(tick, active ? 5000 : 20000)
    return () => { alive = false; window.clearInterval(timer) }
  }, [load, active])
  /** Only a pool that really loaded counts: a stopped gateway must never mark
   * the batch as auto-selected, or the accounts would never be picked later. */
  function loadPool(alive: () => boolean = () => true) {
    return museAPI.pool().then(value => { if (alive()) { setPool(value); setPoolOff(false); setPoolLoaded(true) }; return value })
      .catch(() => { if (alive()) { setPool([]); setPoolOff(true); setPoolLoaded(false) }; return null })
  }
  const workersSeeded = useRef(false)
  useEffect(() => {
    if (state && !workersSeeded.current) { workersSeeded.current = true; setWorkers(state.max_workers ? String(state.max_workers) : '') }
  }, [state])
  useEffect(() => {
    if (state && !retrySeeded.current) {
      retrySeeded.current = true
      setRetryCount(String(state.retry_max_attempts)); setRetryGap(String(state.retry_interval_seconds))
    }
  }, [state])
  // A batch without accounts gets every usable account pre-selected, once per batch.
  const autoKey = `flowkit.production.muse.autoSelected.${batchId}`
  useEffect(() => {
    if (!shouldAutoSelect(poolLoaded, pending.current)) return
    if (accountSync.current?.isDirty()) return
    if (state?.image_engine === 'MUSE') return // Tab 1 owns the initial shared selection.
    let done = false
    try { done = localStorage.getItem(autoKey) === '1' } catch { /* blocked storage: auto-select may repeat */ }
    const ids = autoSelectAccounts(state, pool, done)
    if (!ids) return
    try { localStorage.setItem(autoKey, '1') } catch { /* ignore */ }
    void saveAccounts(ids, `Đã chọn sẵn ${ids.length} tài khoản dùng được.`)
  }, [state, pool, poolLoaded])  // eslint-disable-line react-hooks/exhaustive-deps

  async function run(label: string, work: () => Promise<unknown>, done?: string) {
    if (pending.current) return
    pending.current = true; setBusy(true); setError(''); setNotice('')
    try { await work(); if (done) setNotice(done); await load() }
    catch (cause) { setError(message(cause, `Chưa xác nhận được thao tác "${label}". Kiểm tra trạng thái; không tự gửi lại.`)) }
    finally { pending.current = false; setBusy(false) }
  }
  const saved = draftAccounts ?? (state?.accounts.map(a => a.id) ?? [])
  const savedSet = new Set(saved)
  const viewById = new Map(state?.accounts.map(a => [a.id, a]) ?? [])
  const waiting = state?.counts.waiting ?? 0
  const retryDelayed = state?.counts.retry_delayed ?? 0
  const queued = waiting + retryDelayed
  const retryEnabled = !!state?.retry_enabled
  const finalTotal = hybridFinalCount(review.groups, review.eligible_count || 0)
  const usable = usableAccountIds(pool)
  const allPicked = usable.length > 0 && usable.every(id => savedSet.has(id))

  /** Every tick updates UI immediately and saves via serialized debounced/bulk PUT:
   * rapid clicks coalesce into one request, while select-all sends one immediate PUT. */
  function saveAccounts(ids: string[], done?: string, immediate = true) {
    if (pending.current || state?.running) return
    stateEpoch.current += 1
    setError(''); setNotice('')
    accountSync.current?.schedule(ids, { immediate, done })
  }
  function toggle(id: string) {
    const next = savedSet.has(id) ? saved.filter(value => value !== id) : [...saved, id]
    void saveAccounts(next, undefined, false)
  }
  async function toggleAll() {
    if (pending.current || state?.running) return
    const latestPool = (await loadPool()) ?? pool
    const next = toggleAllAccounts(saved, latestPool)
    void saveAccounts(next, next.length ? `Đã chọn ${next.length} tài khoản dùng được.` : 'Đã bỏ chọn toàn bộ tài khoản.', true)
  }
  async function start() {
    if (pending.current) return
    let current = state
    if (accountSync.current?.isDirty()) {
      const flushed = await accountSync.current.flush()
      if (!flushed.ok) return
      if (flushed.state) current = flushed.state
    }
    if (!current?.accounts.length) {
      setError('Chọn ít nhất 1 tài khoản Muse cho lô trước khi chạy.')
      return
    }
    const usableCount = current.accounts.filter(a => a.usable).length
    const capNote = usableCount > (current.slots ?? 0) ? ` (tối đa ${current.slots ?? 0} đồng thời trên ${usableCount} tài khoản khả dụng)` : ''
    const warn = current.warnings.length ? `\n\nLưu ý: ${current.warnings.join(' ')}` : ''
    if (!window.confirm(`Chạy lô trên ${usableCount || current.slots || 0} tài khoản Muse${capNote}?\n${queued} clip đang chờ sẽ được tạo; mỗi video tiêu hao quota Muse.${warn}`)) return
    void run('Chạy lô', () => museAPI.start(batchId), 'Đã bật điều phối. Mỗi tài khoản rảnh nhận clip tiếp theo; trang tự cập nhật.')
  }
  function saveWorkers() {
    const value = workers.trim() === '' ? 0 : Math.max(0, Math.min(50, Math.trunc(Number(workers) || 0)))
    if ((state?.max_workers ?? 0) === value) return
    void run('Lưu giới hạn', () => museAPI.setLimits(batchId, { max_workers: value }),
      value ? `Tối đa ${value} video chạy cùng lúc.` : 'Không giới hạn thêm: mỗi tài khoản dùng được chạy 1 video (tối đa 50 task đồng thời/lô).')
  }
  function saveRetry() {
    const count = Number(retryCount), gap = Number(retryGap)
    if (!Number.isInteger(count) || count < 1) { setError('Nhập số lượt retry là số nguyên từ 1 trở lên.'); return }
    if (!Number.isInteger(gap) || gap < 5 || gap > 3600) {
      setError('Khoảng cách retry phải từ 5 đến 3600 giây.'); return
    }
    if (count === state?.retry_max_attempts && gap === state.retry_interval_seconds) return
    void run('Lưu Auto Retry video', () => museAPI.setLimits(batchId, {
      retry_max_attempts: count, retry_interval_seconds: gap,
    }), `Đã lưu ${count} lượt retry, cách ${gap} giây.`)
  }
  function toggleRetry(on: boolean) {
    void run('Đổi Auto Retry video', () => museAPI.setLimits(batchId, { retry_enabled: on }),
      on ? 'Đã bật Auto Retry video cho lô này.' : 'Đã tắt Auto Retry video.')
  }
  async function regenerate(g: Group, c: Clip, prompt?: string) {
    let ok = false
    await run('Tạo lại', async () => { await museAPI.regenerate(batchId, g.job_id, c.clip_id, prompt); ok = true },
      `Đã gửi ${c.name} cho một tài khoản Muse đang rảnh.`)
    return ok
  }
  function finalize() {
    void run('Ghép Final', async () => { await fetchAPI(`${base}/finalize`, { method: 'POST' }); onFinalizing?.() })
  }

  const group = review.groups.find(g => g.job_id === open?.job)
  const clip = group?.clips.find(c => c.clip_id === open?.clip)
  const version = clip && (clip.versions.find(v => v.asset_id === open?.asset) || chosenClipVersion(clip))

  return <section className="production-card phased-review muse-review">
    <div className="phased-toolbar phased-management-toolbar"><h2>Quản lý video · Muse</h2>
      <div className="production-actions">
        <Button variant={preview ? 'secondary' : 'outline'} aria-pressed={preview} onClick={() => setPreview(value => !value)}>
          {preview ? <Pause /> : <Play />}{preview ? 'Tắt xem trước' : 'Bật xem trước'}</Button>
        <Button disabled={busy || !finalTotal} onClick={finalize}>Ghép / thử lại Final cho {finalTotal} sản phẩm</Button>
      </div>
    </div>

    <div className="muse-scheduler" aria-live="polite">
      <div className="muse-scheduler-head">
        <strong>{state?.running ? 'Đang điều phối' : state?.finished_at ? 'Đã chạy xong' : 'Chưa chạy'}</strong>
        <span>{state ? `${state.open} đang tạo · ${state.counts.waiting} chờ · ${state.counts.done} xong` : 'Đang đọc…'}</span>
        {!!retryDelayed && <span>{retryDelayed} clip chờ đến lượt retry</span>}
        {state && <span>{(() => {
          const usableSelected = state.accounts.filter(a => a.usable).length
          return usableSelected > state.slots
            ? `${usableSelected} tài khoản khả dụng (tối đa ${state.slots} đồng thời)`
            : `${state.slots} tài khoản dùng được`
        })()} · {state.slots ? etaLabel(state.eta_seconds) : 'Chọn tài khoản để ước tính'}</span>}
        {state?.estimated_capacity !== null && state?.estimated_capacity !== undefined && <span>Quota ước tính còn ~{state.estimated_capacity} video</span>}
        <div className="production-actions">
          {state?.running
            ? <Button variant="outline" disabled={busy} onClick={() => void run('Tạm dừng', () => museAPI.pause(batchId), 'Đã tạm dừng: không gửi clip mới; clip đang tạo vẫn được theo dõi.')}>Tạm dừng</Button>
            : <Button disabled={busy || savingAccounts || !saved.length || !queued} onClick={start}>Chạy lô ({queued} clip)</Button>}
          <Button variant="outline" disabled={busy || !saved.length} onClick={() => void run('Đọc quota', () => museAPI.refreshQuota(batchId), 'Đã đọc quota các tài khoản đang rảnh.')}>Đọc quota</Button>
        </div>
      </div>
      {state?.warnings.map(text => <p key={text} className="production-warning">{text}</p>)}
      {!!state?.counts.unknown && !retryEnabled && <p className="production-warning">{state.counts.unknown} clip chưa rõ kết quả: kiểm tra trên muse.ai rồi bấm "Xác nhận không có video" ở clip đó.</p>}
      {!!state?.counts.needs_operator && !retryEnabled && <p className="production-warning">{state.counts.needs_operator} clip bị Muse từ chối nội dung: sửa prompt rồi tạo lại.</p>}
      {!!state?.counts.exhausted && retryEnabled && <p className="production-notice">{state.counts.exhausted} clip đã hết lượt Auto Retry.</p>}
      {!!state?.counts.no_image && <p className="production-notice">{state.counts.no_image} clip chờ ảnh đã chốt ở Quản lý ảnh.</p>}
      {!!state?.counts.json_waiting && <p className="production-notice">{state.counts.json_waiting} sản phẩm chờ nhập JSON video: ở tab Quản lý ảnh, xuất gói ảnh cho AI rồi áp dụng prompt.</p>}

      {state && <div className="phased-auto-retry" aria-busy={busy}>
        <label className="phased-retry-switch">Auto Retry video
          <input className="phased-retry-toggle" type="checkbox" role="switch" aria-label="Auto Retry video"
            checked={retryEnabled} disabled={busy || savingAccounts} onChange={e => toggleRetry(e.target.checked)} />
          <span className="phased-retry-onoff" data-enabled={retryEnabled}>{retryEnabled ? 'ON' : 'OFF'}</span>
        </label>
        <label>Số lượt retry<input type="number" min={1} value={retryCount} disabled={busy || savingAccounts}
          onChange={e => setRetryCount(e.target.value)} /></label>
        <label>Khoảng cách retry (giây)<input type="number" min={5} max={3600} value={retryGap} disabled={busy || savingAccounts}
          onChange={e => setRetryGap(e.target.value)} /></label>
        <Button type="button" variant="outline" disabled={busy || savingAccounts} onClick={saveRetry}>Lưu cấu hình retry</Button>
        <small className="phased-hint">Riêng cho lô Muse này. Lượt tạo đầu không tính vào số lượt retry.</small>
      </div>}

      <fieldset className="muse-accounts" disabled={busy || !!state?.running}>
        <div className="muse-accounts-head">
          <legend>Tài khoản dùng cho lô · {saved.length}/{pool.length}{savingAccounts ? ' · đang lưu…' : ''}{state?.running ? ' (tạm dừng để đổi)' : ''}</legend>
          <Button size="xs" variant="outline" type="button" disabled={!usable.length}
            onClick={() => void toggleAll()}>{allPicked ? 'Bỏ chọn tất cả' : `Chọn tất cả (${usable.length})`}</Button>
        </div>
        {poolOff && <div className="muse-gateway-off"><p>Muse đang tắt — bấm "Khởi động Muse".</p>
          <MuseGatewayControl canStop={false} onStarted={() => void loadPool()} /></div>}
        {!pool.length && !poolOff && <p>Chưa đọc được tài khoản từ gateway Muse.</p>}
        <ul>{pool.map(account => {
          const view = viewById.get(account.id)
          return <li key={account.id} className={view && !view.usable ? 'muse-account-off' : undefined}>
            <label className="production-check"><input type="checkbox" checked={savedSet.has(account.id)} onChange={() => toggle(account.id)} />
              <strong>{account.label || account.id}</strong></label>
            <small>{view ? (view.usable ? (view.occupied ? 'Đang tạo video' : 'Rảnh') : view.reason) : account.enabled === false ? 'Đang tắt trong gateway' : account.ok === false || account.essential_ok === false ? 'Lỗi đăng nhập' : 'Chưa chọn'}</small>
            <small>{quotaLabel(view?.quota ?? account.quota ?? null)}{view?.capacity != null ? ` · ~${view.capacity} video` : ''}</small>
            {view && !view.usable && view.cooldown_until && <small>{view.block_code === 'WEEKLY_VIDEO_LIMIT'
              ? `${view.limit_reset_known ? 'Mở lại lúc' : 'Kiểm tra lại sau'} ${new Date(view.cooldown_until).toLocaleString('vi-VN')}`
              : `Nghỉ đến ${new Date(view.cooldown_until).toLocaleString('vi-VN')}`}</small>}
            {view && view.can_unblock && <Button size="xs" variant="outline" type="button" onClick={() => void run('Mở khóa', () => museAPI.unblock(account.id), 'Đã đưa tài khoản trở lại vòng chạy.')}>Mở khóa</Button>}
          </li>
        })}</ul>
      </fieldset>
      <details className="muse-advanced">
        <summary>Nâng cao</summary>
        <label className="muse-workers">Tối đa video cùng lúc
          <input type="number" min={0} max={50} placeholder="Tất cả" value={workers} disabled={busy} onChange={e => setWorkers(e.target.value)}
            onBlur={saveWorkers} onKeyDown={e => { if (e.key === 'Enter') saveWorkers() }} /></label>
        <small>Để trống = mỗi tài khoản 1 video cùng lúc (tối đa 50 task đồng thời/lô). Nhập số nhỏ hơn để giảm tải máy hoặc tiêu quota chậm lại.</small>
      </details>
    </div>

    {notice && <p role="status">{notice}</p>}
    {error && <div role="alert" className="production-error">{error}</div>}
    {!finalTotal && !!review.groups.length && <p>{hybridFinalHint(review.groups).replace('Google Vids', 'Muse')}</p>}
    {!review.groups.length && <p>Chưa có clip.</p>}

    <div className="phased-grid phased-video-grid">{review.groups.flatMap(g => g.clips.map((c, index) => {
      const v = chosenClipVersion(c)
      const task = museTaskLabel(c.muse)
      return <article className={`phased-card${index === 0 ? ' phased-group-start' : ''}`} key={c.clip_id}>
        <small className="phased-product-label" title={g.name}>SP {String(g.position).padStart(2, '0')} · {g.final_state || (g.ready ? 'Đủ clip' : 'Chưa đủ clip')}</small>
        <button className="phased-thumb" style={{ aspectRatio: clipRatio(orientation) }} onClick={() => setOpen({ job: g.job_id, clip: c.clip_id, asset: v?.asset_id || null })} aria-label={`Xem ${c.name}`}>
          {v?.url ? <ClipPreview url={v.url} orientation={orientation} enabled={preview && active && !open && previewReady(v.status, v)} /> : <span>{labels[c.status] || c.status}</span>}
        </button>
        <strong>{c.name}{v && ` · v${v.version}`}</strong>
        <p>{labels[c.status] || c.status}</p>
        {task && <small className="muse-task">{task}</small>}
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          <Button size="xs" variant="outline" disabled={busy || !!c.block_reason} onClick={() => void regenerate(g, c)}>{c.versions.length ? 'Tạo lại' : 'Tạo ngay'}</Button>
          <Button size="xs" variant="outline" disabled={busy || !!c.block_reason} onClick={() => { setEditPrompt(chosenClipVersion(c)?.prompt || c.prompt || ''); setEditing({ job: g.job_id, clip: c.clip_id }) }}>Sửa prompt &amp; tạo lại</Button>
          {(c.status === 'UNKNOWN' || c.muse?.status === 'UNKNOWN') && <Button size="xs" variant="outline" disabled={busy} onClick={() => { setReconcileNote(''); setReconciling({ job: g.job_id, clip: c.clip_id, name: c.name }) }}>Xác nhận không có video</Button>}
        </div>
        {c.block_reason && <small className="phased-retry-state">{c.block_reason}</small>}
        {c.muse?.status === 'FAILED' && c.muse.error_message && <details><summary>Chi tiết lỗi</summary><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{c.muse.error_code}: {c.muse.error_message}</pre></details>}
        {c.muse?.status === 'UNKNOWN' && !retryEnabled && <small role="alert">Chưa rõ Muse đã tạo video chưa; không tự gửi lại để tránh tốn quota hai lần.</small>}
      </article>
    }))}</div>

    <Dialog open={!!open} onOpenChange={value => !value && setOpen(null)}>
      <DialogContent style={{ maxWidth: '1000px', width: '95vw' }}>
        <DialogTitle>{clip?.name}{version && ` · v${version.version}`}</DialogTitle>
        <DialogDescription>Ảnh nguồn đã chốt và clip Muse. Phiên bản đang dùng được lưu cho bước ghép Final.</DialogDescription>
        <div style={{ display: 'flex', gap: 16, alignItems: 'center' }}>
          {group && <img src={group.source_url} alt="Ảnh nguồn đã chốt" style={{ width: '25%', maxHeight: '60vh', objectFit: 'contain' }} />}
          {version?.url ? <video key={version.asset_id} src={version.url} controls playsInline preload="metadata" style={{ width: '70%', maxHeight: '60vh' }} /> : <p>Clip chưa sẵn sàng phát.</p>}
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>{clip?.versions.map(item => <Button key={item.asset_id} variant="outline" onClick={() => setOpen({ job: group!.job_id, clip: clip.clip_id, asset: item.asset_id })}>
          v{item.version}{clip.selected_asset_id === item.asset_id ? ' · Đang dùng' : ''}</Button>)}</div>
        <Button disabled={busy || version?.status !== 'READY' || clip?.selected_asset_id === version?.asset_id}
          onClick={() => group && clip && version && void run('Chọn phiên bản', () => museAPI.select(batchId, group.job_id, clip.clip_id, version.asset_id), `Đã dùng v${version.version} cho ${clip.name}.`)}>Dùng phiên bản này</Button>
      </DialogContent>
    </Dialog>

    <Dialog open={!!editing} onOpenChange={value => !value && setEditing(null)}>
      <DialogContent>
        <DialogTitle>Sửa prompt &amp; tạo lại</DialogTitle>
        <DialogDescription>Prompt mới chỉ áp dụng cho phiên bản sắp tạo; phiên bản cũ giữ nguyên.</DialogDescription>
        <label>Prompt video (lần tạo này)<textarea rows={5} value={editPrompt} onChange={e => setEditPrompt(e.target.value)} /></label>
        <div className="production-actions" style={{ justifyContent: 'flex-start' }}>
          <Button variant="outline" onClick={() => setEditing(null)}>Đóng</Button>
          <Button disabled={busy || !editPrompt.trim()} onClick={async () => {
            const g = review.groups.find(x => x.job_id === editing?.job), c = g?.clips.find(x => x.clip_id === editing?.clip)
            if (g && c && await regenerate(g, c, editPrompt)) setEditing(null)
          }}>Tạo lại với prompt mới</Button>
        </div>
        {error && <div role="alert">{error}</div>}
      </DialogContent>
    </Dialog>

    <Dialog open={!!reconciling} onOpenChange={value => !value && setReconciling(null)}>
      <DialogContent>
        <DialogTitle>Xác nhận {reconciling?.name} không có video</DialogTitle>
        <DialogDescription>Chỉ xác nhận khi bạn đã mở muse.ai và chắc chắn lần tạo này không ra video dùng được. Sau khi xác nhận, clip sẽ được tạo lại và tốn quota thêm một lần.</DialogDescription>
        <label>Ghi chú (không bắt buộc)<input value={reconcileNote} onChange={e => setReconcileNote(e.target.value)} placeholder="Ví dụ: đã kiểm tra thread, không có video" /></label>
        <div className="production-actions" style={{ justifyContent: 'flex-start' }}>
          <Button variant="outline" onClick={() => setReconciling(null)}>Hủy</Button>
          <Button disabled={busy} onClick={() => {
            const target = reconciling
            if (!target) return
            void run('Xác nhận', () => museAPI.reconcile(batchId, target.job, target.clip, reconcileNote), `${target.name} đã đóng; clip sẽ được chạy lại khi lô đang điều phối.`)
              .then(() => setReconciling(null))
          }}>Xác nhận không có video</Button>
        </div>
      </DialogContent>
    </Dialog>
  </section>
}
