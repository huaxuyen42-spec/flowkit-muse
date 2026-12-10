/* Native node:test + existing TypeScript compiler; no new test framework. */
const { test } = require('node:test')
const nativeFetch = global.fetch
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')
const resolve = Module._resolveFilename
Module._resolveFilename = function (name, ...args) {
  return resolve.call(this, name.startsWith('@/') ? path.resolve(__dirname, '../src', name.slice(2)) : name, ...args)
}
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (module, filename) => {
  const output = ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true } }).outputText
  module._compile(output, filename)
}
require.extensions['.css'] = () => {}
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const { MemoryRouter, Routes, Route } = require('react-router-dom')
const ui = require('../src/production/ProductionPages.tsx')
const api = require('../src/production/api.ts')
const { fetchAPI } = require('../src/api/client.ts')
const presets = require('../src/production/PresetPages.tsx')
const presetHelpers = require('../src/production/presetHelpers.ts')
const autoPresetHelpers = require('../src/production/autoPresetHelpers.ts')
const { presetAPI } = require('../src/production/presetApi.ts')
const { downloadItems } = require('../src/production/bulkFinalDownloadHelpers.ts')

const presetFixture = { id: 'preset1', name: 'KOL dọc', description: 'Dùng mỗi ngày', flowkit_project_id: '11111111-1111-4111-8111-111111111111', flow_project_name_snapshot: 'Shop', project_available: true, orientation: 'VERTICAL', material: 'realistic', image_prompt: 'Ảnh sản phẩm', clip_prompts: ['Cận cảnh', 'Xoay sản phẩm'], kol_enabled: true, kol_asset: { id: 'asset1', file_url: '/api/production/preset-assets/asset1/file', metadata: { filename: 'kol.jpg' } }, archived_at: null, created_at: '2026-01-01', updated_at: '2026-01-01' }

test('preset create/update serialize only reusable whitelist, never targets or batch data', async () => {
  const calls = [], previous = global.fetch
  global.fetch = async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => presetFixture } }
  try {
    const draft = { ...presetHelpers.emptyPresetDraft, name: ' Trang ', description: ' reusable ', image_prompt: ' Image ', clip_prompts: [' First ', ' Second '],
      video_model_key: 'abra_i2v_8s', vids_model: 'OMNI_720P', vids_aspect_ratio: '16:9', vids_duration_sec: 8,
      flowkit_project_id: 'legacy', flow_target: { account_path: '/u/3', tab_id: 33 }, account_id: 'acc3', project_id: 'old', tab_id: 33,
      connection_id: 'old', vids_profile_id: 'profile3', job_id: 'job', attempt_id: 'attempt', status: 'RUNNING', files: [new File(['product'], 'product.png')], references: ['/tmp/product'], pending_file_names: ['product.png'] }
    await presetAPI.create(draft)
    await presetAPI.update(presetFixture, draft)
    const expected = { name: 'Trang', description: 'reusable', orientation: 'HORIZONTAL', material: 'realistic', image_prompt: 'Image', clip_count: 2, clip_prompts: ['First', 'Second'], kol_enabled: false,
      video_model_key: 'abra_i2v_8s', vids_model: 'OMNI_720P', vids_aspect_ratio: '16:9', vids_duration_sec: 8 }
    assert.deepEqual(JSON.parse(calls[0].options.body), expected)
    assert.deepEqual(JSON.parse(calls[1].options.body), { ...expected, expected_updated_at: presetFixture.updated_at })
    assert.deepEqual(calls.map(c => c.options.method), ['POST', 'PATCH'])
  } finally { global.fetch = previous }
})

test('Trang legacy preset preserves acc1/acc2/acc3 and empty targets across AUTO/PHASED/HYBRID', () => {
  const preset = { ...presetFixture, name: 'Trang', image_prompt: 'Reusable image', clip_prompts: ['One', 'Two', 'Three'],
    video_model_key: 'abra_i2v_8s', vids_model: 'OMNI_720P', vids_aspect_ratio: '9:16', vids_duration_sec: 8,
    flow_target: { account_path: '/u/0', project_id: 'legacy', tab_id: 99 }, account_id: 'legacy', vids_profile_id: 'legacy', job_id: 'legacy' }
  for (const review_mode of ['AUTO', 'PHASED', 'HYBRID']) for (const account of [1, 2, 3, null]) {
    const project = account ? `project${account}` : ''
    const binding = account ? { account_path: `/u/${account}`, project_id: project, tab_id: account, connection_id: `connection${account}` } : null
    const files = [new File(['product bytes'], 'product.png')]
    const draft = { name: 'Batch in progress', flowkit_project_id: project, ...(account ? { flow_target: binding } : {}), review_mode,
      vids_profile_id: 'current-vids-profile', image_prompt: 'Manual', clip_prompts: ['Manual'], video_model_key: 'veo_3_1_i2v_lite',
      orientation: 'HORIZONTAL', material: 'anime', kol_enabled: false, pending_file_names: ['product.png'], files, local_note: 'keep' }
    const before = JSON.stringify(draft)
    const applied = autoPresetHelpers.applyPreset(draft, preset)
    assert.equal(applied.flowkit_project_id, project)
    assert.equal(applied.flow_target, draft.flow_target)
    assert.equal(applied.vids_profile_id, draft.vids_profile_id)
    assert.equal(applied.account_id, undefined)
    assert.equal(applied.job_id, undefined)
    assert.equal(applied.name, draft.name)
    assert.equal(applied.files, files)
    assert.equal(applied.pending_file_names, draft.pending_file_names)
    assert.equal(applied.local_note, 'keep')
    assert.equal(applied.review_mode, review_mode)
    assert.equal(applied.video_model_key, preset.video_model_key)
    assert.equal(applied.vids_model, preset.vids_model)
    assert.equal(applied.vids_aspect_ratio, '9:16')
    assert.equal(applied.vids_duration_sec, 8)
    assert.equal(applied.orientation, 'VERTICAL')
    assert.equal(applied.image_prompt, preset.image_prompt)
    assert.deepEqual(applied.clip_prompts, preset.clip_prompts)
    assert.equal(applied.clip_prompts.length, 3)
    assert.equal(JSON.stringify(draft), before)
    const submitted = api.inputBatchBody(applied)
    assert.equal(submitted.flowkit_project_id, project)
    assert.equal(submitted.flow_target, draft.flow_target)
    if (review_mode === 'HYBRID') assert.equal(submitted.vids_aspect_ratio, '9:16')
    if (!account) {
      assert.equal(Object.hasOwn(applied, 'flow_target'), false)
      const selectedLater = { ...applied, flowkit_project_id: 'project3', flow_target: { account_path: '/u/3', project_id: 'project3', tab_id: 3 } }
      const payload = api.inputBatchBody(selectedLater)
      assert.equal(payload.flowkit_project_id, payload.flow_target.project_id)
      assert.equal(payload.flow_target.account_path, '/u/3')
    }
    const legacy = autoPresetHelpers.applyPreset(draft, { ...preset, video_model_key: null, vids_model: null, vids_aspect_ratio: null, vids_duration_sec: null })
    assert.equal(legacy.video_model_key, draft.video_model_key)
    assert.equal(legacy.vids_model, draft.vids_model)
  }
  const source = fs.readFileSync(path.resolve(__dirname, '../src/production/AutoBatchPage.tsx'), 'utf8')
  assert.match(source, /setDraft\(current => applyPreset\(current, review\.preset\)\)/)
  assert.doesNotMatch(source.slice(source.indexOf('async function saveAsPreset()'), source.indexOf('async function updateAppliedPreset()')), /!draft\.flowkit_project_id|flowkit_project_id:/)
})

