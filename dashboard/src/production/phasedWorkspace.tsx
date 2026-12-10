import { FinalDownloadButton } from './FinalDownloadButton'
import { BulkFinalDownload } from './BulkFinalDownload'
import type { ProductionJob } from './types'
import { useState } from 'react'
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '../components/ui/dialog'

export const workspaceTabs = [
  ['config', 'Cấu hình lô'], ['images', 'Quản lý ảnh'], ['videos', 'Quản lý video'], ['finals', 'Video đã ghép'],
] as const
export type WorkspaceTab = typeof workspaceTabs[number][0]
export function workspaceTab(value: string | null): WorkspaceTab {
  return workspaceTabs.some(([key]) => key === value) ? value as WorkspaceTab : 'config'
}
export function finalJobs(jobs: ProductionJob[]) {
  return jobs.filter(j => j.final_video?.status === 'COMPLETED' && j.final_video.download_status === 'COMPLETED' && j.final_video.file_url)
}
export const finalThumbnailRatio = (orientation: string) => orientation === 'VERTICAL' ? '9 / 16' : '16 / 9'
export function PhasedFinalLibrary({ jobs, orientation }: { jobs: ProductionJob[]; orientation: string }) {
  const ready = finalJobs(jobs)
  const [selected, setSelected] = useState<string | null>(null)
  const playing = ready.find(j => j.id === selected)
  return <section className="production-card phased-review"><h2>Video đã ghép</h2><BulkFinalDownload jobs={jobs} />
    <p>{ready.length}/{jobs.length} sản phẩm đã hoàn thành</p>
    {jobs.filter(j => j.execution_target === 'FINAL' && j.status !== 'COMPLETED').map(j => <p key={j.id}>{j.name} · {j.status === 'FAILED' ? 'Ghép lỗi' : 'Đang ghép'}</p>)}
    {!ready.length ? <p>Chưa có video đã ghép</p> : <div className="phased-grid">{ready.map(job => {
      const asset = job.final_video!
      return <article className="phased-card" key={job.id}><strong>{job.name}</strong>
        <button className="phased-thumb" style={{ aspectRatio: finalThumbnailRatio(orientation) }} onClick={() => setSelected(job.id)} aria-label={`Phát ${job.name}`}><video muted preload="metadata" src={asset.file_url!} poster={`/api/production/assets/${asset.id}/thumbnail`} style={{ width: '100%', height: '100%', maxHeight: 'none', objectFit: 'contain', display: 'block' }} /></button>
        <p>Đã hoàn thành · {asset.metadata?.duration?.toFixed(1)} giây</p>
        <FinalDownloadButton job={job} />
      </article>
    })}</div>}
    <Dialog open={!!playing} onOpenChange={value => !value && setSelected(null)}><DialogContent style={{ maxWidth: '1000px', width: '95vw' }}>
      <DialogTitle>{playing?.name}</DialogTitle><DialogDescription>Final MP4 từ các clip đã chọn.</DialogDescription>
      {playing && <video controls autoPlay src={playing.final_video!.file_url!} style={{ width: '100%', maxHeight: '70vh' }} />}
    </DialogContent></Dialog>
  </section>
}
