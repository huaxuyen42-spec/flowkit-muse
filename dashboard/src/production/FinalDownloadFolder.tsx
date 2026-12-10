import { useEffect, useRef, useState } from 'react'
import { FolderCheck, FolderOpen } from 'lucide-react'
import { Button } from '../components/ui/button'
import { folderStore, chooseFolder, folderSelectionError, type Folder } from './downloadFolder'

/**
 * Task 14C — pick / change the shared Final-MP4 download folder directly on the
 * Completed Videos page.
 *
 * It reuses the ONE global folder store (`downloadFolder.ts`) and the exact same
 * `flowkit-download-folder` window event + BroadcastChannel as BulkFinalDownload,
 * so a folder chosen here is used by "Video đã ghép" and vice versa on the same
 * browser origin — no new IndexedDB key is introduced. It only manages the folder
 * preference; streaming, filenames, duplicate protection and the backend download
 * are untouched (they stay in FinalDownloadButton / saveFinalDownload). When the
 * browser lacks the directory picker it shows a notice (and never offers a button
 * that would silently fall back to Downloads).
 */
export function FinalDownloadFolder() {
  const lock = useRef(false)
  const [folder, setFolder] = useState<Folder>()
  const [loading, setLoading] = useState(true)
  const [message, setMessage] = useState('')
  const picker = (window as unknown as { showDirectoryPicker?: (o: { mode: string }) => Promise<Folder> }).showDirectoryPicker
  useEffect(() => {
    let alive = true
    const load = () => { void folderStore().then(value => { if (alive) setFolder(value) }).catch(() => { if (alive) setMessage('Không đọc được thư mục đã lưu. Hãy chọn lại thư mục.') }).finally(() => { if (alive) setLoading(false) }) }
    load()
    const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('flowkit-download-folder') : undefined
    if (channel) channel.onmessage = load
    window.addEventListener('flowkit-download-folder', load)
    return () => { alive = false; channel?.close(); window.removeEventListener('flowkit-download-folder', load) }
  }, [])
  async function select() {
    if (!picker || lock.current) return
    lock.current = true
    setMessage('Đang chọn và lưu thư mục…')
    try {
      const chosen = await chooseFolder(() => picker.call(window, { mode: 'readwrite' }))
      setFolder(chosen); setMessage('Đã lưu thư mục; dùng chung với Video đã ghép.')
      window.dispatchEvent(new Event('flowkit-download-folder'))
      if (typeof BroadcastChannel !== 'undefined') { const channel = new BroadcastChannel('flowkit-download-folder'); channel.postMessage('changed'); channel.close() }
    } catch (e) { setMessage(folderSelectionError(e)) }
    finally { lock.current = false }
  }
  return <section className="production-card completed-folder" style={{ display: 'grid', gap: 8, margin: '12px 0' }}>
    <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
      {folder ? <FolderCheck aria-hidden="true" /> : <FolderOpen aria-hidden="true" />}
      <div style={{ flex: '1 1 240px' }}>
        <strong>{folder ? `Thư mục lưu: ${folder.name}` : 'Chưa chọn thư mục lưu'}</strong>
        <p style={{ margin: 0, opacity: 0.75 }}>{folder
          ? 'Dùng chung với Video đã ghép; mỗi video tải thẳng vào thư mục này.'
          : picker
            ? 'Chọn một lần để tải thẳng Final MP4 vào thư mục của bạn.'
            : 'Trình duyệt này không hỗ trợ chọn thư mục; file sẽ tải vào thư mục mặc định của trình duyệt.'}</p>
      </div>
      {picker && <Button type="button" variant="outline" disabled={loading} onClick={() => void select()}>{folder ? 'Đổi thư mục' : 'Chọn thư mục'}</Button>}
    </div>
    {message && <p role="status" style={{ margin: 0 }}>{message}</p>}
  </section>
}