test('Auto Batch explicit preset application preserves local-only fields and immutable KOL provenance', () => {
  const draft = { name: 'Today', flowkit_project_id: 'old', orientation: 'HORIZONTAL', material: 'anime', image_prompt: 'old', clip_prompts: ['old'], kol_enabled: false, pending_file_names: ['a.png', 'b.png'] }
  const applied = autoPresetHelpers.applyPreset(draft, presetFixture)
  assert.equal(applied.name, 'Today')
  assert.deepEqual(applied.pending_file_names, ['a.png', 'b.png'])
  assert.equal(applied.flowkit_project_id, draft.flowkit_project_id)
  assert.equal(applied.orientation, 'VERTICAL')
  assert.equal(applied.material, 'realistic')
  assert.equal(applied.image_prompt, 'Ảnh sản phẩm')
  assert.deepEqual(applied.clip_prompts, ['Cận cảnh', 'Xoay sản phẩm'])
  assert.equal(applied.applied_preset.preset_kol_asset_id, 'asset1')
  presetFixture.clip_prompts[0] = 'changed live'
  presetFixture.kol_asset.metadata.filename = 'changed.jpg'
  assert.equal(applied.clip_prompts[0], 'Cận cảnh')
  assert.equal(applied.applied_preset.kol_asset.metadata.filename, 'kol.jpg')
})

test('Auto Batch applied preset KOL is visible, counted, submitted, and KOL-off clears its snapshot', () => {
  const draft = { name: '', flowkit_project_id: 'old', orientation: 'HORIZONTAL', material: 'anime', image_prompt: 'old', clip_prompts: ['old'], kol_enabled: false, pending_file_names: ['01_ref_product_A.jpg', '03_ref_product_C.jpg'] }
  const applied = autoPresetHelpers.applyPreset(draft, presetFixture)
  assert.equal(applied.kol_enabled, true)
  assert.equal(applied.applied_preset.kol_asset.file_url, '/api/production/preset-assets/asset1/file')
  assert.deepEqual(applied.pending_file_names, ['01_ref_product_A.jpg', '03_ref_product_C.jpg'])

  const input = api.inputBatchBody(applied)
  assert.equal(input.preset_id, 'preset1')
  assert.equal(input.preset_name_at_creation, 'KOL dọc')
  assert.equal(input.preset_kol_asset_id, 'asset1')

  const disabled = autoPresetHelpers.setDraftKolEnabled(applied, false)
  assert.equal(disabled.kol_enabled, false)
  assert.equal(disabled.applied_preset.preset_kol_asset_id, null)
  assert.equal(disabled.applied_preset.kol_asset, null)
})

test('Auto Batch preset UI is explicit, active-only, recoverable and never executes generation', () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../src/production/AutoBatchPage.tsx'), 'utf8')
  assert.ok(source.includes('presetAPI.list(false)'))
  assert.ok(source.includes('Áp dụng preset'))
  assert.ok(source.includes('Quản lý preset'))
  assert.ok(source.includes('Lưu thành preset mới'))
  assert.ok(source.includes('Cập nhật preset'))
  assert.ok(source.includes('JSON.stringify({ ...draft'))
  assert.ok(!source.includes('presetAPI.get(draft.applied_preset'))
  assert.ok(!source.includes('productionAPI.run'))
})

test('Production Preset routes and Production navigation entry are registered', () => {
  const app = fs.readFileSync(path.resolve(__dirname, '../src/App.tsx'), 'utf8')
  const production = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionPages.tsx'), 'utf8')
  for (const route of ['/production/presets', '/production/presets/new', '/production/presets/:id']) assert.ok(app.includes(`path="${route}"`))
  assert.ok(production.includes('to="/production/presets"'))
})

test('preset list separates active and archived states including empty groups', () => {
  const markup = html(e(presets.PresetListView, { presets: [presetFixture, { ...presetFixture, id: 'preset2', name: 'Cũ', archived_at: '2026-02-01' }] }))
  for (const text of ['Đang hoạt động', 'Đã lưu trữ', 'KOL dọc', 'Cũ']) assert.ok(markup.includes(text))
  assert.ok(html(e(presets.PresetListView, { presets: [] })).includes('Chưa có preset'))
})

test('preset form renders reusable fields without project selection and ordered 1-5 prompts', () => {
  const draft = { ...presetHelpers.emptyPresetDraft, name: 'Preset', flowkit_project_id: presetFixture.flowkit_project_id, image_prompt: 'Ảnh', clip_prompts: ['Một', 'Hai', 'Ba', 'Bốn', 'Năm'] }
  const markup = html(e(presets.PresetForm, { draft, onChange: () => {}, projects: [], materials: [{ id: 'realistic', name: 'Realistic' }], errors: {} }))
  for (const text of ['Tên preset', 'Mô tả', 'Video Model', 'Khung hình', 'Phong cách / material', 'Prompt tạo ảnh', 'Clip Prompt 1', 'Clip Prompt 5', 'Bật KOL']) assert.ok(markup.includes(text), text)
  assert.doesNotMatch(markup, /Flow project UUID|Chọn project/)
})

test('preset validation and clip sizing enforce backend contract', () => {
  assert.deepEqual(presetHelpers.resizePresetPrompts(['A'], 5), ['A', '', '', '', ''])
  assert.deepEqual(presetHelpers.resizePresetPrompts(['A', 'B'], 0), ['A'])
  const invalid = presetHelpers.validatePresetDraft(presetHelpers.emptyPresetDraft)
  assert.ok(invalid.name && invalid.image_prompt && invalid.clip_prompts)
  assert.equal(invalid.flowkit_project_id, undefined)
  const valid = presetHelpers.validatePresetDraft({ ...presetHelpers.emptyPresetDraft, name: 'A', image_prompt: 'Ảnh', clip_prompts: ['Clip'] })
  assert.deepEqual(valid, {})
})
const html = el => renderToStaticMarkup(React.createElement(MemoryRouter, null, el))
const e = React.createElement
function all(node) {
  if (!React.isValidElement(node)) return []
  return [node, ...React.Children.toArray(node.props.children).flatMap(all)]
}
const job = { id: 'job1', name: 'Video mẫu', status: 'COMPLETED', current_stage: 'FINALIZING', error: null,
  created_at: '2026-09-17T00:00:00Z', image_prompt: 'Ánh sáng buổi sáng', references: [], generated_image: null,
  clips: [{ id: 'c1', position: 1, prompt: 'Máy quay tiến gần', status: 'COMPLETED', output_video: { id: 'clip', file_url: '/api/production/assets/clip/file' } }],
  final_video: { id: 'final', job_id: 'job1', kind: 'FINAL_VIDEO', status: 'COMPLETED', download_status: 'COMPLETED', file_url: '/api/production/assets/final/file' } }

