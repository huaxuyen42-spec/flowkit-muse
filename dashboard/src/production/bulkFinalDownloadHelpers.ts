import type { ProductionJob } from './types'
export function downloadItems(jobs: ProductionJob[]) {
  const seen = new Set<string>()
  return jobs.flatMap(j => {
    const a = j.final_video
    if (!a || a.job_id !== j.id || a.kind !== 'FINAL_VIDEO' || a.status !== 'COMPLETED' || a.download_status !== 'COMPLETED' || !a.file_url || seen.has(a.id)) return []
    if (a.file_url !== `/api/production/assets/${a.id}/file`) return []
    seen.add(a.id)
    return [{ url: `${a.file_url}?download=true`, label: j.name, name: `${j.name.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').slice(0,80).replace(/[. ]+$/, '') || 'video'}-${a.id}.mp4` }]
  })
}
export type DownloadItem = {url: string; name: string; label: string}
export type DownloadFailure = {item: DownloadItem; error: unknown}
export async function runDownloads(items: DownloadItem[], cancelled: () => boolean, save: (item: DownloadItem) => Promise<void>, progress: (ok: number, failed: number, skipped: number) => void) {
  let ok = 0
  const failures: DownloadFailure[] = []
  for (const item of items) {
    if (cancelled()) break
    try { await save(item); ok++ } catch (error) { failures.push({item, error}) }
    progress(ok, failures.length, 0)
  }
  const skipped = items.slice(ok + failures.length)
  progress(ok, failures.length, skipped.length)
  return { failures, skipped }
}
