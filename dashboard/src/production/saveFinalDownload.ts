import type { Folder } from './downloadFolder'
import type { DownloadItem } from './bulkFinalDownloadHelpers'

export class FinalDownloadError extends Error {
  readonly step: string

  constructor(step: string, cause: unknown) {
    const { name, message } = cause instanceof Error || cause instanceof DOMException
      ? cause : { name: 'Error', message: String(cause) }
    super(message, { cause })
    this.name = name
    this.step = step
  }
}

export function downloadErrorText(error: unknown): string {
  if (error instanceof FinalDownloadError) return `${error.step} — ${error.name}: ${error.message}`
  return error instanceof Error || error instanceof DOMException
    ? `${error.name}: ${error.message}` : String(error)
}

async function removeEmptyDownload(folder: Folder, name: string, handle: FileSystemFileHandle, initial: File) {
  const current = await folder.getFileHandle(name)
  if (!await handle.isSameEntry(current)) return
  const file = await current.getFile()
  if (file.size === 0 && file.lastModified === initial.lastModified) await folder.removeEntry(name)
}

async function saveToFolder(item: DownloadItem, folder: Folder) {
  let name = item.name
  let step = 'Đọc dữ liệu'
  let handle: FileSystemFileHandle | undefined
  let initial: File | undefined
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
  let writable: FileSystemWritableFileStream | undefined
  try {
    const response = await fetch(item.url, { method: 'GET' })
    if (!response.ok) {
      const reason = `HTTP ${response.status}${response.statusText ? ' ' + response.statusText : ''}`
      await response.body?.cancel().catch(() => {})
      throw new Error(reason)
    }
    if (!response.body) throw new Error('Phản hồi không có dữ liệu video.')
    reader = response.body.getReader()

    step = 'Tìm tên file trống'
    for (let suffix = 1; ; suffix++) {
      try { await folder.getFileHandle(name) }
      catch (error) {
        if ((error as DOMException).name === 'NotFoundError') break
        throw error
      }
      if (suffix >= 10000) throw new Error('Quá nhiều tên trùng')
      name = item.name.replace(/\.mp4$/, ` (${suffix}).mp4`)
    }

    step = 'Tạo file'
    handle = await folder.getFileHandle(name, { create: true })
    initial = await handle.getFile()
    if (initial.size !== 0) throw new Error('Tên file vừa được dùng; không ghi đè.')

    step = 'Mở luồng ghi'
    writable = await handle.createWritable()
    let received = 0
    for (;;) {
      step = 'Đọc dữ liệu'
      const { done, value } = await reader.read()
      if (done) break
      step = 'Ghi file'
      const chunk = value.buffer instanceof ArrayBuffer
        ? new Uint8Array(value.buffer, value.byteOffset, value.byteLength)
        : new Uint8Array(value)
      await writable.write(chunk)
      received += value.byteLength
    }
    if (!received) throw new Error('Dữ liệu video rỗng.')

    step = 'Đóng file'
    await writable.close()
  } catch (error) {
    await writable?.abort(error).catch(() => {})
    await reader?.cancel(error).catch(() => {})
    if (handle && initial?.size === 0) {
      try { await removeEmptyDownload(folder, name, handle, initial) }
      catch (cleanupError) {
        if ((cleanupError as DOMException).name !== 'NotFoundError') {
          console.warn('Không dọn được file tải dở', { video: item.label, filename: name, error: cleanupError })
        }
      }
    }
    throw new FinalDownloadError(step, error)
  } finally { reader?.releaseLock() }
}

export async function saveFinalDownload(item: DownloadItem, folder?: Folder) {
  try {
    if (folder) {
      // Serialize name allocation and cleanup across dashboard tabs when supported.
      const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined
      return await (locks ? locks.request('flowkit-final-download', () => saveToFolder(item, folder)) : saveToFolder(item, folder))
    }
    const anchor = document.createElement('a')
    anchor.href = item.url; anchor.download = item.name
    document.body.appendChild(anchor); anchor.click(); anchor.remove()
    await new Promise(resolve => setTimeout(resolve, 700))
  } catch (cause) {
    const error = cause instanceof FinalDownloadError
      ? cause : new FinalDownloadError(folder ? 'Chuẩn bị tải' : 'Gửi trình duyệt', cause)
    console.error('Không tải được video', { video: item.label, filename: item.name, step: error.step,
      name: error.name, message: error.message, cause: error.cause })
    throw error
  }
}