test('all Production routes render and are registered in the existing dashboard', () => {
  const app = fs.readFileSync(path.resolve(__dirname, '../src/App.tsx'), 'utf8')
  for (const [route, Component, marker] of [['/production', ui.ProductionListPage, 'Sản xuất video'], ['/production/new', ui.ProductionNewPage, 'Tạo video mới'], ['/production/:id', ui.ProductionDetailPage, 'Đang tải video']]) {
    assert.ok(app.includes(`path="${route}"`))
    const markup = renderToStaticMarkup(e(MemoryRouter, { initialEntries: [route.replace(':id', 'job1')] }, e(Routes, null, e(Route, { path: route, element: e(Component) }))))
    assert.ok(markup.includes(marker))
  }
})
test('new form defaults to 2 clips', () => {
  const markup = html(e(ui.ProductionNewPage))
  assert.ok(markup.includes('Clip 1') && markup.includes('Clip 2') && !markup.includes('Clip 3'))
})
test('actual clip editor add/remove/reorder controls update dynamic clips', () => {
  let clips = ['A', 'B']; const change = value => { clips = value }
  let tree = all(ui.ClipEditor({ clips, onChange: change }))
  tree.find(n => n.props.children === '+ Thêm clip').props.onClick()
  assert.deepEqual(clips, ['A', 'B', ''])
  tree = all(ui.ClipEditor({ clips, onChange: change }))
  tree.filter(n => n.props.children === 'Xoá clip')[2].props.onClick()
  assert.deepEqual(clips, ['A', 'B'])
  tree = all(ui.ClipEditor({ clips, onChange: change }))
  tree.filter(n => n.props.children === 'Xuống')[0].props.onClick()
  assert.deepEqual(clips, ['B', 'A'])
  assert.equal(all(ui.ClipEditor({ clips: ['A'], onChange: change })).find(n => n.props.children === 'Xoá clip').props.disabled, true)
})
test('reference picker accepts multiple files in one browser selection', () => {
  let files = []; const selected = [new File(['a'], 'a.png'), new File(['b'], 'b.jpg')]
  const input = all(ui.ReferencePicker({ files, onChange: value => { files = value } })).find(n => n.type === 'input')
  assert.equal(input.props.multiple, true)
  input.props.onChange({ target: { files: selected, value: 'selected' } })
  assert.deepEqual(files, selected)
})
test('create saves a draft then multipart references, never runs generation', async () => {
  const calls = []; global.fetch = async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => ({ id: 'saved' }) } }
  let saved
  assert.equal(await api.saveDraft({ name: 'test', clips: [] }, [new File(['png'], 'new.png')], null, id => { saved = id }), 'saved')
  assert.equal(saved, 'saved'); assert.equal(calls.length, 2)
  assert.equal(calls[0].url, '/api/production/jobs')
  assert.equal(calls[1].url, '/api/production/jobs/saved/references')
  assert.equal(calls[1].options.headers['Content-Type'], undefined)
  assert.equal(calls[1].options.body.getAll('files').length, 1)
})
test('failed upload retains draft id and retries upload without creating another job', async () => {
  let id = null, creates = 0, fail = true
  global.fetch = async url => {
    if (url === '/api/production/jobs') creates++
    if (url.endsWith('/references') && fail) return { ok: false, status: 422, text: async () => 'bad.png: invalid image' }
    return { ok: true, json: async () => ({ id: 'saved' }) }
  }
  await assert.rejects(api.saveDraft({}, [new File(['x'], 'bad.png')], id, v => { id = v }), /bad.png/)
  assert.equal(id, 'saved'); fail = false
  await api.saveDraft({}, [new File(['ok'], 'good.png')], id, v => { id = v })
  assert.equal(creates, 1)
})
test('JSON requests still get JSON content type', async () => {
  global.fetch = async (_, options) => { assert.equal(options.headers['Content-Type'], 'application/json'); return { ok: true, json: async () => ({}) } }
  await fetchAPI('/test', { method: 'POST', body: '{}' })
})
test('detail shows final and clip asset URLs, download, no UUID on main view', () => {
  const markup = html(e(ui.ProductionDetailView, { job, busy: false, onRun() {}, onRemove() {} }))
  assert.ok(markup.includes('src="/api/production/assets/final/file"'))
  assert.ok(markup.includes('src="/api/production/assets/clip/file"'))
  // The download URL is built at click time from the verified FINAL_VIDEO asset;
  // the detail page renders the control, never a static download href.
  assert.ok(markup.includes('Tải xuống video'))
  assert.deepEqual(downloadItems([job]),
    [{ url: '/api/production/assets/final/file?download=true', label: 'Video mẫu', name: 'Video mẫu-final.mp4' }])
  assert.ok(markup.includes('Hoàn tất'))
})
test('WAITING_CONNECTION has clear Vietnamese guidance and safe continue button', () => {
  const markup = html(e(ui.ProductionDetailView, { job: { ...job, status: 'WAITING_CONNECTION' }, busy: false, onRun() {}, onRemove() {} }))
  assert.ok(markup.includes('Hãy mở đúng project Google Flow'))
  assert.ok(markup.includes('Thử lại / Tiếp tục'))
  assert.ok(!markup.includes('Internal Server Error'))
})

test('preview lifecycle survives StrictMode setup-cleanup-setup for JPEG/PNG/WEBP', async () => {
  const { attachFilePreview } = require('../src/production/filePreview.ts')
  for (const type of ['image/jpeg', 'image/png', 'image/webp']) {
    const file = new File(['image bytes'], 'preview', { type })
    const image = { src: '', removeAttribute(name) { if (name === 'src') this.src = '' } }
    const cleanup1 = attachFilePreview(image, file), first = image.src
    assert.equal(await (await nativeFetch(first)).text(), 'image bytes')
    cleanup1()
    await assert.rejects(nativeFetch(first))
    const cleanup2 = attachFilePreview(image, file), second = image.src
    assert.notEqual(second, first)
    assert.equal((await nativeFetch(second)).headers.get('content-type'), type)
    assert.equal(await (await nativeFetch(second)).text(), 'image bytes')
    cleanup2()
    assert.equal(image.src, '')
    await assert.rejects(nativeFetch(second))
  }
})
test('independent previews release only removed image and retain original files for multipart', async () => {
  const { attachFilePreview } = require('../src/production/filePreview.ts')
  let files = [new File(['first'], 'same.png', { type: 'image/png' }), new File(['second'], 'same.png', { type: 'image/png' })]
  const originals = [...files]
  const images = files.map(() => ({ src: '', removeAttribute() { this.src = '' } }))
  const cleanup = files.map((file, i) => attachFilePreview(images[i], file))
  const urls = images.map(image => image.src)
  assert.notEqual(urls[0], urls[1])
  const tree = all(ui.ReferencePicker({ files, onChange: value => { files = value } }))
  tree.filter(n => n.props.children === 'Bỏ ảnh')[0].props.onClick()
  cleanup[0]()
  assert.equal(files.length, 1)
  assert.equal(files[0], originals[1])
  assert.equal(await (await nativeFetch(urls[1])).text(), 'second')
  const body = new FormData(); body.append('files', files[0])
  assert.equal(await body.get('files').text(), 'second')
  cleanup[1]()
  await assert.rejects(nativeFetch(urls[1]))
})
test('picker selection count reflects state after native input reset', () => {
  const tree = all(ui.ReferencePicker({ files: [new File(['a'], 'a.png'), new File(['b'], 'b.png')], onChange() {} }))
  assert.equal(tree.find(n => n.props.role === 'status').props.children, 'Đã chọn 2 ảnh')
  assert.equal(tree.find(n => n.type === 'input').props.className, 'sr-only')
})

