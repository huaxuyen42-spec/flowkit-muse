import { FinalDownloadButton } from './FinalDownloadButton'
import { targetLabel } from './flowTargetHelpers'
import type { FlowTarget } from './types'
import { FlowProjectSelect } from './FlowProjectSelect'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { fetchAPI } from '../api/client'
import { productionAPI, assetURL, defaultClips, addClip, removeClip, moveClip, saveDraft, uploadMessage, jobCreateBody, modelChange, pickVideoModel, videoModelName, DEFAULT_VIDEO_MODEL, UNRECORDED_MODEL_LABEL, VIDEO_MODEL_OPTIONS, VIDEO_MODEL_QUALITY_PLACEHOLDER, INGREDIENTS_MODELS, INGREDIENTS_VEO_LITE_LOW_8S_MODEL } from './api'
import type { ProductionJob, ProductionStatus, ProductionAsset, ProductionBatch, ProjectOption, MaterialOption, ProductionInputBatch } from './types'
import './production.css'
import './productionManagement.css'
import { CleanupPreview } from './CleanupPreview'
import './autoBatch.css'
import { JobManagement } from './JobManagement'
import { ProductionBulkControls } from './ProductionBulkControls'
import { attachFilePreview } from './filePreview'
import { BatchDeliveryIntake, JobDeliveryPanel } from './DeliveryIntake'
import { waitingKind, waitingLabel } from './waitingLabel'

const labels: Record<ProductionStatus, string> = { DRAFT: 'Nháp', PREPARING: 'Đang chuẩn bị', GENERATING_IMAGE: 'Đang tạo ảnh', GENERATING_CLIPS: 'Đang tạo video', FINALIZING: 'Đang hoàn thiện', COMPLETED: 'Hoàn tất', FAILED: 'Lỗi', WAITING_CONNECTION: 'Chờ kết nối' }
const itemLabels = { PENDING: 'Đang chờ', PROCESSING: 'Đang xử lý', COMPLETED: 'Hoàn tất', FAILED: 'Lỗi' }

function usePolling<T>(load: () => Promise<T>, interval = 3000) {
  const [data, setData] = useState<T | null>(null), [error, setError] = useState(false), [version, setVersion] = useState(0)
  useEffect(() => {
    let active = true, timer: ReturnType<typeof setTimeout>
    async function poll() {
      try { const value = await load(); if (active) { setData(value); setError(false) } }
      catch { if (active) setError(true) }
      if (active) timer = setTimeout(poll, interval)
    }
    void poll()
    return () => { active = false; clearTimeout(timer) }
  }, [load, version, interval])
  return { data, error, refresh: () => setVersion(v => v + 1) }
}

function Connection() {
  const load = useCallback(() => fetchAPI<{ extension_connected: boolean; ws?: { flow_url_supported?: boolean } }>('/health'), [])
  const { data, error } = usePolling(load)
  return <div className="production-connection" role="status">
    <span>Agent: {error ? 'Chưa kết nối' : data ? 'Đã kết nối' : 'Đang kiểm tra…'}</span>
    <span>Google Flow: {!error && data?.extension_connected && data.ws?.flow_url_supported !== false ? 'Sẵn sàng ✓' : 'Cần mở project trong Chrome'}</span>
  </div>
}

export function ProductionStatusMessage({ job }: { job: ProductionJob }) {
  if (job.status === 'WAITING_CONNECTION') {
    const kind = waitingKind(job.error)
    if (kind === 'VERIFYING') return <div role="status" className="production-notice">FlowKit đang xác minh kết quả render đã gửi trước đó trên Google Flow. Không có render mới nào được tạo; tiến trình sẽ tự tiếp tục khi có kết quả.</div>
    if (kind === 'UNKNOWN') return <div role="status" className="production-notice">Kết quả lần gửi trước chưa xác minh được. Hệ thống giữ nguyên trạng thái và sẽ không tự tạo lại nhằm tránh tạo trùng. Hãy đối chiếu project Google Flow, rồi xem Chi tiết kỹ thuật.</div>
    return <div role="status" className="production-notice">FlowKit đang chờ kết nối Google Flow. Hãy mở đúng project Google Flow trong Chrome và giữ tab đó mở. Nếu kết quả lần gửi trước chưa rõ, xem Chi tiết kỹ thuật; hệ thống sẽ không tự tạo lại.</div>
  }
  if (job.status !== 'FAILED') return null
  if (job.error?.includes('PUBLIC_ERROR_UNUSUAL_ACTIVITY')) return <div role="alert" className="production-notice">Google Flow đã từ chối yêu cầu vì phát hiện hoạt động bất thường. Hệ thống sẽ không tự gửi lại. Hãy đăng nhập lại Google Flow; nếu vẫn bị chặn, xoá cookie của google.com và labs.google theo hướng dẫn khắc phục sự cố rồi đăng nhập lại. Khi Flow hoạt động bình thường, bấm “Tạo bản tương tự” để chạy lại bằng một job mới.</div>
  const message = job.current_stage === 'PREPARING' ? (job.can_retry_reference ? 'Chưa đọc được ảnh mẫu trên máy. Bấm Tiếp tục để thử lại trên cùng video; chưa gửi ảnh sang Google Flow.' : 'Chưa tải được ảnh mẫu lên Google Flow. Ảnh của bạn vẫn được giữ lại.')
    : job.current_stage === 'GENERATING_IMAGE' ? 'Tạo ảnh chưa thành công. Các dữ liệu đã có vẫn được giữ lại.'
    : job.current_stage === 'GENERATING_CLIPS' ? 'Có clip tạo chưa thành công. Các clip đã hoàn tất vẫn được giữ lại.'
    : job.clips.some(c => c.output_video?.download_status === 'FAILED') ? 'Chưa tải được một clip về máy. Bấm Tiếp tục để chỉ tải phần còn thiếu.'
    : 'Chưa ghép được video cuối. Bấm Tiếp tục để thử lại; không tạo lại ảnh hay clip.'
  return <div role="alert" className="production-notice">{message}</div>
}

