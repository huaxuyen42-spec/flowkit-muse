/* Focused Task 09E helper/component coverage using the existing node:test setup. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')
const resolve = Module._resolveFilename
Module._resolveFilename = function (name, ...args) { return resolve.call(this, name.startsWith('@/') ? path.resolve(__dirname, '../src', name.slice(2)) : name, ...args) }
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (module, filename) => { module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true } }).outputText, filename) }
require.extensions['.css'] = () => {}
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const { MemoryRouter } = require('react-router-dom')
const helpers = require('../src/production/customBatchHelpers.ts')
const page = require('../src/production/CustomBatchPage.tsx')
const defaults = { flowkit_project_id: '10000000-0000-4000-8000-000000000001', orientation: 'HORIZONTAL', material: 'realistic', image_prompt: '', clip_prompts: ['', ''], applied_preset: null }

test('Custom Batch preserves tab binding in new rows, copies, recovery and the bulk payload', () => {
  const binding = { project_id:defaults.flowkit_project_id, account_path:'/u/1', tab_id:2, connection_id:'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee' }
  const bound = {...defaults, flow_target:binding}
  const original = helpers.newCustomJob(bound), copy = helpers.duplicateCustomJob(original)
  assert.deepEqual(page.bulkBody([original, copy]).jobs.map(j => j.flow_target), [binding, binding])
  const recovered = JSON.parse(helpers.recoveryValue(bound, [original]))
  assert.deepEqual(recovered.defaults.flow_target, binding)
  assert.deepEqual(recovered.jobs[0].flow_target, binding)
})
const preset = { id: '20000000-0000-4000-8000-000000000001', name: 'Task10E', flowkit_project_id: defaults.flowkit_project_id, orientation: 'VERTICAL', material: 'realistic', image_prompt: 'Image A', clip_prompts: ['A1', 'A2'], kol_enabled: true, kol_asset: { id: '30000000-0000-4000-8000-000000000001', file_url: '/kol', metadata: { filename: 'kol.png' } } }

test('Custom preset ignores legacy targets and preserves current target, files and existing rows', () => {
  for (const account of [1, 2, 3, null]) {
    const binding = account ? { project_id: `project${account}`, account_path: `/u/${account}`, tab_id: account } : undefined
    const current = { ...defaults, flowkit_project_id: binding?.project_id || '', flow_target: binding, video_model_key: 'veo_3_1_i2v_lite' }
    const files = [new File(['product'], 'product.png')]
    const existing = { ...helpers.newCustomJob(current), name: 'Draft row', files }
    const snapshot = JSON.stringify(existing)
    const config = helpers.applyCustomPreset({ ...preset, flowkit_project_id: 'legacy', flow_target: { project_id: 'legacy' }, video_model_key: 'abra_i2v_8s' })
    assert.equal(Object.hasOwn(config, 'flowkit_project_id'), false)
    assert.equal(Object.hasOwn(config, 'flow_target'), false)
    const applied = { ...current, ...config }
    assert.equal(applied.flowkit_project_id, current.flowkit_project_id)
    assert.equal(applied.flow_target, binding)
    assert.equal(applied.video_model_key, 'abra_i2v_8s')
    assert.equal(JSON.stringify(existing), snapshot)
    assert.equal(existing.files, files)
    const row = helpers.newCustomJob(applied)
    assert.equal(row.flowkit_project_id, current.flowkit_project_id)
    assert.equal(row.flow_target, binding)
    assert.deepEqual(row.clip_prompts, preset.clip_prompts)
    assert.equal(({ ...current, ...helpers.applyCustomPreset(preset) }).video_model_key, current.video_model_key)
  }
  assert.match(fs.readFileSync(path.resolve(__dirname, '../src/production/CustomBatchPage.tsx'), 'utf8'), /setDefaults\(current => \(\{ \.\.\.current, \.\.\.applyCustomPreset\(preset\) \}\)\)/)
})

test('mode chooser exposes Auto and Custom routes without product-category warning', () => {
  const html = renderToStaticMarkup(React.createElement(MemoryRouter, null, React.createElement(page.ProductionBulkChooserPage)))
  assert.match(html, /Tự động/); assert.match(html, /Tùy chỉnh/)
  assert.match(html, /\/production\/bulk\/auto/); assert.match(html, /\/production\/bulk\/custom/)
  assert.doesNotMatch(html, /cùng loại|same category/i)
})

test('new rows inherit defaults and independent clip changes do not mutate siblings', () => {
  const a = helpers.newCustomJob(defaults), b = helpers.newCustomJob(defaults)
  a.image_prompt = 'A'; b.image_prompt = 'B'; a.clip_prompts = ['A1']
  assert.equal(b.clip_prompts.length, 2); assert.equal(b.image_prompt, 'B')
  assert.notEqual(a.client_row_id, b.client_row_id)
})

test('duplicate copies editable config with isolated arrays and files', () => {
  const source = { ...helpers.newCustomJob(defaults), name: 'Video A', image_prompt: 'Image A', clip_prompts: ['A1','A2'], files: [new File(['x'], 'a.png')] }
  const copy = helpers.duplicateCustomJob(source)
  assert.notEqual(copy.client_row_id, source.client_row_id); assert.match(copy.name, /bản sao/)
  assert.deepEqual(copy.clip_prompts, source.clip_prompts); assert.notEqual(copy.clip_prompts, source.clip_prompts)
  copy.files.splice(0); assert.equal(source.files.length, 1)
})

test('validation reports per-row names, image prompts, clip bounds and empty ordered prompts', () => {
  const jobs = [helpers.newCustomJob(defaults), { ...helpers.newCustomJob(defaults), name: 'B', image_prompt: 'Image', clip_prompts: ['ok', ''] }]
  const errors = helpers.validateCustomJobs(jobs)
  assert.ok(errors.some(e => e.includes('Video 1 chưa có tên')))
  assert.ok(errors.some(e => e.includes('Video 1 chưa có prompt')))
  assert.ok(errors.some(e => e.includes('Prompt clip 2 của Video 2')))
})

test('strict JSON preview accepts only allowlisted config and creates no request', () => {
  const rows = helpers.parseCustomJson(JSON.stringify([{ name: 'A', image_prompt: 'Image A', clip_prompts: ['A1'] }, { name: 'B', image_prompt: 'Image B', clip_prompts: ['B1','B2','B3'], orientation: 'VERTICAL' }]), defaults)
  assert.equal(rows.length, 2); assert.equal(rows[0].flowkit_project_id, defaults.flowkit_project_id)
  assert.equal(rows[1].clip_prompts.length, 3); assert.equal(rows[1].orientation, 'VERTICAL')
})

test('malformed JSON and every unknown/server-managed field are rejected as a whole', () => {
  assert.throws(() => helpers.parseCustomJson('{bad', defaults), /JSON không hợp lệ/)
  for (const field of ['id','status','stage','archived','created_at','attempts','generated_asset_id','media_id','request_id','final_video','execution_batch_id','references','local_path','url']) {
    assert.throws(() => helpers.parseCustomJson(JSON.stringify([{ name: 'A', image_prompt: 'I', clip_prompts: ['C'], [field]: 'unsafe' }]), defaults), /không được phép/)
  }
})

test('preset snapshot becomes detached common defaults and only new rows inherit provenance and ordered prompts', () => {
  const common = { ...defaults, ...helpers.applyCustomPreset(preset) }
  const existing = { ...helpers.newCustomJob(defaults), name: 'Existing', image_prompt: 'Manual', clip_prompts: ['Manual clip'] }
  const fresh = helpers.newCustomJob(common)
  assert.equal(existing.image_prompt, 'Manual'); assert.deepEqual(existing.clip_prompts, ['Manual clip'])
  assert.equal(fresh.orientation, 'VERTICAL'); assert.equal(fresh.image_prompt, 'Image A'); assert.deepEqual(fresh.clip_prompts, ['A1', 'A2'])
  assert.equal(fresh.preset_id, preset.id); assert.equal(fresh.preset_kol_asset_id, preset.kol_asset.id)
  common.clip_prompts[1] = 'edited current common'; assert.equal(preset.clip_prompts[1], 'A2'); assert.equal(fresh.clip_prompts[1], 'A2')
})

test('bulk materialization payload preserves resolved overrides and immutable provenance', () => {
  const common = { ...defaults, ...helpers.applyCustomPreset(preset) }
  const inherited = { ...helpers.newCustomJob(common), name: 'One' }
  const overridden = { ...helpers.newCustomJob(common), name: 'Two', image_prompt: 'Image B', clip_prompts: ['A1', 'B2'] }
  const body = page.bulkBody([inherited, overridden])
  assert.equal(body.jobs[0].image_prompt, 'Image A'); assert.equal(body.jobs[1].image_prompt, 'Image B')
  assert.deepEqual(body.jobs[1].clips.map(c => c.prompt), ['A1', 'B2'])
  assert.equal(body.jobs[0].preset_name_at_creation, 'Task10E'); assert.equal(body.jobs[1].preset_kol_asset_id, preset.kol_asset.id)
})

test('recovery excludes bytes and stores order, text, defaults, and safe file hints', () => {
  const jobs = [{ ...helpers.newCustomJob(defaults), name: 'A', files: [new File(['secret'], 'a.png', { type: 'image/png' })] }]
  const value = JSON.parse(helpers.recoveryValue(defaults, jobs))
  assert.equal(value.version, 2); assert.equal(value.jobs[0].name, 'A'); assert.equal(value.jobs[0].file_hints[0].name, 'a.png')
  assert.equal(value.jobs[0].files, undefined); assert.doesNotMatch(JSON.stringify(value), /secret/)
})

/* Stage 3: one shared Video Model for the whole batch. Offline only. */
const LITE = 'veo_3_1_i2v_lite', FAST = 'veo_3_1_i2v_s_fast_ultra', OMNI = 'abra_i2v_8s'

