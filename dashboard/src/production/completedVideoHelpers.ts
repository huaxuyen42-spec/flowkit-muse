import type { ProductionJob } from './types'

export const VIDEO_PAGE_SIZE = 12
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

// Never fall back to remote/signed URLs or a different job's asset.
export function completedFinalURL(job: ProductionJob): string | null {
  const asset = job.final_video
  if (job.status !== 'COMPLETED' || !asset || !uuid.test(asset.id)
    || asset.job_id !== job.id || asset.kind !== 'FINAL_VIDEO' || asset.status !== 'COMPLETED'
    || asset.download_status !== 'COMPLETED') return null
  const path = `/api/production/assets/${asset.id}/file`
  return asset.file_url === path ? path : null
}

export function videoName(job: ProductionJob) { return job.name?.trim() || 'Video chưa đặt tên' }
export function downloadName(name: string): string {
  const safe = name.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').replace(/[đĐ]/g, 'd')
    .toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 80)
  return `${safe || 'production-video'}.mp4`
}

export function mediaError(status: number): string {
  if (status === 404 || status === 410) return 'File MP4 không còn khả dụng. Mở chi tiết video để kiểm tra.'
  if (status === 401 || status === 403) return 'Không có quyền đọc file MP4.'
  return 'Chưa đọc được file MP4. Hãy thử lại sau.'
}
