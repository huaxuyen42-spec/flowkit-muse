/* Focused Auto Batch create-idempotency suite (2026-09-22 live smoke-test bugfix).
 *
 * Regression for: POST /api/production/input-batches answered 409
 * "This idempotency key was used for different input." after the operator edited
 * the plan, and the dashboard reported it as an agent-connection failure.
 *
 * Same harness as production.test.cjs: node:test plus the existing TypeScript
 * compiler hook. Storage is mocked; no network, no Flow call and no generation. */
const { test } = require('node:test')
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

const helpers = require('../src/production/autoBatchHelpers.ts')
/* Loaded lazily so the source-level reproduction can fail on its own. */
const idem = () => require('../src/production/autoBatchIdempotency.ts')
const pageSource = fs.readFileSync(path.resolve(__dirname, '../src/production/AutoBatchPage.tsx'), 'utf8')

const PROJECT = '11111111-1111-4111-8111-111111111111'
const draftOf = overrides => ({
  name: 'Lô sản phẩm mùa hè', flowkit_project_id: PROJECT, orientation: 'HORIZONTAL', material: 'realistic',
  image_prompt: 'Ảnh sản phẩm trên bàn gỗ, ánh sáng ban mai', clip_prompts: ['Cận cảnh sản phẩm', 'Xoay sản phẩm'],
  kol_enabled: false, pending_file_names: [], ...overrides,
})
const fileOf = (name, size = 2048, lastModified = 1700000000000) => new File([new Uint8Array(size)], name, { type: 'image/png', lastModified })
const FIVE = ['IMG_2478.PNG', 'IMG_2486.PNG', 'IMG_2496.PNG', 'IMG_2503.PNG', 'IMG_2511.PNG'].map(name => fileOf(name))
const KOL = fileOf('kol.png', 4096)

