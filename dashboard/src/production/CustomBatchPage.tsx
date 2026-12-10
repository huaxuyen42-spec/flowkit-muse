import type { BatchGroup } from './batchCenterHelpers'
import { cloneCustomRows } from './batchCenterHelpers'
import { FlowProjectSelect } from './FlowProjectSelect'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { fetchAPI } from '../api/client'
import { presetAPI } from './presetApi'
import { DEFAULT_VIDEO_MODEL } from './api'
import { VideoModelSelect } from './ProductionPages'
import type { FlowTarget, CustomDefaults, CustomJobDraft, MaterialOption, ProductionBulkResult, ProductionPreset, ProjectOption } from './types'
import { applyCustomPreset, CUSTOM_STORAGE_KEY, duplicateCustomJob, newCustomJob, parseCustomJson, recoveryValue, validateCustomJobs } from './customBatchHelpers'
import { useUiConfig } from './uiConfigContext'
import './production.css'

const initialDefaults: CustomDefaults = { flowkit_project_id: '', orientation: 'HORIZONTAL', material: 'realistic', image_prompt: '', clip_prompts: ['', ''], applied_preset: null, video_model_key: DEFAULT_VIDEO_MODEL }
/** The batch-level video model is copied into every job (the backend also accepts one per job). */
export const bulkBody = (jobs: CustomJobDraft[], videoModelKey: string = DEFAULT_VIDEO_MODEL) => ({ jobs: jobs.map(job => ({
  client_row_id: job.client_row_id, name: job.name.trim(), flowkit_project_id: job.flowkit_project_id, ...(job.flow_target !== undefined ? { flow_target: job.flow_target } : {}),
  orientation: job.orientation, material: job.material, image_prompt: job.image_prompt.trim(), video_model_key: videoModelKey,
  clips: job.clip_prompts.map((prompt, index) => ({ position: index + 1, prompt: prompt.trim() })),
  preset_id: job.preset_id || null, preset_name_at_creation: job.preset_name_at_creation || null,
  preset_kol_asset_id: job.preset_kol_asset_id || null,
})) })

export function ProductionBulkChooserPage() {
  const { modes } = useUiConfig()
  return <div className="production"><div className="production-heading"><div><h1>Tạo nhiều video</h1><p>Chọn cách chuẩn bị các video nháp.</p></div><Button asChild variant="outline"><Link to="/production">Sản xuất</Link></Button></div><div className="production-grid">
    {modes.includes('AUTO') && <Link className="production-card" to="/production/bulk/auto"><h2>Tự động</h2><p>Nhanh cho nhiều sản phẩm dùng chung prompt/cấu trúc.</p></Link>}
    {modes.includes('CUSTOM') && <Link className="production-card" to="/production/bulk/custom"><h2>Tùy chỉnh</h2><p>Chỉnh riêng ảnh, prompt và số clip cho từng video.</p></Link>}
    {modes.includes('PHASED') && <Link className="production-card" to="/production/bulk/phased"><h2>Theo giai đoạn</h2><p>Tạo ảnh cả lô trước, duyệt hoặc tạo lại từng ảnh rồi mới sang bước tạo clip.</p></Link>}
    {modes.includes('HYBRID') && <Link className="production-card" to="/production/bulk/hybrid"><h2>Hybrid — Flow + Google Vids</h2><p>Như Theo giai đoạn nhưng clip sẽ do Google Vids tạo từ ảnh đã chốt. Bản này mới hỗ trợ đến bước quản lý ảnh.</p></Link>}
    {modes.includes('MUSE') && <Link className="production-card" to="/production/bulk/muse"><h2>Flow x Muse</h2><p>Như Theo giai đoạn: ảnh tạo bằng Google Flow, clip do Muse tạo từ ảnh đã chốt. Nhiều tài khoản Muse chạy song song để xong lô nhanh nhất.</p></Link>}
  </div></div>
}

