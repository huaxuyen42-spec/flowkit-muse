import { useRef, useState } from 'react'
import { Download } from 'lucide-react'
import { Button } from '../components/ui/button'
import type { ProductionJob } from './types'
import { downloadItems } from './bulkFinalDownloadHelpers'
import { folderStore, writableFolder } from './downloadFolder'
import { downloadErrorText, saveFinalDownload } from './saveFinalDownload'
export function FinalDownloadButton({job, label = 'Tải MP4'}: {job: ProductionJob; label?: string}) {
  const lock = useRef(false)
  const [busy, setBusy] = useState(false), [message, setMessage] = useState('')
  const item = downloadItems([job])[0]
  async function start() {
    if (lock.current || !item) return
    lock.current = true; setBusy(true); setMessage('')
    try {
      const supported = 'showDirectoryPicker' in window
      if (!supported && !window.confirm('Trình duyệt không hỗ trợ thư mục đã chọn. Tải bằng thư mục mặc định của trình duyệt?')) return
      const folder = supported ? await writableFolder(await folderStore()) : undefined
      await saveFinalDownload(item, folder)
      setMessage(folder ? 'Đã tải vào thư mục đã chọn.' : 'Đã gửi trình duyệt; chưa xác nhận lưu file.')
    } catch (e) { setMessage(`${job.name} — ${downloadErrorText(e)}`) }
    finally { lock.current = false; setBusy(false) }
  }
  return <span><Button type="button" disabled={busy || !item} onClick={() => void start()}><Download aria-hidden="true" />{busy ? 'Đang tải…' : label}</Button>{message && <span role="status" style={{display:'block',marginTop:8,overflowWrap:'anywhere'}}>{message}</span>}</span>
}