test('Video Model: the one shared model is copied into every job; one-argument callers get Lite', () => {
  const jobs = ['A', 'B', 'C'].map(name => ({ ...helpers.newCustomJob(defaults), name }))
  for (const model of [LITE, FAST, OMNI]) assert.deepEqual(page.bulkBody(jobs, model).jobs.map(job => job.video_model_key), [model, model, model])
  assert.deepEqual(page.bulkBody(jobs).jobs.map(job => job.video_model_key), [LITE, LITE, LITE])
  assert.deepEqual(page.bulkBody(jobs, undefined).jobs.map(job => job.video_model_key), [LITE, LITE, LITE])
  // The existing per-job payload is otherwise unchanged.
  const [first] = page.bulkBody(jobs, OMNI).jobs
  assert.deepEqual(Object.keys(first).sort(), ['client_row_id', 'clips', 'flowkit_project_id', 'image_prompt', 'material', 'name', 'orientation', 'preset_id', 'preset_kol_asset_id', 'preset_name_at_creation', 'video_model_key'])
})

test('Video Model: Custom Batch shows one selector defaulting to Lite, Quality disabled, with the apply-to-all hint', () => {
  const markup = renderToStaticMarkup(React.createElement(MemoryRouter, null, React.createElement(page.CustomBatchPage)))
  const block = /Video Model<select[\s\S]*?<\/select>/.exec(markup)?.[0] ?? ''
  assert.equal((markup.match(/Video Model</g) || []).length, 1)   // shared, not one per job row
  const options = [...block.matchAll(/<option([^>]*)>([^<]*)<\/option>/g)].map(m => ({ value: /value="([^"]*)"/.exec(m[1])?.[1], selected: /\bselected\b/.test(m[1]), disabled: /\bdisabled\b/.test(m[1]) }))
  assert.deepEqual(options.map(option => option.value), [LITE, FAST, OMNI, '__quality_unavailable'])
  assert.deepEqual(options.filter(option => option.selected).map(option => option.value), [LITE])
  assert.deepEqual(options.filter(option => option.disabled).map(option => option.value), ['__quality_unavailable'])
  assert.ok(markup.includes('Áp dụng cho tất cả video trong lần lưu này.'))
  assert.doesNotMatch(markup, /low_priority|Low Priority/i)
})

test('Video Model: restore, preset apply and clear keep the shared model consistent; JSON import takes the shared value', () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../src/production/CustomBatchPage.tsx'), 'utf8')
  assert.ok(source.includes('setDefaults({ ...initialDefaults, ...value.defaults })'))                 // old snapshots without a model get Lite
  assert.ok(source.includes('setDefaults(current => ({ ...current, ...applyCustomPreset(preset) }))')) // legacy presets keep model; recorded presets apply it
  assert.ok(source.includes('bulkBody(jobs, defaults.video_model_key)'))
  assert.ok(source.includes("video_model_key: DEFAULT_VIDEO_MODEL }"))                                 // clear/initial = Lite
  const recovered = JSON.parse(helpers.recoveryValue({ ...defaults, video_model_key: OMNI }, []))
  assert.equal(recovered.defaults.video_model_key, OMNI)                                              // persisted with the draft
  assert.throws(() => helpers.parseCustomJson(JSON.stringify([{ name: 'a', image_prompt: 'b', clip_prompts: ['c'], video_model_key: OMNI }]), defaults), /không được phép/)
})

test('routes and save implementation use one bulk draft request and never invoke generation', () => {
  const app = fs.readFileSync(path.resolve(__dirname, '../src/App.tsx'), 'utf8')
  const source = fs.readFileSync(path.resolve(__dirname, '../src/production/CustomBatchPage.tsx'), 'utf8')
  for (const route of ['/production/bulk','/production/bulk/auto','/production/bulk/custom']) assert.ok(app.includes(`path="${route}"`))
  assert.ok(source.includes("'/api/production/jobs/bulk'")); assert.ok(source.includes("'Idempotency-Key'")); assert.ok(source.includes('Lưu tất cả bản nháp'))
  assert.doesNotMatch(source, /\/run|input-batches.*execute|createBatch|ProductionBatch/)
})
