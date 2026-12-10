import type { PhasedReviewItem } from './types'

export type ManualImageRow = { file: File; item?: PhasedReviewItem; aspectWarning?: boolean | null }

function stem(value: string) {
  return value.normalize('NFC').trim().toLowerCase().replace(/\.[^.]+$/, '')
}

export function matchManualImages(files: File[], items: PhasedReviewItem[], single?: PhasedReviewItem) {
  return validateManualImages(files.map(file => {
    const name = stem(file.name)
    const position = /^#(\d+)(?:\D|$)/.exec(name)?.[1] ?? /^(\d+)$/.exec(name)?.[1]
    const byName = items.filter(item => [stem(item.name), stem(item.original_filename)].includes(name))
    const numbered = position !== undefined ? items.find(item => item.position === Number(position)) : undefined
    const item = single ?? (position !== undefined
      ? (byName.some(match => match !== numbered) ? undefined : numbered)
      : byName.length === 1 ? byName[0] : undefined)
    return { file, item }
  }), items)
}

export function pairManualImagesByOrder(rows: ManualImageRow[], items: PhasedReviewItem[]) {
  return [...rows].sort((a, b) => a.file.name.localeCompare(b.file.name, 'vi', { numeric: true }))
    .map((row, index) => ({ ...row, item: items.find(item => item.position === index + 1) }))
}

export function validateManualImages(rows: ManualImageRow[], items: PhasedReviewItem[]) {
  const current = new Map(items.map(item => [item.job_id, item]))
  const counts = new Map<string, number>()
  for (const { item } of rows) if (item) counts.set(item.job_id, (counts.get(item.job_id) ?? 0) + 1)
  return rows.map(row => {
    const { item } = row
    const target = item && current.get(item.job_id)
    const error = !item ? 'Chưa chọn sản phẩm · bỏ qua.'
      : !target ? 'Sản phẩm không còn trong lô.'
      : counts.get(item.job_id)! > 1 ? 'Có nhiều ảnh cùng khớp sản phẩm.'
      : target.clips_started || !target.can_upload_manual ? target.manual_upload_block_reason || 'Không thể tải ảnh cho sản phẩm này.'
      : item.current_asset_id !== target.current_asset_id ? 'Phiên bản ảnh đã đổi. Chọn lại sản phẩm.' : ''
    return { ...row, error }
  })
}

export async function manualImageAspectWarning(file: File) {
  try {
    const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' })
    try { return bitmap.width * 16 !== bitmap.height * 9 }
    finally { bitmap.close() }
  } catch {
    return null // Some valid images can only be measured by the server.
  }
}