test('batch selection excludes completed and archived jobs', () => {
  const completed = all(ui.ProductionListView({ jobs: [job] })).find(n => n.type === 'input' && n.props.type === 'checkbox')
  const draft = all(ui.ProductionListView({ jobs: [{ ...job, status: 'DRAFT', archived_at: null }] })).find(n => n.type === 'input' && n.props.type === 'checkbox')
  const archived = all(ui.ProductionListView({ jobs: [{ ...job, status: 'DRAFT', archived_at: '2026-01-01' }] })).find(n => n.type === 'input' && n.props.type === 'checkbox')
  assert.equal(completed.props.disabled, true)
  assert.equal(draft.props.disabled, false)
  assert.equal(archived.props.disabled, true)
})

test('batch detail shows aggregate progress, failure retry, open and final actions', () => {
  const failed = { ...job, id: 'failed', name: 'Video lỗi', status: 'FAILED', current_stage: 'FINALIZING', final_video: null }
  const batch = { id: 'batch1', source: 'SELECTED', status: 'COMPLETED_WITH_ERRORS', total_items: 2, completed_items: 1, created_at: job.created_at, started_at: job.created_at, completed_at: null,
    items: [{ batch_id: 'batch1', job_id: job.id, position: 1, status: 'COMPLETED', job }, { batch_id: 'batch1', job_id: failed.id, position: 2, status: 'FAILED', job: failed }] }
  const markup = html(e(ui.BatchView, { batch }))
  assert.ok(markup.includes('1 / 2 hoàn tất'))
  assert.ok(markup.includes('Video lỗi') && markup.includes('Thử lại / Tiếp tục'))
  assert.ok(markup.includes('Mở video') && markup.includes('Mở video cuối'))
})

test('list selection UI has visible select, clear, selected count and Vietnamese run confirmations', () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionPages.tsx'), 'utf8')
  const controls = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionBulkControls.tsx'), 'utf8')
  for (const copy of ['Đã chọn', 'Chọn tất cả đang hiển thị', 'Bỏ chọn']) assert.ok(source.includes(copy))
  for (const copy of ['Chạy các job đã chọn', 'Chạy tất cả', 'Xác nhận chạy ${review.ids.length} job', 'Hủy']) assert.ok(controls.includes(copy))
  assert.ok(!source.includes('window.confirm'))
  assert.ok(source.includes('/production/batches'))
})

test('continue allows proven local reference failure but not uncertain upload outcomes', () => {
  const onRun = () => {}
  const base = { ...job, status: 'FAILED', current_stage: 'PREPARING' }
  for (const allowed of [true, false]) {
    const tree = all(ui.ProductionDetailView({ job: { ...base, can_retry_reference: allowed }, busy: false, onRun, onRemove() {} }))
    assert.equal(tree.find(n => n.props.onClick === onRun).props.disabled, !allowed)
  }
})

/* Task 09C Auto Batch coverage. Keep these tests network-isolated: mocked fetch only. */
const storage = new Map()
global.localStorage = {
  getItem: key => storage.has(key) ? storage.get(key) : null,
  setItem: (key, value) => storage.set(key, String(value)),
  removeItem: key => storage.delete(key),
  clear: () => storage.clear(),
}
const auto = require('../src/production/AutoBatchPage.tsx')
const autoHelpers = require('../src/production/autoBatchHelpers.ts')
const autoSource = fs.readFileSync(path.resolve(__dirname, '../src/production/AutoBatchPage.tsx'), 'utf8')

test('Auto Batch route and Production entry point are registered and render core fields with two clips', () => {
  const app = fs.readFileSync(path.resolve(__dirname, '../src/App.tsx'), 'utf8')
  const production = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionPages.tsx'), 'utf8')
  assert.ok(app.includes('path="/production/bulk/auto"'))
  assert.ok(production.includes('to="/production/bulk"') && production.includes('Tạo video hàng loạt'))
  storage.clear()
  const markup = html(e(auto.AutoBatchPage))
  for (const copy of ['Tên lô', 'Flow project', 'Khung hình', 'Phong cách', 'Ảnh sản phẩm (Ref A)', 'Ảnh KOL', 'Prompt tạo ảnh', 'Số clip', 'Clip Prompt 1', 'Clip Prompt 2']) assert.ok(markup.includes(copy), copy)
  assert.ok(!markup.includes('Clip Prompt 3'))
  assert.deepEqual(autoHelpers.emptyDraft.clip_prompts, ['', ''])
})

test('clip count clamps to 1/5 and creates exactly the requested prompt slots', () => {
  assert.deepEqual(autoHelpers.resizeClipPrompts(['one', 'two'], 1), ['one'])
  assert.deepEqual(autoHelpers.resizeClipPrompts(['one'], 5), ['one', '', '', '', ''])
  assert.deepEqual(autoHelpers.resizeClipPrompts(['one'], 99), ['one', '', '', '', ''])
  assert.deepEqual(autoHelpers.resizeClipPrompts(['one', 'two'], 0), ['one'])
  assert.ok(autoSource.includes('Các prompt clip phía sau sẽ bị xoá'))
})

test('Auto Batch summaries are exact for 3x2 and 10x4', () => {
  assert.deepEqual(autoHelpers.autoBatchSummary(3, 2), { jobs: 3, images: 3, clips: 6, videos: 3, kol: 0 })
  assert.deepEqual(autoHelpers.autoBatchSummary(10, 4, true), { jobs: 10, images: 10, clips: 40, videos: 10, kol: 1 })
  const { AutoBatchSummary } = require('../src/production/AutoBatchSummary.tsx')
  for (const [products, clips, total] of [[3, 2, 6], [10, 4, 40]]) {
    const markup = html(e(AutoBatchSummary, { draft: { ...autoHelpers.emptyDraft, clip_prompts: Array(clips).fill('Move') }, plan: null, projects: [], pendingCount: products, pendingKol: false }))
    assert.ok(markup.includes(`<span>Tổng clip dự kiến</span><strong>${total}</strong>`))
    assert.ok(markup.includes(`<strong>${products}</strong><span>ảnh / job dự kiến</span>`))
  }
})

