import { useId, useRef, useState } from 'react'
import { Button } from '../components/ui/button'
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogTitle, DialogTrigger } from '../components/ui/dialog'

/** A local editing buffer: only explicit Save updates the existing form field. */
export function AutoBatchPromptEditor({ label, value, onChange, disabled, placeholder }: {
  label: string; value: string; onChange: (value: string) => void; disabled: boolean; placeholder?: string
}) {
  const id = useId()
  const editor = useRef<HTMLTextAreaElement>(null)
  const [open, setOpen] = useState(false)
  const [buffer, setBuffer] = useState('')
  return <div className="auto-batch-prompt">
    <label htmlFor={id}>{label}<textarea id={id} rows={3} required disabled={disabled} value={value} placeholder={placeholder} onChange={e => onChange(e.target.value)} /></label>
    <Dialog open={open} onOpenChange={next => { if (next) setBuffer(value); setOpen(next) }}>
      <DialogTrigger asChild><Button type="button" variant="outline" disabled={disabled} aria-label={`Mở rộng ${label}`}>Mở rộng</Button></DialogTrigger>
      <DialogContent className="auto-batch-prompt-dialog" showCloseButton={false}
        onOpenAutoFocus={e => { e.preventDefault(); editor.current?.focus() }}
        onInteractOutside={e => e.preventDefault()}>
        <div className="auto-batch-dialog-heading"><DialogTitle>{label}</DialogTitle><DialogClose asChild><Button type="button" variant="ghost" aria-label="Đóng trình sửa prompt">×</Button></DialogClose></div>
        <DialogDescription>Chỉnh sửa nội dung, rồi bấm Lưu prompt. Hủy hoặc Esc sẽ giữ nội dung trước khi mở.</DialogDescription>
        <textarea ref={editor} aria-label={`Nội dung ${label}`} value={buffer} onChange={e => setBuffer(e.target.value)} disabled={disabled} />
        <div className="auto-batch-dialog-actions"><DialogClose asChild><Button type="button" variant="outline">Hủy</Button></DialogClose><Button type="button" disabled={disabled} onClick={() => { onChange(buffer); setOpen(false) }}>Lưu prompt</Button></div>
      </DialogContent>
    </Dialog>
  </div>
}
