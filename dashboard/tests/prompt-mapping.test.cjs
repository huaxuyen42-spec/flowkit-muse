/* Task 1: execute actual page handlers and serializers offline, without browser/network. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (module, filename) => {
  module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  } }).outputText, filename)
}
const api = require('../src/production/api.ts')
const helpers = require('../src/production/autoBatchHelpers.ts')
const { cloneBatchDraft } = require('../src/production/batchCenterHelpers.ts')

function mount({ mode = 'PHASED', batch = null, localDraft = null } = {}) {
  const states = [], refs = [], effects = [], writes = []
  let cursor, refCursor, first = true, tree
  const storage = new Map()
  const draftKey = `flowkit.production.${mode === 'PHASED' ? 'phasedBatch' : 'autoBatch'}.draft.v1`
  if (localDraft) storage.set(draftKey, JSON.stringify(localDraft))
  const react = {
    useState(initial) {
      const index = cursor++
      if (first) states[index] = typeof initial === 'function' ? initial() : initial
      return [states[index], value => { states[index] = typeof value === 'function' ? value(states[index]) : value }]
    },
    useRef(initial) {
      const index = refCursor++
      if (first) refs[index] = { current: initial }
      return refs[index]
    },
    useCallback: fn => fn,
    useEffect: fn => { if (first) effects.push(fn) },
  }
  const jsx = (type, props) => ({ type, props })
  const inert = new Proxy({}, { get: (_, key) => key })
  const fetchAPI = async url => {
    if (url === '/api/projects') return [{ id: 'project', name: 'Project', status: 'ACTIVE' }]
    if (url === '/api/materials') return [{ id: 'realistic', name: 'Realistic' }]
    if (url.endsWith('/draft-edit')) return { editable: true, batch, revision: 'revision' }
    throw new Error(`Unexpected API: ${url}`)
  }
  const fakeAPI = { ...api, inputBatchAPI: { ...api.inputBatchAPI,
    get: async () => batch,
    create: async draft => { writes.push(api.inputBatchBody(draft)); throw new Error('offline stop after serialization') },
  } }
  const baseFetch = fetchAPI
  const pageFetch = async url => url.endsWith('/materialization-status')
    ? { batch_id: batch.id, state: batch.materialized_at ? 'MATERIALIZED' : 'NOT_MATERIALIZED', batch }
    : baseFetch(url)
  const module = { exports: {} }
  const source = fs.readFileSync(path.join(__dirname, '../src/production/AutoBatchPage.tsx'), 'utf8')
  const code = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText
  const window = { location: { search: batch ? `?plan=${batch.id}` : '' }, addEventListener() {}, removeEventListener() {} }
  vm.runInNewContext(code, { exports: module.exports, module, URLSearchParams, window, structuredClone,
    localStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
    setTimeout: () => 1, clearTimeout() {},
    require(name) {
      if (name === 'react') return react
      if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
      if (name === 'react-router-dom') return { Link: 'Link', useNavigate: () => () => {}, useSearchParams: () => [new URLSearchParams(window.location.search), () => {}] }
      if (name === './api') return fakeAPI
      if (name === '../api/client') return { fetchAPI: pageFetch }
      if (name === './autoBatchHelpers') return helpers
      if (name === './autoBatchIdempotency') return { discardAttempt() {}, nextAttemptKey: () => ({ key: 'offline-key' }) }
      if (name === './presetApi') return { presetAPI: { list: async () => [] } }
      if (name === './phasedWorkspace') return { workspaceTab: () => 'config', workspaceTabs: [] }
      if (name === './PhasedPauseControls') return { usePhasedPauseState: () => ({ imagePaused: false }) }
      return inert
    },
  })
  function render() {
    cursor = refCursor = 0
    tree = module.exports.AutoBatchPage({ mode })
    first = false
    return tree
  }
  function find(predicate, node = tree) {
    if (!node || typeof node !== 'object') return
    if (predicate(node)) return node
    for (const child of [node.props?.children].flat(Infinity)) {
      if (!child || typeof child !== 'object') continue
      const found = find(predicate, child)
      if (found) return found
    }
  }
  render()
  return { render, find, writes, runEffects: () => effects.forEach(fn => fn()),
    toggle: () => find(n => n.type === 'input' && n.props.type === 'checkbox' && 'checked' in n.props && n.props.onChange?.toString().includes('toggleJsonPrompts')),
    editor: label => find(n => n.type === 'AutoBatchPromptEditor' && n.props.label === label) }
}
const flush = async () => { for (let i = 0; i < 16; i++) await Promise.resolve() }
const draft = { ...helpers.newBatchDraft('PHASED'), name: 'Image first', flowkit_project_id: 'project', image_prompt: 'Real image prompt', clip_prompts: ['Keep video one', 'Keep video two'] }

test('COMMON rejects missing clip text; JSON body contains no COMMON fallback and keeps image prompt', () => {
  assert.equal(helpers.missingClipPrompts({ ...draft, clip_prompts: [] }), true)
  assert.equal(helpers.missingClipPrompts({ ...draft, clip_prompts: [' '] }), true)
  const json = { ...draft, video_prompt_mode: 'JSON' }
  assert.equal(helpers.missingClipPrompts(json), false)
  assert.deepEqual(api.inputBatchBody(json).clip_prompts, [])
  assert.equal(api.inputBatchBody(json).image_prompt, draft.image_prompt)
  assert.equal(api.inputBatchBody(json).video_prompt_mode, 'JSON')
  assert.equal(cloneBatchDraft(json).video_prompt_mode, 'JSON')
  assert.equal('video_prompt_mode' in cloneBatchDraft(draft), false)
  for (const mode of ['AUTO', 'HYBRID']) {
    const body = api.inputBatchBody({ ...json, review_mode: mode })
    assert.equal('video_prompt_mode' in body, false)
    assert.deepEqual(body.clip_prompts, draft.clip_prompts)
  }
})

test('page toggle defaults OFF, hides video editors ON, restores exact text OFF, image remains editable', () => {
  const page = mount({ localDraft: draft })
  assert.equal(page.toggle().props.checked, false)
  assert.equal(page.editor('Clip Prompt 1').props.value, 'Keep video one')
  page.toggle().props.onChange({ target: { checked: true } }); page.render()
  assert.equal(page.toggle().props.checked, true)
  assert.equal(page.editor('Clip Prompt 1'), undefined)
  assert.equal(page.editor('Prompt tạo ảnh').props.disabled, false)
  assert.ok(page.find(n => n.props?.children === 'Prompt video sẽ được nhập bằng JSON sau khi hoàn tất tạo ảnh.'))
  page.toggle().props.onChange({ target: { checked: false } }); page.render()
  assert.equal(page.editor('Clip Prompt 1').props.value, 'Keep video one')
  assert.equal(page.editor('Clip Prompt 2').props.value, 'Keep video two')
  assert.equal(mount({ mode: 'AUTO' }).toggle(), undefined)
  assert.equal(mount({ mode: 'HYBRID' }).toggle(), undefined)
})

test('persisted JSON batch reload stays ON, can save without videos, and materialized mode is locked', async () => {
  const batch = { ...draft, id: 'saved', video_prompt_mode: 'JSON', clip_prompts: [], materialized_at: null,
    items: [{ id: 'item', job_id: 'job' }], jobs: [], execution: [], summary: {}, stage_summary: {}, updated_at: 'now' }
  assert.deepEqual(api.inputBatchAPI.toDraft(api.inputBatchAPI.toDraft(batch)), api.inputBatchAPI.toDraft(batch))
  const page = mount({ batch })
  page.runEffects(); await flush(); page.render()
  assert.equal(page.toggle().props.checked, true)
  assert.equal(page.editor('Clip Prompt 1'), undefined)
  assert.equal(page.find(n => n.props?.type === 'submit').props.disabled, false)
  page.toggle().props.onChange({ target: { checked: false } }); page.render()
  assert.equal(page.editor('Clip Prompt 1').props.value, '')
  assert.equal(page.find(n => n.props?.type === 'submit').props.disabled, true)
  const saved = mount({ batch: { ...batch, materialized_at: 'now', jobs: [{ status: 'DRAFT' }], execution: [{ status: 'DRAFT', image_completed: false }] } })
  saved.runEffects(); await flush(); saved.render()
  assert.equal(saved.toggle().props.checked, true)
  assert.equal(saved.toggle().props.disabled, true)
})
