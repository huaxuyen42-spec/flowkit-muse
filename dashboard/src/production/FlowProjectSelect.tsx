import { useEffect, useState } from 'react'
import { Button } from '../components/ui/button'
import { fetchAPI } from '../api/client'
import type { FlowTarget, ProjectOption } from './types'
import { projectDisplayName, targetKey } from './flowTargetHelpers'

interface FlowTab { binding: FlowTarget; name: string; url: string; account_verified?: boolean }

const accountUnverified = (tab: FlowTab) => tab.account_verified === false || Boolean(tab.binding.selected_url)

export function FlowProjectSelect({ projects, value, binding, disabled, onChange, onProject, onPending }: {
  projects: ProjectOption[]; value: string; binding?: FlowTarget | null; disabled?: boolean
  onChange: (project: string, binding: FlowTarget | null) => void
  onProject: (project: ProjectOption) => void
  onPending?: (pending: boolean) => void
}) {
  const [tabs, setTabs] = useState<FlowTab[]>([]), [busy, setBusy] = useState(false), [error, setError] = useState('')
  const [loaded, setLoaded] = useState(false)
  // Discovery only: never replace an existing/restored target automatically.
  useEffect(() => {
    let active = true
    fetchAPI<{ tabs: FlowTab[]; errors: string[] }>('/api/production/flow-tabs')
      .then(result => { if (active) { setTabs(result.tabs); setError(result.errors.join(' · ')) } })
      .catch(() => { if (active) setError('Không đọc được danh sách tab. Lựa chọn đã lưu vẫn được giữ nguyên.') })
      .finally(() => { if (active) setLoaded(true) })
    return () => { active = false }
  }, [])
  const selectedKey = binding ? targetKey(binding) : value
  async function refresh() {
    setBusy(true); onPending?.(true); setError('')
    try {
      const result = await fetchAPI<{ tabs: FlowTab[]; errors: string[] }>('/api/production/flow-tabs')
      setTabs(result.tabs); setLoaded(true); setError(result.errors.join(' · '))
    } catch { setError('Không đọc được danh sách tab. Lựa chọn đã lưu vẫn được giữ nguyên.') }
    finally { setBusy(false); onPending?.(false) }
  }
  async function choose(key: string) {
    if (!key.startsWith('tab:')) { onChange(key, null); return }
    const tab = tabs.find(item => targetKey(item.binding) === key)
    if (!tab) return
    setBusy(true); onPending?.(true); setError('')
    try {
      const result = await fetchAPI<{ project: ProjectOption; binding: FlowTarget }>('/api/production/flow-tabs/select', {
        method: 'POST', body: JSON.stringify(tab.binding),
      })
      onProject(result.project); onChange(result.project.id, result.binding)
    } catch { setError('Tab không còn hợp lệ hoặc chưa xác minh được kết nối. Làm mới và chọn lại; chưa đổi đích đã lưu.') }
    finally { setBusy(false); onPending?.(false) }
  }
  return <div><label>Flow project<select aria-label="Flow project" required disabled={disabled || busy} value={selectedKey} onChange={e => void choose(e.target.value)}>
    <option value="">{loaded ? 'Chọn tab Google Flow' : 'Đang tải tab Google Flow…'}</option>
    {binding && !tabs.some(tab => targetKey(tab.binding) === selectedKey) && <option value={selectedKey}>{projectDisplayName(projects.find(p => p.id === value)?.name)}</option>}
    <optgroup label="Tab Google Flow đang mở">{tabs.map(tab => <option key={targetKey(tab.binding)} value={targetKey(tab.binding)}>{projectDisplayName(tab.name)}{accountUnverified(tab) ? ' — Account chưa xác minh (được phép có điều kiện)' : ''}</option>)}</optgroup>
    <optgroup label="Project đã lưu (không khóa tab)">{projects.map(project => <option key={project.id} value={project.id}>{projectDisplayName(project.name)}</option>)}</optgroup>
  </select></label>
    <Button type="button" variant="outline" size="sm" aria-label={busy ? 'Đang kiểm tra…' : 'Làm mới danh sách tab Flow'} disabled={disabled || busy || !loaded} onClick={() => void refresh()}>{busy ? 'Đang kiểm tra…' : 'Làm mới'}</Button>
    {binding && <small>Chỉ dùng tab đã chọn; đóng tab hoặc đổi kết nối sẽ dừng submit.</small>}
    {binding?.selected_url && <p role="alert">Account chưa xác minh (được phép có điều kiện, không phải đã xác minh account): chỉ khóa đúng URL project, tab và phiên kết nối. Đổi account trong cùng tab mà URL không đổi có thể không được phát hiện. Không đổi account khi đang chạy.</p>}
    {binding && loaded && !tabs.some(tab => targetKey(tab.binding) === selectedKey) && <p role="alert">Tab đã chọn không còn trong danh sách. Đích đã lưu vẫn được giữ; hãy kiểm tra lại.</p>}
    {binding && binding.project_id !== value && <p role="alert">Project và tab đã lưu không khớp. Chọn lại đích trước khi lưu.</p>}
    {loaded && !tabs.length && <p>Không có tab Project hợp lệ (/u/N/ hoặc /project/ khi opt-in explicit-tab bật). Mở Project trong Chrome đã kết nối rồi làm mới.</p>}
    {error && <p role="alert">{error}</p>}
  </div>
}