test('Ref A accepts multiple different products and preserves multipart order', async () => {
  const calls = []
  global.fetch = async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => ({}) } }
  const products = [new File(['shoe'], 'shoe.png', { type: 'image/png' }), new File(['bag'], 'bag.webp', { type: 'image/webp' }), new File(['watch'], 'watch.jpg', { type: 'image/jpeg' })]
  assert.equal(autoHelpers.validFiles(products), true)
  await api.inputBatchAPI.uploadRefs('plan-1', products)
  assert.equal(calls[0].url, '/api/production/input-batches/plan-1/ref-a')
  assert.deepEqual(calls[0].options.body.getAll('files').map(file => file.name), products.map(file => file.name))
  for (const copy of ['multiple', 'Tải thêm ảnh', 'moveItem(i, -1)', 'moveItem(i, 1)', 'removeItem(item.id)']) assert.ok(autoSource.includes(copy), copy)
})

test('image validation enforces type, non-empty, per-file, count and aggregate limits', () => {
  const file = (size, type = 'image/png') => new File([new Uint8Array(size)], 'x', { type })
  assert.equal(autoHelpers.validFiles([file(1)]), true)
  assert.equal(autoHelpers.validFiles([file(0)]), false)
  assert.equal(autoHelpers.validFiles([file(1, 'text/plain')]), false)
  assert.equal(autoHelpers.validFiles([file(20 * 1024 * 1024 + 1)]), false)
  assert.equal(autoHelpers.validFiles(Array.from({ length: 100 }, () => file(1))), true)
  assert.equal(autoHelpers.validFiles(Array.from({ length: 101 }, () => file(1))), false)
  assert.equal(autoHelpers.validFiles([file(20 * 1024 * 1024), file(20 * 1024 * 1024)]), true)
  assert.equal(autoHelpers.validFiles(Array.from({ length: 20 }, () => file(20 * 1024 * 1024))), true)
  assert.equal(autoHelpers.validFiles(Array.from({ length: 21 }, () => file(20 * 1024 * 1024))), false)
  assert.ok(autoSource.includes('missingClipPrompts(draft)'))
  assert.equal(autoHelpers.missingClipPrompts({ clip_prompts: [' '] }), true)
  assert.equal(autoHelpers.missingClipPrompts({ review_mode: 'PHASED', video_prompt_mode: 'JSON', clip_prompts: [] }), false)
})

test('Auto Batch accepts valid PNG/JPEG/WebP selections, uppercase names, empty File.type, and keeps the 5-file summary', () => {
  const named = (name, type) => new File([new Uint8Array(1024)], name, { type })
  assert.equal(autoHelpers.validFiles([named('IMG_2478.PNG', 'image/png')]), true)
  assert.equal(autoHelpers.validFiles([named('test_product_1.png', 'image/png')]), true)
  assert.equal(autoHelpers.validFiles([named('a.JPG', 'image/jpeg')]), true)
  assert.equal(autoHelpers.validFiles([named('b.WEBP', 'image/webp')]), true)
  // Some browsers report an empty File.type; the extension is a hint and the backend verifies real content.
  assert.equal(autoHelpers.validFiles([named('IMG_2478.PNG', '')]), true)
  assert.equal(autoHelpers.validFiles([named('notes.txt', '')]), false)
  assert.equal(autoHelpers.validFiles([named('clip.gif', 'image/gif')]), false)
  const five = ['IMG_2478.PNG', 'IMG_2486.PNG', 'IMG_2496.PNG', 'IMG_2503.PNG', 'IMG_2511.PNG'].map(name => named(name, 'image/png'))
  assert.equal(autoHelpers.validFiles(five), true)
  assert.deepEqual(autoHelpers.autoBatchSummary(five.length, 2), { jobs: 5, images: 5, clips: 10, videos: 5, kol: 0 })
})

test('KOL is optional but when enabled requires one image and supports singleton replace/removal', async () => {
  const calls = []
  global.fetch = async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => ({}) } }
  await api.inputBatchAPI.uploadKol('plan-1', new File(['kol'], 'kol.png', { type: 'image/png' }))
  await api.inputBatchAPI.removeKol('plan-1')
  assert.deepEqual(calls.map(call => [call.url, call.options.method]), [
    ['/api/production/input-batches/plan-1/kol', 'PUT'],
    ['/api/production/input-batches/plan-1/kol', 'DELETE'],
  ])
  for (const copy of ['Dùng ảnh KOL', 'Thay ảnh KOL', 'Bỏ ảnh chờ tải', 'draft.kol_enabled && !(effectiveKolAsset || kolFile)']) assert.ok(autoSource.includes(copy), copy)
})

test('materialization uses confirmation, loading lock, idempotency and success/read-only navigation', async () => {
  const calls = []
  global.fetch = async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => ({}) } }
  await api.inputBatchAPI.materialize('plan-1', 'stable-key')
  assert.equal(calls[0].url, '/api/production/input-batches/plan-1/materialize')
  assert.equal(calls[0].options.headers['Idempotency-Key'], 'stable-key')
  for (const copy of ['AutoBatchReviewDialog', "openBatchReview('draft')", 'submitLock.current || reviewBlocked', 'setBusy(true)', 'Job nháp đã tạo (${value.jobs.length})', "navigate('/production')", 'Job nháp sẵn sàng để chỉnh sửa hoặc chạy.']) assert.ok(autoSource.includes(copy), copy)
})

test('local draft and persisted plan recovery are explicit and safe', () => {
  for (const copy of ['flowkit.production.autoBatch.draft.v1', 'flowkit.production.autoBatch.plan.v1', 'pending_file_names', 'inputBatchAPI.get(id)', 'localStorage.removeItem(PLAN_KEY)', 'không thể khôi phục nội dung tệp']) assert.ok(autoSource.includes(copy), copy)
  assert.ok(autoSource.includes('flowkit.production.autoBatch.materializeKey.v1'))
  // The create key is no longer one immortal browser value: it is a per-payload
  // attempt (fingerprint + key) owned by autoBatchIdempotency.ts.
  assert.ok(!autoSource.includes('createKey.v1'))
  assert.ok(fs.readFileSync(path.resolve(__dirname, '../src/production/autoBatchIdempotency.ts'), 'utf8').includes("AUTO_ATTEMPT_KEY = 'flowkit.production.autoBatch.attempt.v1'"))
})

test('backend errors are translated into human-readable Vietnamese guidance', () => {
  assert.match(autoHelpers.friendlyError(new Error('{"detail":"Select an active FlowKit project"}')), /chọn một dự án Flow/)
  assert.match(autoHelpers.friendlyError(new Error('{"detail":"material is invalid"}')), /Phong cách/)
  assert.match(autoHelpers.friendlyError(new Error('{"detail":"changed by another request"}')), /cập nhật ở nơi khác/)
  assert.match(autoHelpers.friendlyError(new Error('{"detail":"valid image required: JPEG"}')), /Ảnh không hợp lệ/)
  assert.match(autoHelpers.friendlyError(new Error('opaque backend failure')), /kiểm tra kết nối agent/)
})