test('tab/account/connection are part of the Auto Batch snapshot and create identity', () => {
  const api = require('../src/production/api.ts')
  const binding = { project_id: PROJECT, account_path: '/u/1', tab_id: 2, connection_id: 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee' }
  const draft = draftOf({flow_target:binding})
  assert.deepEqual(api.inputBatchBody(draft).flow_target, binding)
  assert.deepEqual(api.inputBatchAPI.toDraft(draft).flow_target, binding)
  for (const changed of [{...binding, tab_id:3}, {...binding, account_path:'/u/0'}, {...binding, connection_id:PROJECT}]) {
    assert.notEqual(idem().attemptFingerprint(draft, FIVE, null), idem().attemptFingerprint({...draft, flow_target:changed}, FIVE, null))
  }
})

function store() {
  const map = new Map()
  return { map, getItem: key => map.has(key) ? map.get(key) : null, setItem: (key, value) => map.set(key, String(value)), removeItem: key => map.delete(key) }
}
let counter = 0
const keyGen = () => `key-${++counter}`
/** One logical submit: read the persisted attempt, fingerprint the payload, reuse or mint. */
const submit = (storage, draft, files = FIVE, kol = null) => idem().nextAttemptKey(draft, files, kol, storage, keyGen)

test('regression: changing the plan payload stops the previous create key from being reused', () => {
  counter = 0
  const storage = store()
  const first = submit(storage, draftOf())
  assert.equal(first.key, 'key-1')
  // Retrying the exact same payload (double click / lost response) reuses the key.
  assert.equal(submit(storage, draftOf()).key, 'key-1')
  // The operator edits the plan: payload B must NOT be sent with key-1.
  const edited = submit(storage, draftOf({ name: 'Lô mùa hè 2026' }))
  assert.notEqual(edited.key, first.key)
  assert.equal(edited.key, 'key-2')
  assert.notEqual(edited.fingerprint, first.fingerprint)
})

test('regression: Auto Batch no longer sends one persisted key for every payload', () => {
  assert.doesNotMatch(pageSource, /keyFor\(CREATE_KEY\)/)
  assert.doesNotMatch(pageSource, /inputBatchAPI\.create\(draft, keyFor/)
  assert.match(pageSource, /nextAttemptKey\(draft, files,/)
  assert.match(pageSource, /discardAttempt\(\)/)
  assert.match(pageSource, /isIdempotencyConflict\(/)
})

test('same payload retry and double click keep one logical key', () => {
  counter = 0
  const storage = store()
  const keys = [submit(storage, draftOf()).key, submit(storage, draftOf()).key, submit(storage, draftOf()).key]
  assert.deepEqual(keys, ['key-1', 'key-1', 'key-1'])
  assert.equal(counter, 1)
})

test('a network failure followed by a retry of the same payload reuses the key', () => {
  counter = 0
  const storage = store()
  const first = submit(storage, draftOf())
  assert.match(helpers.friendlyError(new TypeError('Failed to fetch')), /kiểm tra kết nối agent/)
  assert.equal(submit(storage, draftOf()).key, first.key)
})

test('name, prompt, clip, project, orientation, material and preset edits each mint a new key', () => {
  const cases = [
    ['batch name', { name: 'Lô khác' }],
    ['image prompt', { image_prompt: 'Ảnh sản phẩm trên đá cẩm thạch' }],
    ['clip prompt', { clip_prompts: ['Cận cảnh sản phẩm', 'Cận cảnh nhãn mác'] }],
    ['clip count', { clip_prompts: ['Cận cảnh sản phẩm', 'Xoay sản phẩm', 'Đóng gói'] }],
    ['Flow project', { flowkit_project_id: '22222222-2222-4222-8222-222222222222' }],
    ['orientation', { orientation: 'VERTICAL' }],
    ['material', { material: '3d_pixar' }],
    ['KOL enable', { kol_enabled: true }],
    ['applied preset', { applied_preset: { preset_id: 'preset1', preset_name_at_creation: 'KOL dọc', preset_kol_asset_id: null, kol_asset: null } }],
    ['preset KOL snapshot', { kol_enabled: true, applied_preset: { preset_id: 'preset1', preset_name_at_creation: 'KOL dọc', preset_kol_asset_id: 'asset1', kol_asset: null } }],
    ['preset rename snapshot', { applied_preset: { preset_id: 'preset1', preset_name_at_creation: 'Tên preset mới', preset_kol_asset_id: null, kol_asset: null } }],
  ]
  for (const [label, overrides] of cases) {
    counter = 0
    const storage = store()
    const base = submit(storage, draftOf())
    assert.equal(submit(storage, draftOf()).key, base.key, `${label}: unchanged payload must reuse the key`)
    const changed = submit(storage, draftOf(overrides))
    assert.notEqual(changed.key, base.key, `${label}: change must mint a new key`)
    assert.equal(submit(storage, draftOf(overrides)).key, changed.key, `${label}: retry of the edited payload must reuse its key`)
  }
})

test('Ref A add, remove, reorder and KOL file changes each mint a new key', () => {
  const cases = [
    ['added Ref A', FIVE.concat([fileOf('IMG_2520.PNG')]), null],
    ['removed Ref A', FIVE.slice(0, 4), null],
    ['reordered Ref A', [FIVE[1], FIVE[0], ...FIVE.slice(2)], null],
    ['other file name', [fileOf('test_product_1.png'), ...FIVE.slice(1)], null],
    ['other file size', [fileOf(FIVE[0].name, 4096), ...FIVE.slice(1)], null],
    ['added KOL file', FIVE, KOL],
  ]
  for (const [label, files, kol] of cases) {
    counter = 0
    const storage = store()
    const draft = draftOf({ kol_enabled: Boolean(kol) })
    const base = submit(storage, draft, FIVE, null)
    const changed = submit(storage, draft, files, kol)
    assert.notEqual(changed.key, base.key, `${label}: change must mint a new key`)
    assert.equal(submit(storage, draft, files, kol).key, changed.key, `${label}: retry must reuse its key`)
  }
})

test('a semantically identical rerender keeps the same key', () => {
  counter = 0
  const storage = store()
  const first = submit(storage, draftOf(), FIVE, null)
  // Fresh object/array instances with identical server-semantic values.
  const rerendered = { ...draftOf(), clip_prompts: ['Cận cảnh sản phẩm', 'Xoay sản phẩm'], pending_file_names: ['IMG_2478.PNG'] }
  const files = FIVE.map(file => fileOf(file.name, file.size, file.lastModified))
  assert.equal(idem().attemptFingerprint(rerendered, files, null), first.fingerprint)
  assert.equal(submit(storage, rerendered, files, null).key, first.key)
  assert.equal(counter, 1)
})

test('the attempt survives a reload and stays bound to one exact payload', () => {
  counter = 0
  const storage = store()
  const first = submit(storage, draftOf())
  assert.deepEqual(JSON.parse(storage.getItem(idem().AUTO_ATTEMPT_KEY)), first)
  // Same storage after a reload with the same payload replays instead of duplicating.
  assert.equal(submit(storage, draftOf()).key, first.key)
  const edited = submit(storage, draftOf({ material: 'anime' }))
  assert.notEqual(edited.key, first.key)
})

test('an unverifiable legacy create key is discarded instead of being reused for new input', () => {
  counter = 0
  const storage = store()
  storage.setItem(idem().LEGACY_CREATE_KEY, 'legacy-key-with-unknown-payload')
  const attempt = submit(storage, draftOf())
  assert.notEqual(attempt.key, 'legacy-key-with-unknown-payload')
  assert.equal(attempt.key, 'key-1')
  assert.equal(storage.getItem(idem().LEGACY_CREATE_KEY), null)
})


test('an idempotency conflict explains the changed plan instead of blaming the agent connection', () => {
  const conflict = new Error('API 409: ' + JSON.stringify({ detail: 'This idempotency key was used for different input.' }))
  assert.equal(helpers.isIdempotencyConflict(conflict), true)
  const text = helpers.friendlyError(conflict)
  assert.match(text, /Kế hoạch đã thay đổi so với lần gửi trước/)
  assert.doesNotMatch(text, /kiểm tra kết nối/)
  assert.equal(helpers.isIdempotencyConflict(new Error('API 409: ' + JSON.stringify({ detail: 'Materialized input batches cannot be changed.' }))), false)
  assert.equal(helpers.isIdempotencyConflict(new TypeError('Failed to fetch')), false)
})

test('other 409 domain conflicts and answered API failures never read as connection problems', () => {
  const of = detail => helpers.friendlyError(new Error('API 409: ' + JSON.stringify({ detail })))
  const conflicts = {
    'Materialized input batches cannot be changed.': /đã tạo job nên không thể chỉnh sửa/,
    'The input batch changed; reload before saving.': /cập nhật ở nơi khác/,
    'This input batch was already materialized.': /đã tạo job ở phiên trước/,
    'Enable KOL before uploading its reference.': /bật KOL/,
    'No eligible safe jobs remain for this target.': /đủ điều kiện/,
  }
  for (const [detail, pattern] of Object.entries(conflicts)) {
    assert.match(of(detail), pattern, detail)
    assert.doesNotMatch(of(detail), /kiểm tra kết nối/, detail)
  }
  assert.doesNotMatch(helpers.friendlyError(new Error('API 422: ' + JSON.stringify({ detail: 'Unsupported image type.' }))), /kiểm tra kết nối/)
  assert.doesNotMatch(helpers.friendlyError(new Error('API 500: Internal Server Error')), /kiểm tra kết nối/)
  // Existing project/material guidance keeps working through the status prefix.
  assert.match(helpers.friendlyError(new Error('API 422: ' + JSON.stringify({ detail: 'Select an active FlowKit project.' }))), /chọn một dự án Flow/)
  assert.match(helpers.friendlyError(new Error('API 422: ' + JSON.stringify({ detail: 'material is invalid' }))), /Phong cách/)
})

test('genuine transport failures keep connection guidance and never rotate the key', () => {
  assert.match(helpers.friendlyError(new TypeError('Failed to fetch')), /kiểm tra kết nối agent/)
  assert.match(helpers.friendlyError(new Error('NetworkError when attempting to fetch resource.')), /kiểm tra kết nối agent/)
  assert.match(helpers.friendlyError(new Error('opaque backend failure')), /kiểm tra kết nối agent/)
  counter = 0
  const storage = store()
  const first = submit(storage, draftOf())
  assert.equal(submit(storage, draftOf()).key, first.key)
})

test('a confirmed conflict drops the attempt so the next submit uses a new key', () => {
  counter = 0
  const storage = store()
  const first = submit(storage, draftOf())
  idem().discardAttempt(storage)
  assert.equal(storage.getItem(idem().AUTO_ATTEMPT_KEY), null)
  const retried = submit(storage, draftOf())
  assert.notEqual(retried.key, first.key)
  assert.equal(idem().readAttempt(storage).key, retried.key)
})

test('Video Model: changing only the model mints a new create key; the same model replays its key', () => {
  counter = 0
  const storage = store()
  const lite = submit(storage, draftOf({ video_model_key: 'veo_3_1_i2v_lite' }))
  const again = submit(storage, draftOf({ video_model_key: 'veo_3_1_i2v_lite' }))
  assert.equal(again.key, lite.key); assert.equal(again.fingerprint, lite.fingerprint)
  const omni = submit(storage, draftOf({ video_model_key: 'abra_i2v_8s' }))
  assert.notEqual(omni.key, lite.key); assert.notEqual(omni.fingerprint, lite.fingerprint)
  const fast = submit(storage, draftOf({ video_model_key: 'veo_3_1_i2v_s_fast_ultra' }))
  assert.notEqual(fast.fingerprint, omni.fingerprint)
  assert.match(lite.fingerprint, /"video_model_key":"veo_3_1_i2v_lite"/)
  // A pre-selector draft (no model) still fingerprints deterministically.
  assert.equal(submit(storage, draftOf()).fingerprint, submit(storage, draftOf({ video_model_key: undefined })).fingerprint)
})
