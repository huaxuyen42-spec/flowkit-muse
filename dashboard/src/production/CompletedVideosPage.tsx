import { FinalDownloadButton } from './FinalDownloadButton'
import { FinalDownloadFolder } from './FinalDownloadFolder'
import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Film, Play } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '@/components/ui/dialog'
import { fetchAPI } from '../api/client'
import type { ProductionInputBatch, ProductionJob } from './types'
import { completedFinalURL, downloadName, mediaError, VIDEO_PAGE_SIZE, videoName } from './completedVideoHelpers'
import { pageModeOf } from './autoBatchHelpers'
import { MODE_ROUTE, useUiConfig } from './uiConfigContext'
import './production.css'
import './completedVideos.css'

type Batch = Pick<ProductionInputBatch, 'id' | 'name' | 'items' | 'jobs' | 'review_mode' | 'video_engine'>
const batchPlanHref = (batch: Pick<Batch, 'id' | 'review_mode' | 'video_engine'>) =>
  `${MODE_ROUTE[pageModeOf(batch)]}?plan=${encodeURIComponent(batch.id)}`
type PageResult = { key: string; jobs: ProductionJob[]; more: boolean; batch?: Batch; error?: boolean }
type MediaState = { error?: string; verified?: boolean; downloaded?: boolean }

function FinalThumbnail({ url, name, orientation }: { url: string | null; name: string; orientation: string }) {
  const [loaded, setLoaded] = useState(false), [failed, setFailed] = useState(false)
  const thumb = url?.replace(/\/file$/, '/thumbnail')
  return <div className="completed-placeholder">
    {/* Blurred copy of the same (already loaded) thumbnail fills the unused space; the sharp image stays uncropped on top. */}
    {thumb && loaded && <div className="completed-thumbnail-backdrop" aria-hidden="true" style={{ backgroundImage: `url("${thumb}")` }} />}
    {!loaded && <><Film size={36} aria-hidden="true" /><span>{failed ? 'Chưa có ảnh xem trước' : 'Video hoàn thành'}</span></>}
    {url && !failed && <img className="completed-thumbnail" src={thumb}
      alt={`Ảnh xem trước: ${name}`} loading="lazy" decoding="async" style={{ opacity: loaded ? 1 : 0 }}
      onLoad={() => setLoaded(true)} onError={() => { setFailed(true); setLoaded(false) }} />}
    <span className="completed-thumbnail-format">{orientation === 'VERTICAL' ? '9:16 · Dọc' : orientation === 'HORIZONTAL' ? '16:9 · Ngang' : 'Video'} · MP4</span>
  </div>
}

