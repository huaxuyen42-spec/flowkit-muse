import { useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { phasedAPI } from './api'
import { apiFailure } from './autoBatchHelpers'
import type { PromptJSONDocument, PromptJSONPreview } from './types'

/** Explicit preview/apply only. An unanswered apply is reconciled by receipt, never resent automatically. */
export function PromptJSONPanel({ batchId, jobIds, total, prompted, disabled, onApplied, onExported }: {
  batchId: string; jobIds: string[]; total: number; prompted: number; disabled: boolean; onApplied: () => Promise<void>
  onExported?: () => Promise<void>
}) {
  const slot = `flowkit.promptJSON.pending.${batchId}`
  const draftSlot = `flowkit.promptJSON.draft.${batchId}`
  const [text, setText] = useState(() => {
    try { return localStorage.getItem(draftSlot) || '' } catch { return '' }
  })
  const [open, setOpen] = useState(!!text), [draftError, setDraftError] = useState('')
  const [preview, setPreview] = useState<PromptJSONPreview | null>(null)
  const [document, setDocument] = useState<PromptJSONDocument | null>(null)
  const [busy, setBusy] = useState(false), [message, setMessage] = useState('')
  const [pending, setPending] = useState<string | null>(() => {
    try { return JSON.parse(localStorage.getItem(slot) || 'null')?.key || null }
    catch { return null }
  })
  const [canRetry, setCanRetry] = useState(false)
  const submitting = useRef(false)
  async function exportAI() {
    if (disabled || busy || !jobIds.length) return
    setBusy(true); setMessage('')
    try {
      const pack = await phasedAPI.exportAI(batchId, jobIds)
      const url = URL.createObjectURL(pack.blob)
      const anchor = window.document.createElement('a')
      anchor.href = url; anchor.download = pack.filename
      window.document.body.appendChild(anchor); anchor.click(); anchor.remove(); URL.revokeObjectURL(url)
      setMessage(`Đã xuất ${pack.included} ảnh và manifest.json.${pack.skipped ? ` Bỏ qua job: ${pack.skipped}` : ''}`)
      void onExported?.()
    } catch { setMessage('Không xuất được gói AI. Kiểm tra ảnh local và trạng thái job rồi thử lại.') }
    finally { setBusy(false) }
  }
  async function check() {
    if (disabled || busy || pending) return
    setBusy(true); setPreview(null); setDocument(null); setMessage('')
    try {
      const value = JSON.parse(text) as PromptJSONDocument
      const result = await phasedAPI.previewJSON(batchId, value)
      setDocument(value); setPreview(result)
    } catch { setMessage('JSON không hợp lệ hoặc manifest không thuộc lô này. Dùng schema 1.0 và ID do FlowKit cấp.') }
    finally { setBusy(false) }
  }
  async function reconcile(key: string) {
    const state = await phasedAPI.jsonReceipt(batchId, key)
    if (state.applied) {
      localStorage.removeItem(slot); setPending(null); setPreview(null)
      setCanRetry(false)
      setMessage(`Đã lưu prompt cho ${state.receipt!.applied_job_ids.length} sản phẩm. Chưa chạy generation.`)
      await onApplied()
    } else {
      setCanRetry(true)
      setMessage('Chưa có receipt đã lưu. Có thể gửi lại đúng nội dung với cùng khóa; backend không tạo clip trùng.')
    }
  }
  async function apply() {
    if (disabled || busy || submitting.current || pending || !preview?.valid || !document) return
    const key = crypto.randomUUID()
    const body = { document, preview_fingerprint: preview.preview_fingerprint, confirmed: true as const }
    try { localStorage.setItem(slot, JSON.stringify({ key, body })) }
    catch { setMessage('Không lưu được khóa đối soát. Chưa gửi yêu cầu áp dụng.'); return }
    submitting.current = true
    setPending(key); setBusy(true)
    try {
      await phasedAPI.applyJSON(batchId, body, key)
      await reconcile(key)
    } catch (error) { await applyFailure(error, key) }
    finally { setBusy(false); submitting.current = false }
  }
  async function applyFailure(error: unknown, key: string) {
    const { status } = apiFailure(error)
    if (status && status >= 400 && status < 500 && status !== 408 && status !== 429) {
      localStorage.removeItem(slot); setPending(null); setCanRetry(false); setPreview(null)
      setMessage('Backend từ chối áp dụng. Dữ liệu chưa được ghi; kiểm tra và xem trước lại.')
      return
    }
    setMessage('Chưa xác nhận kết quả áp dụng. Bấm Kiểm tra kết quả; không gửi lại ngay.')
    try { await reconcile(key) } catch { /* Keep the durable pending key for explicit reconciliation. */ }
  }
  async function retrySame() {
    if (disabled || busy || submitting.current || !pending || !canRetry) return
    submitting.current = true; setBusy(true); setCanRetry(false)
    try {
      const saved = JSON.parse(localStorage.getItem(slot) || 'null')
      if (!saved?.body || saved.key !== pending) throw new Error('Pending request unavailable')
      const state = await phasedAPI.jsonReceipt(batchId, pending)
      if (!state.applied) await phasedAPI.applyJSON(batchId, saved.body, pending)
      await reconcile(pending)
    } catch (error) { await applyFailure(error, pending) }
    finally { submitting.current = false; setBusy(false) }
  }
  async function checkResult() {
    if (!pending || busy) return
    setBusy(true)
    try { await reconcile(pending) }
    catch { setMessage('Chưa đọc được receipt. Giữ khóa đối soát và thử kiểm tra lại sau.') }
    finally { setBusy(false) }
  }
  return <section aria-label="JSON video" className="production-card">
    <p>Prompt video: {prompted}/{total} sản phẩm đã có · {total - prompted} sản phẩm còn thiếu. Import không tạo video.</p>
    <div className="production-actions">
      <Button type="button" variant="outline" disabled={disabled || busy || !jobIds.length} onClick={() => void exportAI()}>Xuất gói ảnh cho AI</Button>
      <Button type="button" variant="outline" disabled={disabled || busy} onClick={() => setOpen(!open)}>Nhập JSON video</Button>
    </div>
    {pending && <div role="status">Có yêu cầu áp dụng cần đối soát. <Button type="button" disabled={busy} onClick={() => void checkResult()}>Kiểm tra kết quả</Button>
      {canRetry && <Button type="button" disabled={disabled || busy} onClick={() => void retrySame()}>Gửi lại cùng khóa</Button>}</div>}
    {open && <>
      <p>Dán JSON schema 1.0 với batch_manifest_id từ manifest.json. Khuyến nghị 3 clip/sản phẩm; hỗ trợ 1–5 clip, tối đa 8000 ký tự/prompt. Không tự chạy video.</p>
      <p>JSON nháp được giữ trên trình duyệt này theo từng lô, kể cả khi đóng hoặc tải lại. Cần kiểm tra lại trước khi áp dụng.</p>
      <label>JSON prompt video<textarea rows={10} value={text} disabled={disabled || busy || !!pending}
        onChange={event => {
          const value = event.target.value
          setText(value); setPreview(null); setDocument(null)
          try {
            if (value) localStorage.setItem(draftSlot, value)
            else localStorage.removeItem(draftSlot)
            setDraftError('')
          } catch { setDraftError('Không lưu được JSON nháp trên trình duyệt. Sao chép nội dung trước khi đóng hoặc tải lại.') }
        }} /></label>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" disabled={disabled || busy || !!pending || !text.trim()} onClick={() => void check()}>Kiểm tra &amp; xem trước</Button>
        {preview && <Button type="button" disabled={disabled || busy || !!pending || !preview.valid} onClick={() => void apply()}>Áp dụng prompt</Button>}
      </div>
      {preview && <>
        <table><caption>Ánh xạ ảnh → job → prompt</caption><thead><tr><th>Mã</th><th>Ảnh / sản phẩm</th><th>Prompt</th><th>Kết quả</th></tr></thead>
          <tbody>{preview.products.map((product, index) => <tr key={`${product.item_key}-${index}`}>
            <td>{product.item_key}</td><td>{product.selected_asset_id && <img width={80} src={`/api/production/assets/${product.selected_asset_id}/file`} alt={product.product_name || product.item_key} />}<div>{product.product_name}</div><small>{product.job_id}</small></td>
            <td>{product.clips.length} clip{product.clips.map(clip => <p key={clip.position}>{clip.position}. {clip.prompt}</p>)}</td>
            <td>{product.error || 'Khớp · đủ điều kiện'}</td></tr>)}</tbody></table>
        <p>Còn thiếu trong manifest: {preview.missing.map(item => `${item.item_key} (${item.product_name})`).join(', ') || 'Không'}. Không tự điền prompt thay thế.</p>
      </>}
    </>}
    {draftError && <p role="alert">{draftError}</p>}
    {message && <p role="status">{message}</p>}
  </section>
}
