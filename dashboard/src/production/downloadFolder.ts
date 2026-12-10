export type Folder = Pick<FileSystemDirectoryHandle, 'name' | 'getFileHandle' | 'removeEntry'> & {
  queryPermission(options: {mode: 'readwrite'}): Promise<PermissionState>
  requestPermission(options: {mode: 'readwrite'}): Promise<PermissionState>
}
const DATABASE = 'flowkit-download-preferences'
const KEY = 'global-final-download-folder'
export function folderStore(write?: Folder): Promise<Folder | undefined> {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open(DATABASE, 1)
    open.onupgradeneeded = () => open.result.createObjectStore('preferences')
    open.onerror = () => reject(open.error)
    open.onblocked = () => reject(new Error('Kho thư mục đang bị khóa'))
    open.onsuccess = () => {
      const db = open.result
      try {
        const tx = db.transaction('preferences', write ? 'readwrite' : 'readonly')
        const store = tx.objectStore('preferences')
        const request = write ? store.put(write, KEY) : store.get(KEY)
        tx.oncomplete = () => { db.close(); resolve(write || request.result) }
        tx.onabort = () => { db.close(); reject(tx.error ?? new Error('Giao dịch lưu thư mục bị hủy.')) }
      } catch (error) {
        // IndexedDB can reject a handle synchronously while cloning it for storage.
        db.close()
        reject(error)
      }
    }
  })
}
export async function writableFolder(folder: Folder | undefined) {
  if (!folder) throw new Error('Hãy chọn thư mục lưu trước khi tải.')
  const options = {mode: 'readwrite'} as const
  let permission = await folder.queryPermission(options)
  if (permission !== 'granted') permission = await folder.requestPermission(options)
  if (permission !== 'granted') throw new Error('Chưa có quyền ghi. Hãy cấp quyền khi tải lại hoặc Đổi thư mục.')
  return folder
}
export async function chooseFolder(picker: () => Promise<Folder>, save = folderStore) {
  const folder = await picker()
  await save(folder)
  return folder
}

export function folderSelectionError(error: unknown) {
  if (error instanceof DOMException) {
    if (error.name === 'AbortError') return 'Chrome đã hủy thao tác; thư mục đã lưu trước đó không đổi.'
    if (error.name === 'NotAllowedError' || error.name === 'SecurityError') {
      return 'Chrome không cho phép truy cập. Hãy chọn thư mục con riêng và cấp quyền ghi khi Chrome hỏi.'
    }
    if (error.name === 'DataCloneError') return 'Chrome không lưu được quyền truy cập thư mục đã chọn (DataCloneError).'
    return `Không lưu được thư mục (${error.name}). Hãy thử chọn lại.`
  }
  return error instanceof Error ? error.message : 'Không lưu được thư mục. Hãy thử chọn lại.'
}