export function CompletedVideosPage() {
  const [params, setParams] = useSearchParams()
  const query = (params.get('q') || '').slice(0, 100)
  const batchId = params.get('batch') || ''
  const rawPage = Number(params.get('page') || 0)
  const page = Number.isSafeInteger(rawPage) && rawPage >= 0 ? Math.min(rawPage, 1000000) : 0
  const [revision, setRevision] = useState(0)
  const key = JSON.stringify([query, batchId, page, revision])
  const [result, setResult] = useState<PageResult | null>(null)
  const [batches, setBatches] = useState<Batch[]>([])
  const [batchOffset, setBatchOffset] = useState(0)
  const [batchMore, setBatchMore] = useState(false)
  const [batchError, setBatchError] = useState(false)
  const [batchLoading, setBatchLoading] = useState(true)
  const [media, setMedia] = useState<Record<string, MediaState>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const [preview, setPreview] = useState<ProductionJob | null>(null)
  const [ratio, setRatio] = useState<number | null>(null) // real width/height of the playing video
  useEffect(() => { setRatio(null) }, [preview?.id])
  const operation = useRef<AbortController | null>(null)
  const blobs = useRef(new Map<string, ReturnType<typeof setTimeout>>())

  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      try {
        if (batchId) {
          const batch = await fetchAPI<Batch>(`/api/production/input-batches/${encodeURIComponent(batchId)}`, { signal: controller.signal })
          const ids = new Set(batch.items.map(i => i.job_id))
          const rows = batch.jobs.flatMap(j => [
            ...(j.status === 'COMPLETED' ? [j] : []),
            ...(j.assets || []).filter(a => a.kind === 'FINAL_VIDEO' && a.status === 'COMPLETED' && a.metadata.video_reset_retained === true && a.download_status === 'COMPLETED')
              .map(a => ({ ...j, id: a.id, status: 'COMPLETED' as const, final_video_asset_id: a.id, final_video: a })),
          ]).filter(j => ids.has(j.final_video?.job_id || j.id) && j.status === 'COMPLETED'
            && videoName(j).toLocaleLowerCase().includes(query.toLocaleLowerCase()))
          if (!controller.signal.aborted) setResult({ key, jobs: rows.slice(page * VIDEO_PAGE_SIZE, (page + 1) * VIDEO_PAGE_SIZE), more: rows.length > (page + 1) * VIDEO_PAGE_SIZE, batch })
        } else {
          const search = new URLSearchParams({ status: 'COMPLETED', include_archived_completed: 'true', limit: String(VIDEO_PAGE_SIZE), offset: String(page * VIDEO_PAGE_SIZE) })
          if (query.trim()) search.set('search', query.trim())
          const jobs = await fetchAPI<ProductionJob[]>(`/api/production/jobs?${search}`, { signal: controller.signal })
          if (!Array.isArray(jobs)) throw new Error('Invalid list')
          if (!controller.signal.aborted) setResult({ key, jobs: jobs.filter(j => j.status === 'COMPLETED'), more: jobs.length === VIDEO_PAGE_SIZE })
        }
      } catch {
        if (!controller.signal.aborted) setResult({ key, jobs: [], more: false, error: true })
      }
    }
    void load()
    return () => controller.abort()
  }, [key, query, batchId, page])

  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      setBatchLoading(true)
      setBatchError(false)
      try {
        const rows = await fetchAPI<Batch[]>(`/api/production/input-batches?limit=20&offset=${batchOffset}`, { signal: controller.signal })
        if (!Array.isArray(rows)) throw new Error('Invalid batches')
        if (!controller.signal.aborted) {
          setBatches(old => batchOffset === 0 ? rows : [...old, ...rows.filter(b => !old.some(o => o.id === b.id))])
          setBatchMore(rows.length === 20)
        }
      } catch { if (!controller.signal.aborted) setBatchError(true) }
      finally { if (!controller.signal.aborted) setBatchLoading(false) }
    }
    void load()
    return () => controller.abort()
  }, [batchOffset, revision])

  useEffect(() => {
    const urls = blobs.current
    return () => {
      operation.current?.abort()
      for (const [url, timer] of urls) { clearTimeout(timer); URL.revokeObjectURL(url) }
    }
  }, [])

  function change(field: string, value: string) {
    operation.current?.abort(); operation.current = null; setBusy(null); setPreview(null)
    const next = new URLSearchParams(params)
    if (value) next.set(field, value); else next.delete(field)
    if (field !== 'page') next.delete('page')
    setParams(next, { replace: true })
  }
  function refresh() {
    operation.current?.abort(); operation.current = null; setBusy(null); setPreview(null); setMedia({})
    setBatchOffset(0); setRevision(v => v + 1)
  }
  async function openMedia(job: ProductionJob, download = false) {
    const url = completedFinalURL(job)
    if (!url || operation.current) return
    const controller = new AbortController()
    operation.current = controller; setBusy(job.id)
    setMedia(old => ({ ...old, [job.id]: {} }))
    try {
      const response = await fetch(download ? `${url}?download=true` : url, {
        signal: controller.signal, credentials: 'same-origin',
        headers: download ? {} : { Range: 'bytes=0-0' },
      })
      if (!response.ok) { await response.body?.cancel(); throw new Error(mediaError(response.status)) }
      if (response.headers.get('content-length') === '0') { await response.body?.cancel(); throw new Error('File MP4 trống, không thể đọc.') }
      if (!response.headers.get('content-type')?.toLowerCase().startsWith('video/mp4')) {
        await response.body?.cancel(); throw new Error('Phản hồi không phải file MP4 hợp lệ.')
      }
      if (download) {
        const blob = await response.blob()
        if (!blob.size) throw new Error('File MP4 trống, không thể tải.')
        if (controller.signal.aborted) return
        const objectURL = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = objectURL; a.download = downloadName(videoName(job))
        document.body.appendChild(a); a.click(); a.remove()
        const timer = setTimeout(() => { URL.revokeObjectURL(objectURL); blobs.current.delete(objectURL) }, 60000)
        blobs.current.set(objectURL, timer)
      } else {
        // Cancel even if a proxy ignores Range: do not fetch a full file just to check it.
        await response.body?.cancel()
        if (controller.signal.aborted) return
        setPreview(job)
      }
      setMedia(old => ({ ...old, [job.id]: { verified: true, downloaded: download } }))
    } catch (error) {
      if (!controller.signal.aborted) {
        const safe = error instanceof Error && ['File MP4', 'Không có quyền', 'Chưa đọc được', 'Phản hồi'].some(prefix => error.message.startsWith(prefix))
          ? error.message : 'Không thể kết nối để đọc MP4. Hãy thử lại sau.'
        setMedia(old => ({ ...old, [job.id]: { error: safe } }))
      }
    } finally {
      if (operation.current === controller) { operation.current = null; setBusy(null) }
    }
  }

  const { museOnly } = useUiConfig()
  const loaded = result?.key === key
  const jobs = loaded && !result.error ? result.jobs : []
  const options = result?.key === key && result.batch && !batches.some(b => b.id === result.batch!.id) ? [result.batch, ...batches] : batches
  const candidates = jobs.filter(j => completedFinalURL(j)).length
  return <div className="production completed-library">
    <header className="completed-header"><div><span className="completed-eyebrow">PRODUCTION STUDIO / THƯ VIỆN</span><h1>Video hoàn thành</h1><p>Xem và tải video cuối từ các job đã hoàn tất.</p></div><Button variant="outline" onClick={refresh}>Làm mới</Button></header>
    <nav className="completed-nav"><Link to="/production">← Sản xuất</Link><Link to="/production/deliveries">Thư viện giao hàng</Link></nav>
    <section className="completed-overview" aria-label="Kết quả trên trang này"><div><strong>{loaded && !result.error ? jobs.length : '—'}</strong><span>Job hoàn tất trên trang</span></div><div><strong>{loaded && !result.error ? candidates : '—'}</strong><span>Có thông tin MP4</span></div><div><strong>{loaded && !result.error ? jobs.length - candidates : '—'}</strong><span>Chưa có file khả dụng</span></div></section>
    <p className="completed-scope">{VIDEO_PAGE_SIZE} job mỗi trang · Bao gồm video cuối của job đã lưu trữ. File được kiểm tra khi bấm xem hoặc tải; số trên không phải tổng lịch sử.</p>
    <FinalDownloadFolder />
    <form className="completed-filters" onSubmit={e => { e.preventDefault(); const data = new FormData(e.currentTarget); change('q', String(data.get('q') || '').trim()) }}>
      <label>Tìm video<input name="q" type="search" maxLength={100} defaultValue={query} key={query} placeholder="Tên video hoặc mô tả…" /></label><Button type="submit" variant="outline">Tìm kiếm</Button>
      <label>{museOnly ? 'Lô Flow x Muse' : 'Lô Auto Batch'}<select value={batchId} onChange={e => change('batch', e.target.value)}><option value="">Tất cả video</option>{batchId && !options.some(b => b.id === batchId) && <option value={batchId}>Lô đang chọn</option>}{options.map(b => <option key={b.id} value={b.id}>{b.name || 'Lô chưa đặt tên'}</option>)}</select></label>
      {batchMore && <Button type="button" variant="outline" disabled={batchLoading || batchError} onClick={() => setBatchOffset(v => v + 20)}>Thêm lô cũ</Button>}
    </form>
    {batchLoading && <p role="status">Đang tải thông tin lô…</p>}
    {batchError && <p role="alert">Chưa tải được thông tin lô. Danh sách video vẫn độc lập. <Button variant="outline" onClick={refresh}>Tải lại</Button></p>}
    {!batchError && batchMore && <p className="completed-scope">Bộ chọn đang có {batches.length} lô; bấm “Thêm lô cũ” để tìm lô trước đó.</p>}
    {batchId && loaded && result.batch && <p><Link to={batchPlanHref(result.batch)}>Mở lô {result.batch.name || 'chưa đặt tên'} →</Link></p>}
    {!loaded ? <section className="production-card" role="status">Đang tải video hoàn thành…</section> : result.error ? <section className="production-card" role="alert">Không tải được danh sách video. <Button onClick={refresh} variant="outline">Thử lại</Button></section> : <>
      {!jobs.length && <section className="production-card"><h2>{query || batchId ? 'Chưa có video phù hợp trên trang này' : page ? 'Đã đến cuối danh sách' : 'Chưa có video hoàn thành'}</h2><p>{page ? 'Quay lại trang trước hoặc đổi bộ lọc.' : 'Video cuối sẽ xuất hiện tại đây khi job hoàn tất. Thư viện này không phụ thuộc vào bản ghi giao hàng.'}</p></section>}
      <div className="completed-grid">{jobs.map(job => {
        const url = completedFinalURL(job), info = media[job.id]
        const batch = options.find(b => b.items.some(i => i.job_id === (job.final_video?.job_id || job.id)))
        return <article className="completed-card" key={job.id}>
          <FinalThumbnail key={`${url}:${revision}:${job.updated_at || ''}`} url={url} name={videoName(job)} orientation={job.orientation} />
          <div className="completed-card-body"><span className={`completed-badge ${!url || info?.error ? 'unavailable' : ''}`}>{!url ? 'Chưa có file khả dụng' : info?.error ? 'Chưa xem / tải được' : info?.verified ? 'Đã kiểm tra file MP4' : 'MP4 đã lưu · chưa kiểm tra'}</span>
            <h2>{videoName(job)}</h2><p className="completed-card-meta">{batch ? <Link to={batchPlanHref(batch)}>{batch.name || 'Lô chưa đặt tên'}</Link> : 'Chưa có thông tin lô trong dữ liệu đã tải'}<br />{Number.isFinite(Date.parse(job.created_at)) ? new Date(job.created_at).toLocaleDateString('vi-VN') : 'Chưa có ngày tạo'}</p>
            {info?.error && <p role="alert" className="completed-error">{info.error}</p>}{info?.downloaded && <p role="status">Đã chuyển MP4 cho trình duyệt tải xuống.</p>}
            <div className="completed-card-actions"><Button variant="outline" disabled={!url || !!busy} onClick={() => void openMedia(job)}><Play size={14} />Xem video</Button><FinalDownloadButton job={job} /></div>
            {busy === job.id && <p role="status">Đang đọc file…</p>}<Link className="completed-job-link" to={`/production/${encodeURIComponent(job.final_video?.job_id || job.id)}`}>Chi tiết video →</Link>
          </div>
        </article>
      })}</div>
    </>}
    <nav className="completed-pagination" aria-label="Phân trang video"><Button variant="outline" disabled={page === 0} onClick={() => change('page', String(page - 1))}>Trang trước</Button><span>Trang {page + 1}</span><Button variant="outline" disabled={!loaded || result.error || !result.more} onClick={() => change('page', String(page + 1))}>Trang sau</Button></nav>
    <Dialog open={!!preview} onOpenChange={open => { if (!open) setPreview(null) }}><DialogContent className="completed-preview" style={ratio ? { '--preview-ratio': String(ratio) } as React.CSSProperties : undefined}><DialogTitle>{preview ? videoName(preview) : 'Xem video'}</DialogTitle><DialogDescription>Video cuối của job đã chọn. Bấm phát để xem.</DialogDescription>{preview && !media[preview.id]?.error && <video key={preview.final_video?.id} controls preload="metadata" src={completedFinalURL(preview) || undefined} onLoadedMetadata={e => { const { videoWidth: w, videoHeight: h } = e.currentTarget; if (w > 0 && h > 0) setRatio(w / h) }} onError={() => setMedia(old => ({ ...old, [preview.id]: { error: 'Không phát được file MP4. Mở chi tiết video để kiểm tra.' } }))} />}{preview && media[preview.id]?.error && <p role="alert">{media[preview.id].error}</p>}</DialogContent></Dialog>
  </div>
}
