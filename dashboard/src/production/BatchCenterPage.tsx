import { useEffect, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { fetchAPI } from '../api/client'
import { batchHref, batchKindLabel, batchStates, cloneHref, readBatchView, saveBatchView, selectionKey, visibleKindOptions } from './batchCenterHelpers'
import type { BatchGroup, BatchSummary, BatchView } from './batchCenterHelpers'
import { BatchDeletePreview } from './BatchDeletePreview'
import { createBatchHref, useUiConfig } from './uiConfigContext'
import './production.css'
import './batchCenter.css'

const date = (value: string) => new Date(value).toLocaleString('vi-VN')
const cloneConfirm = () => window.confirm('Mở bản nháp mới từ cấu hình này? Nội dung nháp chưa lưu trong cùng chế độ sẽ được thay thế. Lô gốc giữ nguyên; cần chọn lại Project và upload ảnh Ref/KOL. Chưa tạo media.')

export function BatchCenterPage() {
  const { modes, museOnly } = useUiConfig()
  const [view, setView] = useState<BatchView>(readBatchView)
  function changeView(value: BatchView) { setView(value); saveBatchView(value) }
  const [query, setQuery] = useSearchParams()
  const search = query.get('q') || '', status = query.get('status') || '', kind = query.get('kind') || '', sort = query.get('sort') || 'updated'
  const effectiveKind = museOnly ? 'MUSE' : kind
  const kindOptions = visibleKindOptions(modes)
  const page = Math.max(0, Math.floor(Number(query.get('page')) || 0)), limit = 20
  const [data, setData] = useState<{ items: BatchSummary[]; total: number } | null>(null)
  const [error, setError] = useState(''), [loading, setLoading] = useState(true), [refresh, setRefresh] = useState(0)
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [preview, setPreview] = useState<BatchSummary[] | null>(null)
  useEffect(() => {
    let current = true
    let request = 0
    const params = new URLSearchParams({ search, status, kind: effectiveKind, sort, limit: String(limit), offset: String(page * limit) })
    const load = async () => {
      const attempt = ++request
      try {
        const value = await fetchAPI<{ items: BatchSummary[]; total: number }>(`/api/production/batch-center?${params}`)
        if (current && attempt === request) { setData(value); setError('') }
      } catch (cause) {
        if (current && attempt === request) {
          const status = cause instanceof Error ? /^API (\d{3}):/.exec(cause.message)?.[1] : undefined
          setData(null); setSelected(new Set())
          setError(status ? `Không tải được danh sách lô (HTTP ${status}). Hãy làm mới.` : 'Không kết nối được Agent để tải danh sách lô. Hãy kiểm tra kết nối rồi làm mới.')
        }
      } finally { if (current && attempt === request) setLoading(false) }
    }
    setLoading(true); void load()
    const timer = setInterval(() => { if (!document.hidden) void load() }, 10000)
    return () => { current = false; clearInterval(timer) }
  }, [search, status, effectiveKind, sort, page, refresh])
  // Keep selection honest: only retain currently visible, still-existing
  // batches. Changing filter/search/page never silently keeps hidden
  // selections, and refresh drops batches that disappeared. Selection lives in
  // React state only — never persisted across reloads or browser sessions.
  useEffect(() => {
    if (!data) return
    const visible = new Set(data.items.map(selectionKey))
    setSelected(previous => {
      const next = new Set([...previous].filter(key => visible.has(key)))
      return next.size === previous.size ? previous : next
    })
  }, [data])
  function toggle(batch: BatchSummary) {
    const key = selectionKey(batch)
    setSelected(previous => {
      const next = new Set(previous)
      if (next.has(key)) next.delete(key); else next.add(key)
      return next
    })
  }
  const selectedBatches = data ? data.items.filter(batch => selected.has(selectionKey(batch))) : []
  function filter(key: string, value: string) {
    setQuery(old => { const next = new URLSearchParams(old); value ? next.set(key, value) : next.delete(key); next.delete('page'); return next })
  }
  return <main className={`production batch-center batch-view-${view}`}>
    <header className="production-heading"><div><h1>Trung tâm quản lý lô</h1><p>Lô sản xuất → Job → Ảnh → Clip → Video hoàn thành</p></div><div className="production-actions"><Button asChild><Link to={createBatchHref(modes)}>Tạo lô mới</Link></Button><Button asChild variant="outline"><Link to="/production/completed">Video hoàn thành</Link></Button></div></header>
    <section className="production-card batch-filters" aria-label="Tìm và lọc lô">
      <label>Tìm lô<input type="search" value={search} placeholder="Tên hoặc mã lô" onChange={e => filter('q', e.target.value)} /></label>
      <label>Trạng thái<select value={status} onChange={e => filter('status', e.target.value)}><option value="">Tất cả trạng thái</option>{Object.entries(batchStates).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      {kindOptions.length > 0 && <label>Loại<select value={kind} onChange={e => filter('kind', e.target.value)}><option value="">Tất cả loại</option>{kindOptions.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>}
      <label>Sắp xếp<select value={sort} onChange={e => filter('sort', e.target.value)}><option value="updated">Cập nhật gần nhất</option><option value="created">Tạo gần nhất</option><option value="name">Tên A–Z</option></select></label>
      <Button variant="outline" onClick={() => setRefresh(n => n + 1)}>Làm mới</Button>
      <div className="batch-view-toggle" role="group" aria-label="Kiểu hiển thị lô">
        <Button variant={view === 'list' ? 'default' : 'outline'} aria-pressed={view === 'list'} onClick={() => changeView('list')}>Danh sách</Button>
        <Button variant={view === 'cards' ? 'default' : 'outline'} aria-pressed={view === 'cards'} onClick={() => changeView('cards')}>Thẻ</Button>
      </div>
    </section>
    <p className="batch-help">Mở hoặc tiếp tục chỉ khôi phục màn hình của lô, không tự chạy sản xuất.{!museOnly && ' Job chưa có nhóm được giữ trong mục “Job độc lập / legacy”.'}</p>
    {error && <p role="alert" className="production-error">{error}</p>}
    <div aria-busy={loading}>{loading ? <p>Đang tải lô…</p> : data && <>
      <p role="status">{data.total} lô / mục · Trang {page + 1}</p>
      {data.items.length > 0 && <div className="batch-action-bar" role="region" aria-label="Thao tác lô đã chọn">
        <span className="batch-action-count">Đã chọn {selectedBatches.length} lô</span>
        <span className="batch-action-spacer" />
        <Button variant="outline" disabled={selectedBatches.length === data.items.length} onClick={() => setSelected(new Set(data.items.map(selectionKey)))}>Chọn tất cả</Button>
        <Button variant="outline" disabled={!selectedBatches.length} onClick={() => setSelected(new Set())}>Bỏ chọn</Button>
        <Button disabled={!selectedBatches.length} onClick={() => setPreview(selectedBatches)}>Xóa lô đã chọn</Button>
      </div>}
      {!data.items.length && <section className="production-card"><h2>Không có lô phù hợp</h2><p>Thử đổi bộ lọc hoặc tạo lô mới.</p></section>}
      <div className="batch-cards">{data.items.map(batch => <article className="production-card batch-card" key={`${batch.kind}:${batch.id}`}>
        <div className="production-heading"><div className="batch-head-left"><label className="batch-select" onClick={e => e.stopPropagation()}><input type="checkbox" checked={selected.has(selectionKey(batch))} onChange={() => toggle(batch)} aria-label={`Chọn lô ${batch.name}`} /></label><div><span className="batch-kind">{batchKindLabel(batch)}</span><h2><Link to={batchHref(batch)}>{batch.name}</Link></h2></div></div><span className={`batch-state state-${batch.status}`}>{batchStates[batch.status]}</span></div>
        <p className="batch-dates">Tạo {date(batch.created_at)} · Cập nhật {date(batch.updated_at)}</p>
        <div className="batch-progress"><span><strong>{batch.jobs_total}</strong> Job{batch.jobs_saved < batch.jobs_total && ` · ${batch.jobs_saved} đã lưu`}</span><span>Ảnh <strong>{batch.images_completed}/{batch.jobs_total}</strong></span><span>Clip <strong>{batch.clips_completed}/{batch.clips_total}</strong></span><span>Final MP4 <strong>{batch.finals_completed}/{batch.jobs_total}</strong></span></div>
        {batch.note && <p className="production-notice">{batch.note}</p>}
        <div className="production-actions"><Button asChild><Link to={batchHref(batch)}>{batch.status === 'COMPLETED' ? 'Xem kết quả' : batch.status === 'DRAFT' ? 'Mở cấu hình' : 'Tiếp tục xem lô'}</Link></Button>{batch.can_clone && <Button asChild variant="outline"><Link to={cloneHref(batch)} onClick={e => { if (!cloneConfirm()) e.preventDefault() }}>Tạo lô từ cấu hình này</Link></Button>}</div>
      </article>)}</div>
      <nav className="production-actions" aria-label="Phân trang"><Button variant="outline" disabled={!page} onClick={() => setQuery(old => { const q = new URLSearchParams(old); q.set('page', String(page - 1)); return q })}>Trang trước</Button><Button variant="outline" disabled={(page + 1) * limit >= data.total} onClick={() => setQuery(old => { const q = new URLSearchParams(old); q.set('page', String(page + 1)); return q })}>Trang sau</Button></nav>
    </>}</div>
    {preview && <BatchDeletePreview batches={preview} onClose={() => setPreview(null)}
      onDeleted={() => { setData(null); setSelected(new Set()); setRefresh(n => n + 1) }} />}
  </main>
}

/** Custom receipts have no shared input plan. Keep membership exact and reuse
 * the existing per-Job editor/player instead of inventing a second review UI. */
export function BatchGroupPage() {
  const { kind, id } = useParams()
  const [group, setGroup] = useState<BatchGroup | null>(null), [error, setError] = useState('')
  useEffect(() => {
    let current = true
    const load = () => fetchAPI<BatchGroup>(`/api/production/batch-center/${kind}/${id}`).then(value => { if (current) { setGroup(value); setError('') } }).catch(() => { if (current) setError('Không mở được nhóm. Hãy quay về danh sách và tải lại.') })
    setGroup(null); void load(); const timer = setInterval(() => { if (!document.hidden) void load() }, 10000)
    return () => { current = false; clearInterval(timer) }
  }, [kind, id])
  return <main className="production"><Link to="/production">← Trung tâm quản lý lô</Link>{error && <p role="alert">{error}</p>}{group && <>
    <h1>{group.summary.name}</h1><p>{batchKindLabel(group.summary)} · {batchStates[group.summary.status]}</p>
    <p>Nhóm này lưu cấu hình riêng từng Job. Mở chi tiết để xem Ref/KOL, ảnh, clip và Final MP4; chỉnh sửa theo các điều kiện hiện có.</p>
    {group.summary.can_clone ? <Button asChild variant="outline"><Link to={cloneHref(group.summary)} onClick={e => { if (!cloneConfirm()) e.preventDefault() }}>Tạo lô từ cấu hình này</Link></Button> : <p>Chưa hỗ trợ sao chép nhóm có chế độ/model khác nhau hoặc hơn 100 Job. Các Job gốc vẫn xem được.</p>}
    {group.jobs.map(job => <article className="production-card" key={job.id}><h2>{job.name}</h2><p>{job.status} · {job.current_stage}</p>{job.error && <p className="production-notice">{job.error}</p>}<Button asChild><Link to={`/production/${job.id}`}>Mở chi tiết Job</Link></Button></article>)}
  </>}</main>
}