function Shell({ children }: { children: React.ReactNode }) {
  return <div className="production"><Connection />{children}</div>
}

const batchRunnable = (job: ProductionJob) => !job.archived_at && (job.status === 'DRAFT' || job.status === 'WAITING_CONNECTION' || (job.status === 'FAILED' && (job.current_stage === 'FINALIZING' || job.can_retry_reference)))

type ListBatch = Pick<ProductionInputBatch, 'id' | 'name' | 'items'>
const runningStatuses: ProductionStatus[] = ['PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'FINALIZING', 'WAITING_CONNECTION']
const jobName = (job: ProductionJob) => job.name || 'Video chưa đặt tên'
const createdTime = (value: string) => value && !Number.isNaN(Date.parse(value)) ? new Date(value).toLocaleString('vi-VN') : 'Chưa ghi nhận'

export function ProductionListView({ jobs, selected = new Set<string>(), onToggle, view = 'list', batches = [], eligibleIds, onManaged, cleanupMode = false }: {
  jobs: ProductionJob[]; selected?: Set<string>; onToggle?: (id: string) => void; view?: 'list' | 'cards'; batches?: ListBatch[]; eligibleIds?: string[] | null; cleanupMode?: boolean; onManaged?: (message: string, deleted: boolean) => void
}) {
  return <div className={`management-jobs management-${view}`} aria-label={view === 'list' ? 'Danh sách video' : 'Thẻ video'}>
    {jobs.map(job => {
      const parents = batches.filter(batch => batch.items.some(item => item.job_id === job.id))
      const clipsDone = job.clips.filter(c => c.status === 'COMPLETED').length
      const eligible = cleanupMode || (eligibleIds === undefined ? batchRunnable(job) : !!eligibleIds?.includes(job.id))
      const reason = eligibleIds === null ? 'Chưa xác minh được điều kiện chạy' : job.archived_at ? 'Job đã lưu trữ' : job.status === 'COMPLETED' ? 'Job đã hoàn tất' : job.status === 'FAILED' ? 'Chưa đủ điều kiện tiếp tục an toàn' : 'Agent chưa cho phép chạy job này; job có thể đang xử lý'
      return <article className="management-job" key={job.id}>
        <label className="production-check"><input type="checkbox" aria-label={`${cleanupMode ? 'Chọn dọn' : 'Chọn'} ${jobName(job)}`} checked={selected.has(job.id)} disabled={!eligible && !selected.has(job.id)} aria-describedby={!eligible ? `eligibility-${job.id}` : undefined} onChange={() => onToggle?.(job.id)} /><span className="sr-only">{cleanupMode ? 'Chọn để xem trước dung lượng' : 'Chọn chạy'}</span></label>
        <div className="management-job-title"><Link to={`/production/${job.id}`}><h2>{jobName(job)}</h2></Link>
          <div className="management-parent">{parents.length ? parents.map(batch => <Link key={batch.id} to={`/production/bulk/auto?plan=${batch.id}`}>Lô: {batch.name || 'Chưa đặt tên'}</Link>) : <span>Chưa có thông tin lô</span>}</div>
          {job.error && <small className="production-warning">Cần kiểm tra — mở chi tiết</small>}{!eligible && <small id={`eligibility-${job.id}`} className="management-eligibility-reason">{reason}</small>}
        </div>
        <div><span className="management-status" data-status={job.status}>{job.status === 'WAITING_CONNECTION' ? waitingLabel(job.error) : labels[job.status]}</span>{job.archived_at && <small className="management-archived">Đã lưu trữ</small>}</div>
        <dl className="management-progress">
          <div><dt>Ảnh</dt><dd>{job.generated_image ? itemLabels[job.generated_image.status] : 'Chưa tạo'}</dd></div>
          <div><dt>Clip</dt><dd>{clipsDone}/{job.clips.length} hoàn tất</dd></div>
          <div><dt>Video cuối</dt><dd>{job.final_video ? itemLabels[job.final_video.status] : 'Chưa có'}</dd></div>
        </dl>
        <time className="management-time" dateTime={job.created_at || undefined}>{createdTime(job.created_at)}</time>
        <div className="management-job-actions"><Link className="management-open" aria-label={`Mở ${jobName(job)}`} to={`/production/${job.id}`}>Chi tiết →</Link><JobManagement job={job} onChanged={onManaged} /></div>
      </article>
    })}
  </div>
}

export function ProductionListPage() {
  const navigate = useNavigate()
  const [status, setStatus] = useState(''), [search, setSearch] = useState(''), [selected, setSelected] = useState<Set<string>>(new Set())
  const [cleanupMode, setCleanupMode] = useState(false)
  const [cleanupSelected, setCleanupSelected] = useState<Set<string>>(new Set())
  const [selectedRecords, setSelectedRecords] = useState<Record<string, ProductionJob>>({})
  const [batchId, setBatchId] = useState(''), [managementNotice, setManagementNotice] = useState('')
  const [view, setView] = useState<'list' | 'cards'>(() => { try { return sessionStorage.getItem('production.management.view') === 'cards' ? 'cards' : 'list' } catch { return 'list' } })
  const load = useCallback(() => productionAPI.list(status, search), [status, search])
  const { data, error, refresh } = usePolling(load)
  // Existing input-batch API supplies explicit job links. Never infer ownership from names.
  const loadBatches = useCallback(() => fetchAPI<ListBatch[]>('/api/production/input-batches?limit=100'), [])
  const batchState = usePolling(loadBatches, 30000)
  const loadEligible = useCallback(async () => {
    const value = await productionAPI.eligible()
    if (!Array.isArray(value.job_ids) || value.count !== value.job_ids.length || new Set(value.job_ids).size !== value.count) throw new Error('Invalid eligibility')
    return value
  }, [])
  const eligibilityState = usePolling(loadEligible)
  const eligibility = eligibilityState.error ? null : eligibilityState.data
  const parent = batchState.data?.find(batch => batch.id === batchId)
  const shown = (data || []).filter(job => !batchId || !!parent?.items.some(item => item.job_id === job.id))
  const visible = shown.filter(job => eligibility?.job_ids.includes(job.id))
  const hiddenCount = [...selected].filter(id => !shown.some(job => job.id === id)).length
  const selectedEligible = eligibility ? [...selected].filter(id => eligibility.job_ids.includes(id)).length : null
  function selectVisible() { setSelected(new Set(visible.map(job => job.id))); setSelectedRecords(Object.fromEntries(visible.map(job => [job.id, job]))) }
  const toggle = (id: string) => {
    const job = shown.find(job => job.id === id)
    if (job) setSelectedRecords(value => ({ ...value, [id]: job }))
    setSelected(value => { const next = new Set(value); if (next.has(id)) next.delete(id); else next.add(id); return next })
  }
  function changeView(value: 'list' | 'cards') { setView(value); try { sessionStorage.setItem('production.management.view', value) } catch { /* Browsing also works without storage. */ } }
  const stats = [['Tổng job', shown.length], ['Nháp', shown.filter(j => j.status === 'DRAFT').length], ['Đang chạy', shown.filter(j => runningStatuses.includes(j.status)).length], ['Hoàn tất', shown.filter(j => j.status === 'COMPLETED').length], ['Lỗi', shown.filter(j => j.status === 'FAILED').length]]
  return <div className="production production-management">
    <header className="management-header"><div><span className="management-eyebrow">PRODUCTION STUDIO</span><h1>Sản xuất video</h1><p>Theo dõi tiến độ, tìm video và quản lý các lô sản xuất.</p></div>
      <div className="production-actions"><Button asChild size="lg"><Link to="/production/bulk">Tạo video hàng loạt</Link></Button><Button asChild variant="outline" size="lg"><Link to="/production/new">Tạo video mới</Link></Button></div>
    </header>
    <div className="management-navigation"><nav aria-label="Quản lý sản xuất"><Link to="/production/completed">Video hoàn thành</Link><Link to="/production/batches">Các đợt chạy</Link><Link to="/production/deliveries">Thư viện giao hàng</Link><Link to="/production/presets">Presets</Link><Link to="/production/storage">Storage &amp; Cleanup</Link></nav><Connection /></div>
    <div className="production-actions" role="group" aria-label="Chế độ chọn job"><Button variant={!cleanupMode ? 'default' : 'outline'} aria-pressed={!cleanupMode} onClick={() => setCleanupMode(false)}>Chọn chạy</Button><Button variant={cleanupMode ? 'default' : 'outline'} aria-pressed={cleanupMode} onClick={() => { if (!cleanupMode) setCleanupSelected(new Set()); setCleanupMode(true) }}>Xóa &amp; Dọn dẹp</Button></div>
    <section aria-label="Thống kê kết quả đã tải"><div className="management-metrics">{stats.map(([name, count]) => <div key={name}><span>{name}</span><strong>{data ? count : '—'}</strong></div>)}</div>
      <p className="management-scope">Thống kê theo bộ lọc: {shown.length} / {data?.length || 0} job đã tải. API tải tối đa 100 job mỗi lần, không phải tổng toàn bộ hệ thống.{error && ' Dữ liệu có thể chưa cập nhật.'} Đang chạy bao gồm job chờ kết nối.</p>
    </section>
    <section className="management-toolbar" aria-label="Tìm và lọc video">
      <label className="management-search">Tìm video<input type="search" aria-label="Tìm video" placeholder="Tên video hoặc mô tả ảnh…" value={search} onChange={e => setSearch(e.target.value)} /></label>
      <label>Trạng thái<select aria-label="Trạng thái" value={status} onChange={e => setStatus(e.target.value)}>{[['','Tất cả'],['DRAFT','Nháp'],['RUNNING','Đang chạy'],['COMPLETED','Hoàn tất'],['FAILED','Lỗi'],['ARCHIVED','Đã lưu trữ']].map(([value, text]) => <option key={value} value={value}>{text}</option>)}</select></label>
      <label>Lô Auto Batch<select aria-label="Lô Auto Batch" value={batchId} onChange={e => setBatchId(e.target.value)}><option value="">Tất cả lô / video riêng</option>{(batchState.data || []).map(batch => <option key={batch.id} value={batch.id}>{batch.name || 'Lô chưa đặt tên'}</option>)}</select></label>
      <div className="management-view" role="group" aria-label="Kiểu hiển thị"><Button variant={view === 'list' ? 'default' : 'outline'} aria-pressed={view === 'list'} onClick={() => changeView('list')}>Danh sách</Button><Button variant={view === 'cards' ? 'default' : 'outline'} aria-pressed={view === 'cards'} onClick={() => changeView('cards')}>Thẻ</Button></div>
      <Button variant="outline" onClick={() => { refresh(); batchState.refresh(); eligibilityState.refresh() }}>Làm mới</Button>
      {!cleanupMode && <div className="management-selection"><span>Đã chọn {selected.size} · {hiddenCount} đang ẩn bởi bộ lọc</span><Button variant="ghost" disabled={!eligibility} onClick={selectVisible}>Chọn tất cả đang hiển thị</Button><Button variant="ghost" onClick={() => setSelected(new Set())}>Bỏ chọn</Button><small className="management-selection-info">{selectedEligible === null ? 'Chưa xác minh được điều kiện chạy; bấm Làm mới.' : `Trong lựa chọn: ${selectedEligible} đủ điều kiện · ${selected.size - selectedEligible} không đủ điều kiện. Đang hiển thị: ${visible.length} đủ điều kiện · ${shown.length - visible.length} không đủ điều kiện.`} Chọn tất cả đang hiển thị sẽ thay thế lựa chọn bằng các job đủ điều kiện trên màn hình.</small></div>}
      {cleanupMode && <div className="management-selection"><span>Đã chọn dọn {cleanupSelected.size} · {[...cleanupSelected].filter(id => !shown.some(j => j.id === id)).length} đang ẩn bởi bộ lọc</span><Button variant="ghost" onClick={() => setCleanupSelected(new Set(shown.map(j => j.id)))}>Chọn dọn các job đang hiển thị</Button><Button variant="ghost" onClick={() => setCleanupSelected(new Set())}>Bỏ chọn dọn</Button><small>Chỉ chọn các hàng đã tải. Agent tự bao gồm toàn lô nếu chọn một thành viên.</small></div>}
    </section>
    <div className="management-batch-note">{batchState.error ? <span role="status">Chưa đọc được thông tin lô. Bấm Làm mới để thử lại.</span> : !batchState.data ? 'Đang tải thông tin lô…' : 'Thông tin lô lấy từ tối đa 100 kế hoạch Auto Batch gần nhất; lọc trong các job đã tải.'}{parent && <Link to={`/production/bulk/auto?plan=${parent.id}`}>Mở lô {parent.name || 'đã chọn'} →</Link>}</div>
    {cleanupMode ? <CleanupPreview selected={[...cleanupSelected]} batchId={batchId} batchName={parent?.name} onChanged={completed => { if (completed) setCleanupSelected(new Set()); refresh(); batchState.refresh(); eligibilityState.refresh() }} /> : <ProductionBulkControls selected={[...selected]} jobs={[...selected].map(id => (data || []).find(job => job.id === id) || selectedRecords[id]).filter(Boolean).concat((data || []).filter(job => !selected.has(job.id)))} visibleIds={shown.map(job => job.id)} eligibility={eligibility} onRefresh={() => { refresh(); eligibilityState.refresh() }} onCreated={id => navigate(`/production/batches/${id}`)} />}
    {error && <p role="alert" className="management-message">Chưa đọc được danh sách. Hãy kiểm tra agent; trang sẽ tự kết nối lại.</p>}
    {!data && !error && <p role="status" className="management-message">Đang tải video…</p>}
    {data && !shown.length && !error && <section className="management-message"><h2>{search || status || batchId ? 'Không có video khớp bộ lọc' : 'Chưa có video trong danh sách'}</h2><p>{search || status || batchId ? 'Thử đổi tên tìm kiếm, trạng thái hoặc lô đã chọn.' : 'Tạo video mới hoặc bắt đầu một lô sản xuất.'}</p></section>}
    {managementNotice && <p role="status" className="management-message">{managementNotice}</p>}
    <ProductionListView onManaged={message => { setManagementNotice(message); refresh(); eligibilityState.refresh() }} jobs={shown} cleanupMode={cleanupMode} selected={cleanupMode ? cleanupSelected : selected} onToggle={cleanupMode ? id => setCleanupSelected(value => { const next = new Set(value); if (next.has(id)) next.delete(id); else next.add(id); return next }) : toggle} view={view} batches={batchState.data || []} eligibleIds={eligibility?.job_ids || null} />
  </div>
}

const batchLabels = { QUEUED: 'Chờ', RUNNING: 'Đang chạy', COMPLETED: 'Hoàn tất', COMPLETED_WITH_ERRORS: 'Hoàn tất, có lỗi', FAILED: 'Lỗi' }

export function BatchView({ batch, onRetry }: { batch: ProductionBatch; onRetry?: (id: string) => void }) {
  return <><div className="production-heading"><div><h1>Đợt chạy</h1><p>{batch.completed_items} / {batch.total_items} hoàn tất{batch.deleted_items ? ` · ${batch.deleted_items} job đã xóa khỏi đợt` : ''} · {batchLabels[batch.status]}</p></div><Button asChild variant="outline"><Link to="/production/batches">Tất cả đợt chạy</Link></Button></div>
    <section className="production-card production-batch-items">{batch.items.map(item => <div className="production-batch-item" key={item.job_id}><div><strong>{item.job.name}</strong><p>{item.status === 'RUNNING' ? labels[item.job.status] : batchLabels[item.status]}</p></div><div className="production-actions"><Button asChild variant="outline"><Link to={`/production/${item.job_id}`}>Mở video</Link></Button>{item.status === 'FAILED' && batchRunnable(item.job) && <Button onClick={() => onRetry?.(item.job_id)}>Thử lại / Tiếp tục</Button>}{item.status === 'COMPLETED' && item.job.final_video && <a className="production-primary" href={assetURL(item.job.final_video)}>Mở video cuối</a>}</div></div>)}</section></>
}

export function ProductionBatchListPage() {
  const load = useCallback(() => productionAPI.batches(), [])
  const { data, error } = usePolling(load)
  return <Shell><div className="production-heading"><div><h1>Các đợt chạy</h1><p>Tiến độ đã lưu, không mất khi tải lại trang.</p></div><Button asChild variant="outline"><Link to="/production">Quay lại sản xuất</Link></Button></div>{error && <p role="alert">Chưa đọc được các đợt chạy.</p>}<div className="production-list">{(data || []).map(batch => <Link className="production-card" key={batch.id} to={`/production/batches/${batch.id}`}><h2>{new Date(batch.created_at).toLocaleString('vi-VN')}</h2><strong>{batchLabels[batch.status]}</strong><p>{batch.completed_items} / {batch.total_items} hoàn tất{batch.deleted_items ? ` · ${batch.deleted_items} job đã xóa khỏi đợt` : ''}</p></Link>)}</div></Shell>
}

export function ProductionBatchDetailPage() {
  const { id = '' } = useParams()
  const load = useCallback(() => productionAPI.batch(id), [id])
  const { data, error, refresh } = usePolling(load)
  async function retry(jobId: string) { await productionAPI.run(jobId); refresh() }
  return <Shell>{error ? <p role="alert">Chưa đọc được đợt chạy.</p> : data ? <><BatchView batch={data} onRetry={jobId => void retry(jobId)} /><BatchDeliveryIntake batch={data} /></> : <p>Đang tải đợt chạy…</p>}</Shell>
}

function FileThumbnail({ file }: { file: File }) {
  const imageRef = useRef<HTMLImageElement>(null)
  useEffect(() => {
    const image = imageRef.current
    if (image) return attachFilePreview(image, file)
  }, [file])
  return <img ref={imageRef} alt="Ảnh mẫu đã chọn" />
}

export function ReferencePicker({ files, onChange, disabled = false }: { files: File[]; onChange: (files: File[]) => void; disabled?: boolean }) {
  return <div><label className="production-picker"><span className="production-primary">Chọn ảnh mẫu</span><input className="sr-only" aria-label="Chọn ảnh mẫu" type="file" accept="image/jpeg,image/png,image/webp" multiple disabled={disabled} onChange={e => { onChange([...files, ...Array.from(e.target.files || [])]); e.target.value = '' }} /><span className="production-selection" role="status">{files.length ? `Đã chọn ${files.length} ảnh` : 'Chưa chọn ảnh mẫu'}</span></label>
    <p>JPEG, PNG hoặc WEBP · tối đa 20 MB/ảnh, 100 ảnh và 400 MB/lần tải.</p>
    <div className="production-references">{files.map((file, i) => <div key={`${file.name}-${file.lastModified}-${i}`}><FileThumbnail file={file} /><span className="production-filename" title={file.name}>{file.name}</span><Button type="button" variant="outline" disabled={disabled} onClick={() => onChange(files.filter((_, n) => n !== i))}>Bỏ ảnh</Button></div>)}</div>
  </div>
}

export function ClipEditor({ clips, onChange, disabled = false }: { clips: string[]; onChange: (clips: string[]) => void; disabled?: boolean }) {
  return <section className="production-card"><h2>3. Chuyển động trong từng clip</h2><p>Mỗi clip dùng chung ảnh đã tạo, nhưng có chuyển động riêng.</p>
    {clips.map((prompt, i) => <div className="production-clip-input" key={i}><label>Clip {i + 1}<textarea required disabled={disabled} value={prompt} onChange={e => onChange(clips.map((p, n) => n === i ? e.target.value : p))} placeholder="Ví dụ: Máy quay tiến gần chậm, chủ thể chuyển động nhẹ, khung hình ổn định." /></label>
      <div className="production-actions"><Button type="button" variant="outline" disabled={disabled || i === 0} onClick={() => onChange(moveClip(clips, i, -1))}>Lên</Button><Button type="button" variant="outline" disabled={disabled || i === clips.length - 1} onClick={() => onChange(moveClip(clips, i, 1))}>Xuống</Button><Button type="button" variant="outline" disabled={disabled || clips.length === 1} onClick={() => onChange(removeClip(clips, i))}>Xoá clip</Button></div></div>)}
    <Button type="button" variant="outline" disabled={disabled} onClick={() => onChange(addClip(clips))}>+ Thêm clip</Button>
  </section>
}

/** One Video Model control for every creation flow. `persisted` is passed only for an existing
 * record: a stored NULL / legacy Low Priority / unknown value is then shown as its own selected
 * entry and is never converted until the user explicitly picks a real model. */
export function VideoModelSelect({ value, onChange, disabled = false, persisted, hint, ingredients = false }: { value: string | null | undefined; onChange: (value: string | null) => void; disabled?: boolean; persisted?: string | null; hint?: string; ingredients?: boolean }) {
  const extra = persisted === undefined || pickVideoModel(persisted ?? '') ? null : { value: persisted ?? '', text: persisted ? videoModelName(persisted) : UNRECORDED_MODEL_LABEL }
  const current = value ?? (extra ? extra.value : DEFAULT_VIDEO_MODEL)
  function change(raw: string) {
    if (extra && raw === extra.value) { onChange(persisted ?? null); return }
    const picked = pickVideoModel(raw)
    if (picked && (ingredients || !INGREDIENTS_MODELS.includes(picked))) onChange(picked)
  }
  return <label>Video Model<select value={current} disabled={disabled} onChange={e => change(e.target.value)}>
    {extra && <option value={extra.value}>{extra.text}</option>}
    {VIDEO_MODEL_OPTIONS.map(option => <option key={option.key} value={option.key}>{option.hint ? `${option.name} — ${option.hint}` : option.name}</option>)}
    {ingredients && <option value="macaron_cookie_r2v_10s">Omni 1.2 Ingredients — 10s · 720p · dọc</option>}
    {ingredients && <option value="macaron_cookie_r2v_8s" disabled>Omni 1.2 Ingredients — 8s · chưa xác minh payload</option>}
    {ingredients && <option value={INGREDIENTS_VEO_LITE_LOW_8S_MODEL}>Veo 3.1 Lite Low — 8s · 720p · dọc</option>}
    <option value={VIDEO_MODEL_QUALITY_PLACEHOLDER} disabled>Veo 3.1 Quality — sắp có</option>
  </select>{hint && <small>{hint}</small>}</label>
}


export function ProductionNewPage() {
  const navigate = useNavigate()
  const [projects, setProjects] = useState<ProjectOption[]>([]), [materials, setMaterials] = useState<MaterialOption[]>([])
  const [flowTarget, setFlowTarget] = useState<FlowTarget | null>(null)
  const [project, setProject] = useState(''), [material, setMaterial] = useState('realistic'), [orientation, setOrientation] = useState('HORIZONTAL')
  const [name, setName] = useState(''), [prompt, setPrompt] = useState(''), [clips, setClips] = useState(defaultClips)
  const [videoModel, setVideoModel] = useState(DEFAULT_VIDEO_MODEL)
  const [files, setFiles] = useState<File[]>([]), [draftId, setDraftId] = useState<string | null>(null)
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  useEffect(() => {
    Promise.all([fetchAPI<ProjectOption[]>('/api/projects'), fetchAPI<MaterialOption[]>('/api/materials')]).then(([ps, ms]) => {
      const active = ps.filter(p => p.status === 'ACTIVE'); setProjects(active); setMaterials(ms)
    }).catch(() => setError('Chưa tải được danh sách dự án. Hãy kiểm tra agent rồi tải lại trang.'))
  }, [])
  useEffect(() => {
    if (!name && !prompt && !files.length) return
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [name, prompt, files.length])
  async function submit(e: React.FormEvent) {
    e.preventDefault(); setBusy(true); setError('')
    try {
      if (!files.length || files.length > 100 || files.some(f => !f.size || f.size > 20 * 1024 * 1024) || files.reduce((n, f) => n + f.size, 0) > 399 * 1024 * 1024) throw new Error('"detail":"Hãy chọn 1–100 ảnh hợp lệ, tối đa 20 MB/ảnh và tổng dưới 400 MB."')
      const id = await saveDraft(jobCreateBody({ name, project, prompt, orientation, material, clips, videoModel, flowTarget }), files, draftId, setDraftId)
      navigate(`/production/${id}`)
    } catch (e) { setError(uploadMessage(e)) } finally { setBusy(false) }
  }
  return <Shell><Link to="/production">← Danh sách video</Link><h1>Tạo video mới</h1><p>Lưu bản nháp trước. Chỉ tạo ảnh và video khi bạn bấm Chạy ở bước tiếp theo.</p>
    <form onSubmit={submit} className="production-form"><section className="production-card"><h2>1. Thông tin và ảnh mẫu</h2>
      <label>Tên video<input required value={name} disabled={busy || !!draftId} onChange={e => setName(e.target.value)} placeholder="Ví dụ: Giới thiệu sản phẩm buổi sáng" /></label>
      <div className="production-grid"><FlowProjectSelect onPending={setBusy} projects={projects} value={project} binding={flowTarget} disabled={busy || !!draftId} onProject={p => setProjects(current => [...current.filter(item => item.id !== p.id), p])} onChange={(id, binding) => { setProject(id); setFlowTarget(binding) }} />
      <label>Khung hình<select value={orientation} disabled={busy || !!draftId} onChange={e => setOrientation(e.target.value)}><option value="HORIZONTAL">Ngang (16:9)</option><option value="VERTICAL">Dọc (9:16)</option></select></label>
      <label>Phong cách<select value={material} disabled={busy || !!draftId} onChange={e => setMaterial(e.target.value)}>{materials.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label>
      <VideoModelSelect value={videoModel} disabled={busy || !!draftId} onChange={value => value && setVideoModel(value)} /></div>
      <ReferencePicker files={files} onChange={setFiles} disabled={busy} /></section>
      <section className="production-card"><h2>2. Mô tả ảnh cần tạo</h2><label>Mô tả ảnh<textarea required value={prompt} disabled={busy || !!draftId} onChange={e => setPrompt(e.target.value)} placeholder="Mô tả hành động, bối cảnh và ánh sáng; ảnh mẫu giữ ngoại hình của chủ thể." /></label></section>
      <ClipEditor clips={clips} onChange={setClips} disabled={busy || !!draftId} />
      {error && <div role="alert" className="production-notice">{error} {draftId && <Link to={`/production/${draftId}`}>Mở bản nháp đã lưu để quản lý ảnh mẫu.</Link>}</div>}
      <Button size="lg" disabled={busy || !project || !name.trim() || !prompt.trim() || clips.some(c => !c.trim()) || !files.length}>{busy ? 'Đang lưu…' : draftId ? 'Thử tải ảnh lại vào bản nháp' : 'Tạo job'}</Button>
    </form></Shell>
}

function AssetImage({ asset, alt, className }: { asset: ProductionAsset; alt: string; className?: string }) {
  const [failed, setFailed] = useState(false), [attempt, setAttempt] = useState(0)
  if (asset.metadata.local_cleanup?.state === 'CLEANED') return <p>Đã dọn file local</p>
  if (asset.metadata.local_cleanup?.state === 'PENDING') return <p>Kết quả dọn file local cần kiểm tra</p>
  return <>{!failed ? <img className={className} src={`${assetURL(asset)}?preview=${attempt}`} alt={alt} onError={() => setFailed(true)} /> : <div><p>Chưa tải được ảnh xem trước. Hãy kiểm tra kết nối Google Flow.</p><Button variant="outline" onClick={() => { setAttempt(n => n + 1); setFailed(false) }}>Tải lại ảnh</Button></div>}</>
}

export function ProductionDetailView({ job, onRun, busy, onRemove, children }: { job: ProductionJob; onRun: () => void; busy: boolean; onRemove: (id: string) => void; children?: React.ReactNode }) {
  const running = ['PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'FINALIZING'].includes(job.status)
  const canRun = job.status === 'DRAFT' || job.status === 'WAITING_CONNECTION' || (job.status === 'FAILED' && (job.current_stage === 'FINALIZING' || job.can_retry_reference))
  return <><div className="production-heading"><div><h1>{job.name}</h1><p>{labels[job.status]} · {job.clips.length} clips · Model: {videoModelName(job.video_model_key)}</p>{job.flow_target && <p>Đích: {targetLabel(job.flow_target)}</p>}</div>
    {job.status === 'COMPLETED' ? <a className="production-primary" href="#final-video">▶ Xem video cuối</a> : <Button size="lg" onClick={onRun} disabled={busy || running || !canRun || (job.status === 'DRAFT' && !job.references.length)}>{busy || running ? 'Đang xử lý…' : job.status === 'DRAFT' ? '▶ Chạy' : 'Thử lại / Tiếp tục'}</Button>}</div>
    {job.archived_at && <div className="production-notice">Video này đang được lưu trữ; file và lịch sử vẫn được giữ nguyên.</div>}
    <ProductionStatusMessage job={job} />
    <section className="production-card"><h2>Ảnh mẫu</h2><div className="production-references">{job.references.map(ref => <div key={ref.id}><AssetImage asset={ref} alt={ref.metadata.filename || 'Ảnh mẫu'} /><span>{ref.metadata.filename || 'Ảnh mẫu'}</span><small>{ref.flow_media_id ? 'Đã gửi Google Flow' : ref.status === 'PROCESSING' ? 'Đang gửi Google Flow…' : 'Đã lưu trên máy'}</small>{job.status === 'DRAFT' && <Button variant="outline" disabled={busy} onClick={() => onRemove(ref.id)}>Xoá ảnh</Button>}</div>)}</div>{children}</section>
    <section className="production-card"><h2>Tạo ảnh</h2><p>{job.image_prompt}</p>{job.generated_image?.status === 'COMPLETED' ? <AssetImage className="production-generated" asset={job.generated_image} alt="Ảnh đã tạo" /> : <p>{job.generated_image ? itemLabels[job.generated_image.status] : 'Chờ chạy'}</p>}</section>
    <section className="production-card"><h2>Video clips</h2><div className="production-grid">{job.clips.map(clip => <div key={clip.id}><h3>Clip {clip.position} · {itemLabels[clip.status]}</h3><p>{clip.prompt}</p>{clip.output_video?.file_url ? <video controls preload="metadata" src={assetURL(clip.output_video)} /> : <p>{clip.output_video?.metadata.local_cleanup?.state === 'CLEANED' ? 'Đã dọn file local' : clip.output_video?.metadata.local_cleanup?.state === 'PENDING' ? 'Kết quả dọn file local cần kiểm tra' : clip.status === 'COMPLETED' ? 'Đang chuẩn bị file xem trước…' : 'Video sẽ xuất hiện sau khi hoàn tất.'}</p>}</div>)}</div></section>
    <section className="production-card" id="final-video"><h2>Video cuối</h2>{job.status === 'COMPLETED' && job.final_video?.file_url ? <><video controls preload="metadata" src={assetURL(job.final_video)} /><p><FinalDownloadButton job={job} label="Tải xuống video" /></p></> : <p>Video cuối sẽ xuất hiện khi tất cả clips được tải và ghép xong.</p>}</section>
    {job.error && <details><summary>Chi tiết kỹ thuật</summary><pre>{job.error}</pre></details>}
  </>
}

export function ProductionDetailPage() {
  const { id = '' } = useParams(), navigate = useNavigate()
  const load = useCallback(() => productionAPI.get(id), [id])
  const { data: job, error: offline, refresh } = usePolling(load)
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [files, setFiles] = useState<File[]>([])
  const [editing, setEditing] = useState(false), [editName, setEditName] = useState(''), [editPrompt, setEditPrompt] = useState(''), [editClips, setEditClips] = useState<string[]>([])
  const [managementNotice, setManagementNotice] = useState('')
  const [editModel, setEditModel] = useState<string | null>(null)
  async function action(work: () => Promise<unknown>) { setBusy(true); setError(''); try { await work(); refresh() } catch (e) { setError(uploadMessage(e)) } finally { setBusy(false) } }
  function beginEdit() { if (!job) return; setEditName(job.name); setEditPrompt(job.image_prompt); setEditClips(job.clips.map(c => c.prompt)); setEditModel(job.video_model_key ?? null); setEditing(true) }
  return <Shell><Link to="/production">← Danh sách video</Link>{offline && <p role="alert">Chưa đọc được video này. Hãy kiểm tra agent và địa chỉ trang; dữ liệu đã lưu sẽ tự hiện lại khi kết nối được.</p>}{error && <p role="alert" className="production-notice">{error}</p>}
    {job && <div className="production-actions"><Button variant="outline" onClick={() => void action(async () => navigate(`/production/${(await productionAPI.duplicate(id)).id}`))}>Tạo bản tương tự</Button>{job.status === 'DRAFT' && !job.archived_at && <Button variant="outline" onClick={beginEdit}>Sửa bản nháp</Button>}<JobManagement job={job} onChanged={(message, deleted) => { if (deleted) navigate('/production'); else { setManagementNotice(message); refresh() } }} /></div>}
    {managementNotice && <p role="status">{managementNotice}</p>}
    {job && editing && <section className="production-card"><h2>Sửa bản nháp</h2><label>Tên video<input value={editName} onChange={e => setEditName(e.target.value)} /></label><label>Mô tả ảnh<textarea value={editPrompt} onChange={e => setEditPrompt(e.target.value)} /></label><VideoModelSelect value={editModel} persisted={job.video_model_key ?? null} onChange={setEditModel} /><ClipEditor clips={editClips} onChange={setEditClips} /><div className="production-actions"><Button variant="outline" onClick={() => setEditing(false)}>Huỷ</Button><Button disabled={busy || !editName.trim() || !editPrompt.trim() || editClips.some(c => !c.trim())} onClick={() => void action(async () => { await productionAPI.update(id, { name: editName, image_prompt: editPrompt, clips: editClips.map((prompt, i) => ({ position: i + 1, prompt })), ...modelChange(job.video_model_key, editModel) }); setEditing(false) })}>Lưu thay đổi</Button></div></section>}
    {job ? <><ProductionDetailView job={job} busy={busy} onRun={() => void action(() => productionAPI.run(id))} onRemove={asset => void action(() => productionAPI.remove(id, asset))}>
      {job.status === 'DRAFT' && <><ReferencePicker files={files} onChange={setFiles} disabled={busy} /><Button disabled={busy || !files.length} onClick={() => void action(async () => { await productionAPI.upload(id, files); setFiles([]) })}>Lưu thêm ảnh mẫu</Button></>}
    </ProductionDetailView><JobDeliveryPanel job={job} /></> : !offline && <p>Đang tải video…</p>}
  </Shell>
}