test('backend filename-specific decode errors tell the operator exactly which file is invalid', () => {
  const corrupt = '{"detail":"IMG_2478.PNG: Ảnh không hợp lệ, bị hỏng hoặc không phải JPEG/PNG/WebP. Hãy chọn ảnh khác."}'
  assert.match(autoHelpers.friendlyError(new Error(corrupt)), /IMG_2478\.PNG: Ảnh không hợp lệ/)
  const oversize = '{"detail":"test_product_1.png: Ảnh rỗng hoặc vượt quá 20 MB."}'
  assert.match(autoHelpers.friendlyError(new Error(oversize)), /test_product_1\.png: Ảnh rỗng hoặc vượt quá 20 MB\./)
  assert.match(autoHelpers.friendlyError(new Error('{"detail":"Upload image files only."}')), /kiểm tra kết nối agent/)
})

test('Task 09D uses only input-batch execute/detail with the exact staged contract', async () => {
  const calls = []
  global.fetch = async (url, options = {}) => { calls.push({ url: String(url), options }); return { ok: true, json: async () => ({ batch: {}, created: true, eligible_count: 2, excluded_count: 0, excluded: [] }) } }
  await api.inputBatchAPI.execute('plan-1', 'CLIPS', 'stable-execute-key')
  assert.equal(calls[0].url, '/api/production/input-batches/plan-1/execute')
  assert.deepEqual(JSON.parse(calls[0].options.body), { target: 'CLIPS', idempotency_key: 'stable-execute-key' })
  assert.doesNotMatch(calls[0].url, /\/jobs\/[^/]+\/run|\/api\/requests\/batch|\/api\/production\/batches(?:$|\?)/)
  assert.doesNotMatch(autoSource, /productionAPI\.run|createBatch|\/api\/requests\/batch|flow\.google/)
})

test('Task 09D controls are post-materialization, persisted-state gated and show exact counts/states', () => {
  for (const copy of ['Tạo ảnh hàng loạt', 'Tạo clip hàng loạt', 'Ghép video hàng loạt', 'Kiểm tra & chạy sản xuất', 'plan?.materialized_at && <section', 'stage_summary.images_completed', 'stage_summary.clips_completed', 'stage_summary.finals_completed', 'Lỗi gần nhất']) assert.ok(autoSource.includes(copy), copy)
  const plan = { summary: { generated_images_expected: 3, generated_clips_expected: 6, final_videos_expected: 3 }, stage_summary: { images_completed: 2, clips_completed: 4, finals_completed: 1 } }
  assert.equal(autoHelpers.executionRemaining(plan, 'IMAGE'), 1)
  assert.equal(autoHelpers.executionRemaining(plan, 'CLIPS'), 2)
  assert.equal(autoHelpers.executionRemaining(plan, 'FINAL'), 2)
  assert.equal(autoHelpers.isExecutionActive([{ status: 'GENERATING_CLIPS' }]), true)
  assert.equal(autoHelpers.isExecutionActive([{ status: 'FAILED' }, { status: 'COMPLETED' }]), false)
  assert.ok(autoSource.includes('refreshing.current'))
  assert.ok(autoSource.includes('window.setInterval'))
  assert.ok(autoSource.includes('flowkit.production.autoBatch.executeKey.v1'))
})

const { waitingLabel, waitingKind } = require('../src/production/waitingLabel.ts')

test('waiting states distinguish reconnect, verifying, and verification-required', () => {
  assert.equal(waitingLabel(null), 'Chờ kết nối')
  assert.equal(waitingLabel('Waiting for the Flow extension/session. Progress is saved.'), 'Chờ kết nối')
  assert.equal(waitingLabel('Verifying the existing Flow operation result; no new generation will be submitted.'), 'Đang xác minh kết quả trước đó')
  assert.equal(waitingLabel('Outcome unclear; verify the existing operation before retrying.'), 'Cần xác minh tác vụ trước khi thử lại')
  assert.equal(waitingKind('Outcome unclear; verify the existing operation before retrying.'), 'UNKNOWN')
})

test('status message renders verification guidance instead of a connection wait', () => {
  const base = { ...job, status: 'WAITING_CONNECTION', current_stage: 'GENERATING_CLIPS' }
  const verifying = html(e(ui.ProductionStatusMessage, { job: { ...base, error: 'Verifying the existing Flow operation result; no new generation will be submitted.' } }))
  assert.ok(verifying.includes('xác minh kết quả render'))
  assert.ok(!verifying.includes('chờ kết nối Google Flow'))
  const unknown = html(e(ui.ProductionStatusMessage, { job: { ...base, error: 'Outcome unclear; verify the existing operation before retrying.' } }))
  assert.ok(unknown.includes('chưa xác minh được'))
  assert.ok(!unknown.includes('chờ kết nối Google Flow'))
  const offline = html(e(ui.ProductionStatusMessage, { job: { ...base, error: null } }))
  assert.ok(offline.includes('chờ kết nối Google Flow'))
})

/* Stage 3: Video Model selector. Offline only: static render, pure helpers, mocked fetch. */
const LITE = 'veo_3_1_i2v_lite', FAST = 'veo_3_1_i2v_s_fast_ultra', OMNI = 'abra_i2v_8s'
const LOW_PRIORITY = 'veo_3_1_i2v_lite_low_priority', QUALITY = '__quality_unavailable'
const optionsOf = markup => [...markup.matchAll(/<option([^>]*)>([^<]*)<\/option>/g)].map(m => ({
  value: /value="([^"]*)"/.exec(m[1])?.[1], text: m[2], selected: /\bselected\b/.test(m[1]), disabled: /\bdisabled\b/.test(m[1]),
}))
// Whole-page renders hold other selects (project, orientation, material); look only at the model select.
const selectedOf = markup => optionsOf(/Video Model<select[\s\S]*?<\/select>/.exec(markup)?.[0] ?? '').filter(option => option.selected)
const selectNode = node => all(node).find(n => n.type === 'select')