export function CustomJobCard({ job, index, projects, materials, onChange, onMove, onDuplicate, onRemove, onProject, onPending, onTarget, disabled }: { job: CustomJobDraft; index: number; projects: ProjectOption[]; materials: MaterialOption[]; onChange: (job: CustomJobDraft) => void; onMove: (delta: number) => void; onDuplicate: () => void; onRemove: () => void; onProject?: (project: ProjectOption) => void; onPending?: (value: boolean) => void; onTarget?: (project: string, binding: FlowTarget | null) => void; disabled?: boolean }) {
  const setClips = (count: number) => onChange({ ...job, clip_prompts: Array.from({ length: count }, (_, i) => job.clip_prompts[i] || '') })
  return <article className="production-card custom-job" id={`custom-job-${index + 1}`}><div className="production-heading"><h2>JOB {String(index + 1).padStart(2, '0')}</h2><div className="production-actions"><Button variant="outline" disabled={!index} onClick={() => onMove(-1)}>Lên</Button><Button variant="outline" onClick={() => onMove(1)}>Xuống</Button><Button variant="outline" onClick={onDuplicate}>Nhân bản</Button><Button variant="outline" onClick={onRemove}>Xóa</Button></div></div>
    <div className="production-grid"><label>Tên video<input value={job.name} onChange={e => onChange({ ...job, name: e.target.value })} /></label><FlowProjectSelect projects={projects} value={job.flowkit_project_id} binding={job.flow_target} disabled={disabled} onPending={onPending} onProject={onProject || (() => {})} onChange={(id, binding) => onTarget ? onTarget(id, binding) : onChange({ ...job, flowkit_project_id: id, flow_target: binding })} /><label>Khung hình<select value={job.orientation} onChange={e => onChange({ ...job, orientation: e.target.value })}><option value="HORIZONTAL">Ngang</option><option value="VERTICAL">Dọc</option></select></label><label>Phong cách<select value={job.material} onChange={e => onChange({ ...job, material: e.target.value })}>{materials.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label></div>
    <label>Ảnh tham chiếu<input type="file" accept="image/png,image/jpeg,image/webp" multiple onChange={e => onChange({ ...job, files: Array.from(e.target.files || []) })} /></label>{job.files.length > 0 && <div className="production-references">{job.files.map((file, i) => <div key={`${file.name}-${i}`}><span>{file.name}</span><Button variant="outline" onClick={() => onChange({ ...job, files: job.files.filter((_, n) => n !== i) })}>Bỏ ảnh</Button></div>)}</div>}
    <label>Prompt tạo ảnh<textarea value={job.image_prompt} onChange={e => onChange({ ...job, image_prompt: e.target.value })} /></label><label>Số clip<select value={job.clip_prompts.length} onChange={e => setClips(Number(e.target.value))}>{[1,2,3,4,5].map(n => <option key={n}>{n}</option>)}</select></label>
    {job.clip_prompts.map((prompt, i) => <label key={i}>Clip Prompt {i + 1}<textarea value={prompt} onChange={e => { const prompts = [...job.clip_prompts]; prompts[i] = e.target.value; onChange({ ...job, clip_prompts: prompts }) }} /></label>)}
  </article>
}

export function CustomBatchPage() {
  const navigate = useNavigate(), keyRef = useRef<string | null>(null)
  const [defaults, setDefaults] = useState(initialDefaults), [jobs, setJobs] = useState<CustomJobDraft[]>(() => [newCustomJob(initialDefaults)])
  const [projects, setProjects] = useState<ProjectOption[]>([]), [materials, setMaterials] = useState<MaterialOption[]>([])
  const [presets, setPresets] = useState<ProductionPreset[]>([]), [selectedPresetId, setSelectedPresetId] = useState(''), [presetError, setPresetError] = useState('')
  const [jsonText, setJsonText] = useState(''), [jsonOpen, setJsonOpen] = useState(false), [message, setMessage] = useState(''), [busy, setBusy] = useState(false), [created, setCreated] = useState(0)
  const errors = useMemo(() => validateCustomJobs(jobs), [jobs])
  useEffect(() => { Promise.all([fetchAPI<ProjectOption[]>('/api/projects'), fetchAPI<MaterialOption[]>('/api/materials')]).then(([ps, ms]) => { const active = ps.filter(p => p.status === 'ACTIVE'); setProjects(active); setMaterials(ms); setDefaults(value => ({ ...value, material: ms.some(m => m.id === value.material) ? value.material : ms[0]?.id || 'realistic' })) }).catch(() => setMessage('Chưa tải được project hoặc phong cách.')); presetAPI.list(false).then(setPresets).catch(() => setPresetError('Chưa tải được danh sách preset. Custom Batch vẫn dùng được.')) }, [])
  useEffect(() => {
    const query = new URLSearchParams(window.location.search), clone = query.get('clone'), kind = query.get('cloneKind')
    if (clone && (kind === 'CUSTOM' || kind === 'LEGACY')) {
      setBusy(true)
      fetchAPI<BatchGroup>(`/api/production/batch-center/${kind}/${encodeURIComponent(clone)}`).then(group => {
        if (!group.summary.can_clone || !group.configs.length) throw new Error('Nhóm này chưa hỗ trợ sao chép cấu hình an toàn.')
        const configs = group.configs
        setDefaults({ ...initialDefaults, video_model_key: configs[0].video_model_key || DEFAULT_VIDEO_MODEL })
        setJobs(cloneCustomRows(configs))
        keyRef.current = null
        setMessage('Bản nháp độc lập, chưa lưu hoặc tạo media. Chọn lại Project và upload ảnh Ref/KOL; không kế thừa asset hoặc preset cũ.')
        navigate('/production/bulk/custom', { replace: true })
      }).catch(error => setMessage(error instanceof Error ? error.message : 'Không đọc được cấu hình.')).finally(() => setBusy(false))
      return
    }
    const stored = localStorage.getItem(CUSTOM_STORAGE_KEY); if (!stored) return; try { const value = JSON.parse(stored); if (value.version === 2 && Date.now() - value.saved_at < 7 * 86400000 && window.confirm('Khôi phục bản chưa lưu?')) { setDefaults({ ...initialDefaults, ...value.defaults }); setJobs(value.jobs.map((job: CustomJobDraft) => ({ ...job, files: [] }))); setMessage('Đã khôi phục snapshot và nội dung. Ảnh sản phẩm cần được chọn lại.') } } catch { localStorage.removeItem(CUSTOM_STORAGE_KEY) } }, [])
  useEffect(() => { localStorage.setItem(CUSTOM_STORAGE_KEY, recoveryValue(defaults, jobs)); keyRef.current = null }, [defaults, jobs])
  const update = (index: number, job: CustomJobDraft) => setJobs(value => value.map((item, i) => i === index ? job : item))
  const move = (index: number, delta: number) => setJobs(value => { const target = index + delta; if (target < 0 || target >= value.length) return value; const next = [...value]; [next[index], next[target]] = [next[target], next[index]]; return next })
  const remove = (index: number) => { const job = jobs[index]; const populated = job.name || job.image_prompt || job.files.length || job.clip_prompts.some(Boolean); if (populated && !window.confirm('Xóa video này và nội dung chưa lưu?')) return; setJobs(value => value.filter((_, i) => i !== index)) }
  const importJson = () => { try { const imported = parseCustomJson(jsonText, defaults); setJobs(imported); setJsonOpen(false); setMessage(`Đã xem trước ${imported.length} video. Chưa có job nào được tạo.`) } catch (error) { setMessage(error instanceof Error ? error.message : 'JSON không hợp lệ.') } }
  const applySelectedPreset = async () => {
    if (!selectedPresetId) return
    const hasWork = jobs.some(job => job.name.trim() || job.image_prompt.trim() || job.files.length || job.clip_prompts.some(prompt => prompt.trim()))
    if (hasWork && !window.confirm('Áp dụng preset chỉ thay common defaults cho job mới. Các job và ảnh sản phẩm hiện có được giữ nguyên. Tiếp tục?')) return
    setPresetError('')
    try {
      const preset = await presetAPI.get(selectedPresetId)
      if (preset.archived_at) throw new Error('Preset đã lưu trữ và không thể áp dụng.')
      if (preset.kol_enabled && !preset.kol_asset) throw new Error('KOL của preset không còn khả dụng.')
      setDefaults(current => ({ ...current, ...applyCustomPreset(preset) }))
      setMessage(`Đã áp dụng snapshot preset “${preset.name}” làm common defaults. Các job hiện có không đổi.`)
    } catch (error) { setPresetError(error instanceof Error ? error.message : 'Không thể áp dụng preset.') }
  }
  const clear = () => { if (!window.confirm('Chỉ xóa nội dung Custom Batch đang nhập?')) return; localStorage.removeItem(CUSTOM_STORAGE_KEY); setDefaults(initialDefaults); setJobs([newCustomJob(initialDefaults)]); setSelectedPresetId(''); setMessage('Đã xóa bản nháp đang nhập.') }
  const save = async () => { if (errors.length) { setMessage('Hãy sửa các lỗi bên dưới trước khi lưu.'); return } if (!window.confirm(`${jobs.length} video sẽ được tạo dưới dạng bản nháp.\nChưa có ảnh hoặc video nào được tạo.`)) return; setBusy(true); const key = keyRef.current || crypto.randomUUID(); keyRef.current = key; try { const result = await fetchAPI<ProductionBulkResult>('/api/production/jobs/bulk', { method: 'POST', headers: { 'Idempotency-Key': key }, body: JSON.stringify(bulkBody(jobs, defaults.video_model_key)) }); for (const mapping of result.jobs) { const row = jobs.find(job => job.client_row_id === mapping.client_row_id); if (row?.files.length) { const body = new FormData(); row.files.forEach(file => body.append('files', file)); await fetchAPI(`/api/production/jobs/${mapping.job.id}/references`, { method: 'POST', body }) } } localStorage.removeItem(CUSTOM_STORAGE_KEY); setCreated(result.jobs.length); setMessage(`Đã tạo ${result.jobs.length} job nháp.`) } catch (error) { setMessage(error instanceof Error ? error.message : 'Không thể lưu bản nháp.'); } finally { setBusy(false) } }
  return <div className="production"><div className="production-heading"><div><h1>Custom Batch</h1><p>Tùy chỉnh riêng từng video. Tối đa 100 video mỗi lần lưu.</p></div><Button asChild variant="outline"><Link to="/production/bulk">Đổi chế độ</Link></Button></div>
    <section className="production-card"><h2>Preset</h2><p>Chọn preset không thay đổi biểu mẫu. Nhấn Áp dụng để chụp snapshot làm common defaults cho các job thêm sau đó.</p><div className="production-actions"><select aria-label="Preset" value={selectedPresetId} onChange={e => setSelectedPresetId(e.target.value)}><option value="">Chọn preset...</option>{presets.map(preset => <option key={preset.id} value={preset.id}>{preset.name}</option>)}</select><Button disabled={!selectedPresetId} onClick={applySelectedPreset}>Áp dụng preset</Button></div>{presetError && <p className="production-error">{presetError}</p>}{!presetError && !presets.length && <p>Chưa có preset hoạt động. Custom Batch vẫn dùng được.</p>}</section>
    <section className="production-card"><h2>Common Defaults</h2><p>Chỉ video mới nhận snapshot hiện tại; video đã chỉnh, thứ tự và Ref A không bị ghi đè.</p>{defaults.applied_preset && <p>Đang dùng snapshot: <strong>{defaults.applied_preset.preset_name_at_creation}</strong> · KOL: {defaults.applied_preset.preset_kol_asset_id ? 'Có' : 'Không'}</p>}<div className="production-grid"><FlowProjectSelect onPending={setBusy} projects={projects} value={defaults.flowkit_project_id} binding={defaults.flow_target} disabled={busy} onProject={p => setProjects(current => [...current.filter(item => item.id !== p.id), p])} onChange={(id, binding) => setDefaults(current => ({ ...current, flowkit_project_id: id, flow_target: binding }))} /><label>Khung hình<select value={defaults.orientation} onChange={e => setDefaults({ ...defaults, orientation: e.target.value })}><option value="HORIZONTAL">Ngang</option><option value="VERTICAL">Dọc</option></select></label><label>Phong cách<select value={defaults.material} onChange={e => setDefaults({ ...defaults, material: e.target.value })}>{materials.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label><label>Số clip mặc định<select value={defaults.clip_prompts.length} onChange={e => setDefaults({ ...defaults, clip_prompts: Array.from({ length: Number(e.target.value) }, (_, i) => defaults.clip_prompts[i] || '') })}>{[1,2,3,4,5].map(n => <option key={n}>{n}</option>)}</select></label><VideoModelSelect value={defaults.video_model_key} hint="Áp dụng cho tất cả video trong lần lưu này." onChange={value => value && setDefaults(current => ({ ...current, video_model_key: value }))} /></div><label>Prompt tạo ảnh mặc định<textarea value={defaults.image_prompt} onChange={e => setDefaults({ ...defaults, image_prompt: e.target.value })} /></label>{defaults.clip_prompts.map((prompt, index) => <label key={index}>Clip Prompt mặc định {index + 1}<textarea value={prompt} onChange={e => { const clips = [...defaults.clip_prompts]; clips[index] = e.target.value; setDefaults({ ...defaults, clip_prompts: clips }) }} /></label>)}</section>
    {jobs.map((job, index) => <CustomJobCard key={job.client_row_id} job={job} index={index} projects={projects} materials={materials} disabled={busy} onPending={setBusy} onTarget={(id, binding) => setJobs(current => current.map(row => row.client_row_id === job.client_row_id ? { ...row, flowkit_project_id: id, flow_target: binding } : row))} onProject={p => setProjects(current => [...current.filter(item => item.id !== p.id), p])} onChange={value => update(index, value)} onMove={delta => move(index, delta)} onDuplicate={() => setJobs(value => [...value.slice(0,index+1), duplicateCustomJob(job), ...value.slice(index+1)])} onRemove={() => remove(index)} />)}
    <div className="production-actions custom-batch-actions"><Button variant="outline" disabled={jobs.length >= 100} onClick={() => setJobs(value => [...value, newCustomJob(defaults)])}>+ Thêm video</Button><Button variant="outline" onClick={() => setJsonOpen(value => !value)}>Dán JSON</Button><Button variant="outline" onClick={clear}>Xóa bản nháp đang nhập</Button></div>
    {jsonOpen && <section className="production-card"><h2>Dán JSON</h2><p>Chỉ nhận name, image_prompt, clip_prompts và các trường mặc định tùy chọn. Không nhận đường dẫn, URL hay trạng thái hệ thống.</p><textarea aria-label="JSON Custom Batch" value={jsonText} onChange={e => setJsonText(e.target.value)} /><Button onClick={importJson}>Kiểm tra và xem trước</Button></section>}
    <section className="production-card"><h2>Validation summary</h2>{errors.length ? <ul role="alert">{errors.map((error, i) => <li key={i}>{error}</li>)}</ul> : <p>{jobs.length} video hợp lệ. Chưa có media nào được tạo.</p>}{message && <div className="production-notice" role="status">{message}</div>}{created > 0 ? <Button onClick={() => navigate('/production')}>Xem trong Sản xuất</Button> : <Button disabled={busy || !!errors.length} onClick={() => void save()}>{busy ? 'Đang lưu…' : 'Lưu tất cả bản nháp'}</Button>}</section>
  </div>
}
