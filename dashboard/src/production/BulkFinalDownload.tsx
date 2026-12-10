import { downloadErrorText, saveFinalDownload } from './saveFinalDownload'
import { Button } from '../components/ui/button'
import { FolderCheck, FolderOpen, Download, Loader2 } from 'lucide-react'
import './bulkFinalDownload.css'
import { useEffect, useRef, useState } from 'react'
import type { ProductionJob } from './types'
import { downloadItems, runDownloads, type DownloadFailure } from './bulkFinalDownloadHelpers'
import { folderStore, writableFolder, chooseFolder, folderSelectionError, type Folder } from './downloadFolder'
export function BulkFinalDownload({jobs}: {jobs: ProductionJob[]}) {
  const items = downloadItems(jobs)
  const stop = useRef(false), lock = useRef(false)
  const [busy, setBusy] = useState(false), [message, setMessage] = useState('')
  const [failures, setFailures] = useState<DownloadFailure[]>([])
  const currentFailures = failures.filter(({ item }) => items.some(current => current.url === item.url))
  const [savedFolder, setSavedFolder] = useState<Folder>()
  const [loading, setLoading] = useState(true)
  const picker = (window as unknown as {showDirectoryPicker?: (o: {mode: string}) => Promise<Folder>}).showDirectoryPicker
  useEffect(() => {
    let alive = true
    const load = () => { void folderStore().then(value => { if (alive) setSavedFolder(value) }).catch(() => { if (alive) setMessage('Không đọc được thư mục đã lưu. Hãy chọn lại thư mục.') }).finally(() => { if (alive) setLoading(false) }) }
    load()
    const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('flowkit-download-folder') : undefined
    if (channel) channel.onmessage = load
    window.addEventListener('flowkit-download-folder', load)
    return () => { alive = false; stop.current = true; channel?.close(); window.removeEventListener('flowkit-download-folder', load) }
  }, [])
  async function selectFolder() {
    if (!picker || lock.current) return
    lock.current = true; setBusy(true)
    setMessage('Đang chọn và lưu thư mục…')
    try {
      const folder = await chooseFolder(() => picker.call(window, {mode: 'readwrite'}))
      setSavedFolder(folder); setMessage('Đã lưu thư mục dùng chung cho mọi lô.')
      window.dispatchEvent(new Event('flowkit-download-folder'))
      if (typeof BroadcastChannel !== 'undefined') { const channel = new BroadcastChannel('flowkit-download-folder'); channel.postMessage('changed'); channel.close() }
    } catch (e) { setMessage(folderSelectionError(e)) }
    finally { lock.current = false; setBusy(false) }
  }
  async function start(retry = false) {
    const queue = retry ? items.filter(item => currentFailures.some(failure => failure.item.url === item.url)) : items
    if (lock.current || !queue.length) return
    lock.current = true; stop.current = false; setBusy(true)
    let folder: Folder | undefined
    try {
      if (picker) folder = await writableFolder(await folderStore())
      else if (!window.confirm('Trình duyệt không hỗ trợ chọn thư mục. Cho phép multiple downloads trong Chrome; file sẽ dùng thư mục tải mặc định. Tiếp tục?')) return
      const total = queue.length
      const result = await runDownloads(queue, () => stop.current, async item => {
        await saveFinalDownload(item, folder)
      }, (ok, failed, skipped) => setMessage(`${total} video · ${folder ? 'Thành công' : 'Đã gửi trình duyệt (chưa xác nhận lưu)'}: ${ok} · Lỗi: ${failed} · Bỏ qua: ${skipped}`))
      setFailures([...result.failures, ...currentFailures.filter(failure => result.skipped.some(item => item.url === failure.item.url))])
    } catch (e) { setMessage((e as DOMException).name === 'AbortError' ? 'Đã hủy chọn thư mục.' : (e instanceof Error ? e.message : 'Không thể truy cập thư mục. Hãy Đổi thư mục.')) }
    finally { lock.current = false; setBusy(false) }
  }
  return <div className="bulk-final-download" style={{display: 'grid', gap: 10, margin: '12px 0'}}>
    <div className="bulk-folder-info">{savedFolder ? <FolderCheck className="bulk-folder-ready" aria-hidden="true" /> : <FolderOpen aria-hidden="true" />}<div><strong>{savedFolder ? `Thư mục lưu: ${savedFolder.name}` : 'Chưa chọn thư mục lưu'}</strong><p>{savedFolder ? 'Đã chọn · Dùng chung cho tất cả các lô' : 'Chọn thư mục một lần để lưu Final MP4 của các lô.'}</p></div></div>
    {!picker && <p>Trình duyệt không hỗ trợ chọn thư mục; tải bằng thư mục mặc định và quyền multiple downloads.</p>}
    <div style={{display: 'flex', flexWrap: 'wrap', gap: 10}}>
    {picker && <Button variant="outline" type="button" disabled={busy || loading} onClick={() => void selectFolder()}><FolderOpen aria-hidden="true" />{savedFolder ? 'Đổi thư mục' : 'Chọn thư mục'}</Button>}
    <Button className="bulk-download-primary" type="button" disabled={busy || loading || !items.length} onClick={() => void start()}>{busy ? <Loader2 className="animate-spin" aria-hidden="true" /> : <Download aria-hidden="true" />}Tải tất cả Final MP4 ({items.length})</Button>
    {currentFailures.length > 0 && <Button type="button" variant="outline" disabled={busy || loading} onClick={() => void start(true)}>Tải lại các video lỗi ({currentFailures.length})</Button>}
    {busy && <Button variant="outline" type="button" onClick={() => { stop.current = true }}>Hủy các file chưa tải</Button>}
    </div><p className="bulk-download-hint">{items.length} video sẵn sàng tải xuống</p><p className={/không|lỗi: [1-9]|quyền ghi/i.test(message) ? "production-error" : "bulk-download-status"} role="status">{message}</p>
    {currentFailures.length > 0 && <ul className="production-error bulk-download-status" aria-label="Chi tiết video tải lỗi">
      {currentFailures.map(({ item, error }) => <li key={item.url}><strong>{item.label}</strong> — {downloadErrorText(error)}</li>)}
    </ul>}</div>
}