test('Video Model: Lite is the default; Fast and Omni are offered; Quality is visible but disabled', () => {
  const options = optionsOf(html(e(ui.VideoModelSelect, { value: api.DEFAULT_VIDEO_MODEL, onChange() {} })))
  assert.equal(api.DEFAULT_VIDEO_MODEL, LITE)
  assert.deepEqual(options.map(option => option.value), [LITE, FAST, OMNI, QUALITY])
  assert.deepEqual(options.filter(option => option.selected).map(option => option.value), [LITE])
  assert.match(options[0].text, /Veo 3\.1 Lite.*khuyên dùng/); assert.equal(options[1].text, 'Veo 3.1 Fast'); assert.equal(options[2].text, 'Omni 1.1 Flash')
  assert.ok(options[3].disabled && /Veo 3\.1 Quality/.test(options[3].text) && /sắp có/.test(options[3].text))
  assert.ok(options.slice(0, 3).every(option => !option.disabled))
  assert.ok(html(e(ui.VideoModelSelect, { value: LITE, onChange() {} })).includes('Video Model'))
})
test('Video Model: Quality is never selectable and no guessed key exists; Low Priority is not offered for new records', () => {
  const seen = []
  const select = selectNode(ui.VideoModelSelect({ value: LITE, onChange: value => seen.push(value) }))
  for (const raw of [QUALITY, '', 'veo_3_1_i2v_quality', LOW_PRIORITY, 'abra_i2v_4s']) select.props.onChange({ target: { value: raw } })
  assert.deepEqual(seen, [])
  for (const raw of [FAST, OMNI, LITE]) select.props.onChange({ target: { value: raw } })
  assert.deepEqual(seen, [FAST, OMNI, LITE])
  assert.equal(api.pickVideoModel(QUALITY), null); assert.equal(api.pickVideoModel(LOW_PRIORITY), null); assert.equal(api.pickVideoModel(OMNI), OMNI)
  assert.ok(![LITE, FAST, OMNI].some(key => /quality|low_priority/.test(key)))
  assert.ok(!html(e(ui.VideoModelSelect, { value: LITE, onChange() {} })).match(/low_priority|Low Priority/i))
})
test('Video Model: stored NULL, legacy Low Priority and unknown values render as their own selected entry, never converted', () => {
  const render = (value, persisted) => optionsOf(html(e(ui.VideoModelSelect, { value, persisted, onChange() {} })))
  const unrecorded = render(null, null)
  assert.deepEqual(unrecorded.filter(o => o.selected).map(o => [o.value, o.text]), [['', 'Chưa ghi nhận (mặc định Veo 3.1 Lite khi chạy)']])
  assert.equal(unrecorded.length, 5)
  const legacy = render(LOW_PRIORITY, LOW_PRIORITY)
  assert.deepEqual(legacy.filter(o => o.selected).map(o => [o.value, o.text]), [[LOW_PRIORITY, 'Veo 3.1 Lite Low Priority (cũ)']])
  const unknown = render('future_model_x', 'future_model_x')
  assert.deepEqual(unknown.filter(o => o.selected).map(o => [o.value, o.text]), [['future_model_x', 'future_model_x (không rõ)']])
  // A normal stored model adds no extra entry, and a record's own unrecorded entry can be re-chosen.
  assert.equal(render(OMNI, OMNI).length, 4)
  const seen = []
  const select = selectNode(ui.VideoModelSelect({ value: OMNI, persisted: null, onChange: value => seen.push(value) }))
  select.props.onChange({ target: { value: '' } }); select.props.onChange({ target: { value: FAST } })
  assert.deepEqual(seen, [null, FAST])
  assert.equal(api.videoModelName(null), 'Chưa ghi nhận'); assert.equal(api.videoModelName(undefined), 'Chưa ghi nhận')
  assert.equal(api.videoModelName(LOW_PRIORITY), 'Veo 3.1 Lite Low Priority (cũ)'); assert.equal(api.videoModelName('zzz'), 'zzz (không rõ)')
})
test('Single Job: defaults to Lite and the create payload carries the selected key', () => {
  assert.deepEqual(selectedOf(html(e(ui.ProductionNewPage))).map(o => o.value), [LITE])
  const form = { name: 'Video', project: 'p1', prompt: 'Ảnh', orientation: 'VERTICAL', material: 'realistic', clips: ['A', 'B'] }
  for (const model of [LITE, FAST, OMNI]) {
    const body = api.jobCreateBody({ ...form, videoModel: model })
    assert.equal(body.video_model_key, model)
    assert.deepEqual(body, { name: 'Video', flowkit_project_id: 'p1', image_prompt: 'Ảnh', orientation: 'VERTICAL', material: 'realistic', video_model_key: model, clips: [{ position: 1, prompt: 'A' }, { position: 2, prompt: 'B' }] })
  }
})

test('Single Job carries exact tab/account binding without changing image or clip inputs', () => {
  const form = {name:'Video', project:'p1', prompt:'Move', orientation:'VERTICAL', material:'realistic', clips:['Pan'], videoModel:LITE}
  const binding = {project_id:'p1', account_path:'/u/1', tab_id:2, connection_id:'session'}
  const bound = api.jobCreateBody({...form, flowTarget:binding})
  assert.deepEqual(bound, {...api.jobCreateBody(form), flow_target:binding})
})
test('Single Job: the draft edit only sends a model the user actually changed', () => {
  assert.deepEqual(api.modelChange(LITE, OMNI), { video_model_key: OMNI })
  assert.deepEqual(api.modelChange(LITE, LITE), {})
  assert.deepEqual(api.modelChange(null, null), {})      // historical NULL, untouched
  assert.deepEqual(api.modelChange(null, undefined), {})
  assert.deepEqual(api.modelChange(LOW_PRIORITY, LOW_PRIORITY), {})
  assert.deepEqual(api.modelChange('future_model_x', 'future_model_x'), {})
  assert.deepEqual(api.modelChange(null, FAST), { video_model_key: FAST })   // explicit pick on a NULL record
  assert.deepEqual(api.modelChange(OMNI, null), {})      // never clears a stored model from the UI
})
test('Single Job detail shows the persisted model sensibly without rewriting it', () => {
  const view = model => html(e(ui.ProductionDetailView, { job: { ...job, video_model_key: model }, busy: false, onRun() {}, onRemove() {} }))
  assert.ok(view(LITE).includes('Model: Veo 3.1 Lite')); assert.ok(view(OMNI).includes('Model: Omni 1.1 Flash')); assert.ok(view(FAST).includes('Model: Veo 3.1 Fast'))
  assert.ok(view(null).includes('Model: Chưa ghi nhận')); assert.ok(view(undefined).includes('Model: Chưa ghi nhận'))
  assert.ok(view(LOW_PRIORITY).includes('Veo 3.1 Lite Low Priority (cũ)')); assert.ok(view('future_model_x').includes('future_model_x (không rõ)'))
})
test('Auto Batch: new plans default to Lite, including an old stored draft that has no model', () => {
  storage.clear()
  assert.equal(autoHelpers.emptyDraft.video_model_key, LITE)
  assert.deepEqual(selectedOf(html(e(auto.AutoBatchPage))).map(o => o.value), [LITE])
  storage.set('flowkit.production.autoBatch.draft.v1', JSON.stringify({ name: 'Bản nháp cũ', pending_file_names: [] }))
  const markup = html(e(auto.AutoBatchPage))
  assert.ok(markup.includes('Bản nháp cũ')); assert.deepEqual(selectedOf(markup).map(o => o.value), [LITE])
  storage.set('flowkit.production.autoBatch.draft.v1', JSON.stringify({ name: 'Omni', video_model_key: OMNI }))
  assert.deepEqual(selectedOf(html(e(auto.AutoBatchPage))).map(o => o.value), [OMNI])
  storage.clear()
})
test('Auto Batch: create payload carries the chosen key; reload (toDraft) preserves exactly what was stored', () => {
  for (const model of [LITE, FAST, OMNI]) assert.equal(api.inputBatchBody({ ...autoHelpers.emptyDraft, name: 'x', video_model_key: model }).video_model_key, model)
  assert.equal(api.inputBatchBody({ ...autoHelpers.emptyDraft, name: 'x' }).video_model_key, LITE)
  const base = { name: 'n', flowkit_project_id: 'p', orientation: 'HORIZONTAL', material: 'realistic', image_prompt: 'i', clip_prompts: ['a'], kol_enabled: false }
  for (const [stored, expected] of [[OMNI, OMNI], [FAST, FAST], [LOW_PRIORITY, LOW_PRIORITY], ['future_model_x', 'future_model_x'], [null, null], [undefined, null]])
    assert.equal(api.inputBatchAPI.toDraft({ ...base, video_model_key: stored }).video_model_key, expected, String(stored))
})
test('Auto Batch: saving a stored plan never rewrites a historical NULL, legacy or unknown model', async () => {
  const bodies = []
  global.fetch = async (_, options) => { bodies.push(JSON.parse(options.body)); return { ok: true, json: async () => ({}) } }
  const draft = model => ({ ...autoHelpers.emptyDraft, name: 'Lô', flowkit_project_id: 'p', image_prompt: 'i', clip_prompts: ['a'], video_model_key: model })
  await api.inputBatchAPI.update('plan', draft(null), 't1', null)               // NULL plan viewed and saved
  await api.inputBatchAPI.update('plan', draft(LOW_PRIORITY), 't1', LOW_PRIORITY) // legacy value untouched
  await api.inputBatchAPI.update('plan', draft('future_model_x'), 't1', 'future_model_x') // unknown value untouched
  await api.inputBatchAPI.update('plan', draft(LITE), 't1', LITE)               // unchanged normal value
  for (const body of bodies) assert.ok(!('video_model_key' in body), JSON.stringify(body))
  await api.inputBatchAPI.update('plan', draft(OMNI), 't1', LITE)               // an explicit change is sent
  await api.inputBatchAPI.update('plan', draft(FAST), 't1', null)               // explicit pick on a NULL plan
  assert.equal(bodies.length, 6)
  assert.equal(bodies[4].video_model_key, OMNI); assert.equal(bodies[5].video_model_key, FAST)
  assert.ok(bodies.every(body => body.expected_updated_at === 't1'))
})
test('model errors use the existing error handling: frozen model gets a Vietnamese message, others keep their detail', () => {
  assert.equal(api.uploadMessage(new Error('API 409: {"detail":"The video model cannot change after clip generation has started."}')), 'Không thể đổi model video sau khi đã bắt đầu tạo clip.')
  assert.equal(api.uploadMessage(new Error('API 409: {"detail":"Only an active draft can be edited."}')), 'Only an active draft can be edited.')
  assert.match(api.uploadMessage(new Error('network down')), /Không tải được ảnh/)   // unchanged generic fallback
  assert.match(autoHelpers.friendlyError(new Error('API 422: {"detail":"Video model \'x\' is not supported for production."}')), /từ chối yêu cầu \(mã 422\)/)
  assert.match(autoHelpers.friendlyError(new Error('API 409: {"detail":"The video model cannot change after clip generation has started."}')), /từ chối yêu cầu \(mã 409\)/)
})

test('unusual-activity rejection shows the actionable Vietnamese message and adds no retry button', () => {
  const rejected = { ...job, status: 'FAILED', current_stage: 'GENERATING_IMAGE', can_retry_reference: false, final_video: null,
    error: 'PUBLIC_ERROR_UNUSUAL_ACTIVITY: Google Flow rejected the image request because unusual activity was detected.' }
  const message = html(e(ui.ProductionStatusMessage, { job: rejected }))
  for (const copy of ['phát hiện hoạt động bất thường', 'không tự gửi lại', 'đăng nhập lại Google Flow', 'google.com và labs.google', 'Tạo bản tương tự'])
    assert.ok(message.includes(copy), copy)
  assert.ok(message.includes('role="alert"'))
  assert.ok(!message.includes('Tạo ảnh chưa thành công'))
  // The existing run/continue button stays disabled for this failure; no new button appears.
  const detail = html(e(ui.ProductionDetailView, { job: rejected, busy: false, onRun() {}, onRemove() {} }))
  const buttons = [...detail.matchAll(/<button[^>]*>([^<]*)<\/button>/g)]
  assert.deepEqual(buttons.map(m => m[1]), ['Thử lại / Tiếp tục'])
  assert.match(buttons[0][0], /disabled/)
  // Unrelated failure messages are unchanged.
  const other = html(e(ui.ProductionStatusMessage, { job: { ...rejected, error: 'A production step failed. Successful outputs are preserved; targeted retry requires review.' } }))
  assert.ok(other.includes('Tạo ảnh chưa thành công') && !other.includes('hoạt động bất thường'))
})


test('Auto Batch summary combines saved and pending photos, shows persisted preset and never mutates inputs', () => {
  const { AutoBatchSummary } = require('../src/production/AutoBatchSummary.tsx')
  const draft = { ...autoHelpers.emptyDraft, name: 'Batch', flowkit_project_id: 'p2', video_model_key: 'abra_i2v_8s', orientation: 'VERTICAL', image_prompt: 'Scene', clip_prompts: ['A', 'B'], kol_enabled: true }
  const plan = { items: [{ id: 'one' }, { id: 'two' }], preset_name_at_creation: 'Saved preset' }
  const before = JSON.stringify({ draft, plan })
  const markup = html(e(AutoBatchSummary, { draft, plan, projects: [{ id: 'p2', name: 'Project Two' }], pendingCount: 3, pendingKol: true }))
  for (const text of ['Project Two', 'Omni 1.1 Flash', 'Dọc · 9:16', 'Saved preset', 'Đang bật · ảnh chờ tải', '<strong>5</strong>', '<strong>10</strong>']) assert.ok(markup.includes(text), text)
  assert.equal(JSON.stringify({ draft, plan }), before)
})

test('Auto Batch summary makes missing images, prompts and KOL visible without changing validation', () => {
  const { AutoBatchSummary } = require('../src/production/AutoBatchSummary.tsx')
  const markup = html(e(AutoBatchSummary, { draft: { ...autoHelpers.emptyDraft, kol_enabled: true, video_model_key: 'unknown_model' }, plan: null, projects: [], pendingCount: 0, pendingKol: false }))
  for (const text of ['Cần bổ sung:', 'Tên lô', 'Ảnh sản phẩm', 'Prompt cho từng clip', 'Đang bật · cần chọn ảnh', 'Model đã lưu không nằm']) assert.ok(markup.includes(text), text)
})

for (const state of ['CLEANED','PENDING']) test('cleanup detail has no intermediate preview request for '+state+'; final stays accessible', () => {
  const metadata={local_cleanup:{state,run_id:'cleanup'}}
  const cleaned={...job,generated_image:{id:'image',status:'COMPLETED',file_url:null,metadata},clips:job.clips.map(c=>({...c,output_video:{...c.output_video,file_url:null,metadata}}))}
  const markup=html(e(ui.ProductionDetailView,{job:cleaned,busy:false,onRun(){},onRemove(){}}))
  assert.ok(markup.includes(state==='CLEANED'?'Đã dọn file local':'Kết quả dọn file local cần kiểm tra'))
  assert.ok(!markup.includes('<img'))
  assert.ok(!markup.includes('/assets/image/file')&&!markup.includes('/assets/clip/file'))
  assert.ok(!markup.includes('Tải lại ảnh'))
  assert.ok(markup.includes('src="/api/production/assets/final/file"'))
  assert.deepEqual(downloadItems([cleaned]).map(item => item.url), ['/api/production/assets/final/file?download=true'])
})
