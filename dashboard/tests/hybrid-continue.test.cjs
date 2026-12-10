/* HYBRID "Tiếp tục tạo video cho N sản phẩm": the 202 payload of /vids/start is
 * the Tab-3 video review (groups), never the Tab-2 image review (items/counts).
 * Storing it as the image review crashed the whole app on 2026-10-29. These
 * tests pin the payload contract, the follow-the-work decision for 0/1/many
 * blocked/errors, and the worker/clip status split for 0/1/many clips.
 * No network, no React render, no generation. */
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

const helpers = require('../src/production/phasedReviewHelpers.ts')
const source = name => fs.readFileSync(path.resolve(__dirname, '../src', name), 'utf8')

const clip = (overrides = {}) => ({ status: 'GENERATING', block_reason: null, vids: null, ...overrides })
const summary = (overrides = {}) => ({
  requested: 2, approved: ['j1', 'j2'], already_approved: [], submitted: [], skipped: [], blocked: [], errors: [],
  scheduler: { started: true, owned: true, running: true, scope_size: 4, owner: 'flowkit:b1:x', reason: null, max_concurrent_generations: 3 },
  ...overrides,
})
/* Shape of the real 202 reply captured on Production at 19:21:16 (fields kept). */
const startPayload = (action = summary()) => ({
  batch_id: 'b1', eligible_count: 0, action,
  groups: [{ job_id: 'j1', name: 'SP 01', position: 1, source_url: '/api/production/assets/a/file', ready: false, review_mode: 'HYBRID', final_state: 'Chưa đủ clip', clips: [clip({ vids: { status: 'SUBMITTED', lab_status: 'running', lab_task_id: 'task_1' } })] }],
})
const imageReview = () => ({
  batch_id: 'b1', review_mode: 'HYBRID', phase: 'IMAGE_REVIEW', total: 1,
  counts: { NOT_STARTED: 0, GENERATING: 0, REGENERATING: 0, WAITING: 0, READY: 1, FAILED: 0, UNKNOWN: 0 },
  items: [{ job_id: 'j1' }], can_continue: true, continue_block_reason: null, eligible_count: 1,
})

test('the start payload is the video review and reads items/counts as undefined', () => {
  const payload = startPayload(), image = imageReview()
  assert.deepEqual(Object.keys(image).filter(k => ['items', 'counts', 'total'].includes(k)).sort(), ['counts', 'items', 'total'])
  assert.equal('items' in payload, false)
  assert.equal('counts' in payload, false)
  assert.equal('total' in payload, false)
  // The exact expression the image tab runs on every render; it threw on 2026-10-29.
  assert.throws(() => payload.items.filter(() => true), { name: 'TypeError', message: /reading 'filter'/ })
  assert.deepEqual(image.items.filter(() => true), [{ job_id: 'j1' }])
})

test('Quản lý ảnh reloads itself after start instead of storing the video payload', () => {
  const image = source('production/PhasedImageReview.tsx')
  const start = image.slice(image.indexOf('async function startVideos()'), image.indexOf('async function chooseVersion'))
  assert.match(start, /const next = await vidsAPI\.startBatch\(batchId, jobIds\)[\s\S]{0,600}?void load\(\)/)
  assert.doesNotMatch(start, /setReview\(next\)/)
  assert.match(start, /canFollowContinue\(action\)/)
  // Types make the mix-up a compile error: startBatch is not a PhasedReview.
  assert.match(source('production/api.ts'), /startBatch:[\s\S]{0,120}?fetchAPI<VidsStartResult>/)
  const phased = source('production/types.ts').match(/export interface PhasedReview \{[\s\S]*?\n\}/)[0]
  assert.doesNotMatch(phased, /action\?:/)
  assert.match(source('production/types.ts'), /export interface VidsStartResult \{ action\?: VidsBulkSummary \}/)
})

test('follow the work only when nothing is blocked or errored (0/1/many)', () => {
  assert.equal(helpers.canFollowContinue(undefined), true)
  assert.equal(helpers.canFollowContinue(null), true)
  assert.equal(helpers.canFollowContinue(summary()), true)
  assert.equal(helpers.canFollowContinue({ blocked: [], errors: [] }), true)
  assert.equal(helpers.canFollowContinue(summary({ blocked: [{ job_id: 'j1', reason: 'Ảnh đang được tạo lại.' }] })), false)
  assert.equal(helpers.canFollowContinue(summary({ errors: [{ job_id: 'j1', clip_id: 'c1' }] })), false)
  assert.equal(helpers.canFollowContinue(summary({ blocked: [{}, {}], errors: [{}] })), false)
})

test('bulk notice counts 0/1/many blocked and reflects the scheduler truth', () => {
  const running = helpers.bulkActionLabel(summary())
  assert.match(running, /Đã chốt 2 ảnh/)
  assert.match(running, /gửi 0 clip/)
  assert.match(running, /LAB scheduler đang chạy cho lượt này/)
  const blocked = helpers.bulkActionLabel(summary({ blocked: [{ reason: 'Chưa có ảnh dùng được để tạo video.' }] }))
  assert.match(blocked, /1 sản phẩm bị chặn: Chưa có ảnh dùng được để tạo video/)
  const many = helpers.bulkActionLabel(summary({ blocked: [{ reason: 'a' }, { reason: 'b' }], errors: [{}, {}, {}] }))
  assert.match(many, /2 sản phẩm bị chặn: a/)
  assert.match(many, /3 lỗi cần kiểm tra/)
  assert.match(helpers.bulkActionLabel(summary({ scheduler: { started: false, running: false } })), /LAB scheduler chưa chạy/)
})

test('worker counter is workers, not clips (0/1/many)', () => {
  assert.equal(helpers.workerHeadline(null, 1), 'Đang tạo đồng thời: 0/1 video')
  assert.equal(helpers.workerHeadline({ active_generations: 1 }, 3), 'Đang tạo đồng thời: 1/3 video')
  assert.equal(helpers.workerHeadline({ active_generations: 3 }, 3), 'Đang tạo đồng thời: 3/3 video')
  assert.equal(helpers.workerHeadline({}, 2), 'Đang tạo đồng thời: 0/2 video')
  const video = source('production/PhasedVideoReview.tsx')
  assert.match(video, /workerHeadline\(scheduler, maxWorkers\)/)
  // A poll must never overwrite a value the operator is editing.
  assert.match(video, /!workersDirty\.current/)
  assert.match(video, /workersDirty\.current = true/)
})

test('0/1/many clips: a queued task is waiting, never running', () => {
  const queued = clip({ vids: { status: 'SUBMITTED', lab_status: 'queued', lab_task_id: 'task_q' } })
  const running = clip({ vids: { status: 'SUBMITTED', lab_status: 'running', lab_task_id: 'task_r' } })
  assert.deepEqual([].map(helpers.hybridClipState), [])
  assert.deepEqual(helpers.hybridClipState(queued), { label: 'Đang chờ', tone: 'waiting' })
  assert.deepEqual(helpers.hybridClipState(running), { label: 'Đang chạy', tone: 'running' })
  const many = [queued, running, running, running].map(helpers.hybridClipState)
  assert.deepEqual(many.map(state => state.label), ['Đang chờ', 'Đang chạy', 'Đang chạy', 'Đang chạy'])
  assert.equal(many.filter(state => state.tone === 'waiting').length, 1)
  assert.equal(many.filter(state => state.tone === 'running').length, 3)
  // The queued card keeps its hint and stays reusable; a running card is fenced.
  assert.equal(helpers.hybridQueuedTask(queued), true)
  assert.equal(helpers.hybridQueuedTask(running), false)
  assert.equal(helpers.hybridActionBlock({ ...queued, block_reason: 'Chờ task Google Vids hiện tại hoàn tất.' }), null)
  assert.equal(helpers.hybridActionBlock({ ...running, block_reason: 'Chờ task Google Vids hiện tại hoàn tất.' }), 'Chờ task Google Vids hiện tại hoàn tất.')
})

/* Handler-level regression: render the real image tab with a ticked READY
 * product, answer /vids/start with the real 202 shape, click "Tiếp tục tạo
 * video" and re-render. Before the fix the 202 payload replaced the image
 * review and this re-render threw; now the tab reloads and still has items. */
const imageTabFile = path.join(__dirname, '../src/production/PhasedImageReview.tsx')
const imageTabSource = fs.readFileSync(imageTabFile, 'utf8')
const imageStateIndex = name => {
  const at = imageTabSource.indexOf(`const [${name}, `)
  assert.ok(at > 0, `state ${name} not found`)
  return (imageTabSource.slice(0, at).match(/\buseState[<(]/g) || []).length
}
const imageReviewFixture = () => ({
  batch_id: 'B', review_mode: 'HYBRID', phase: 'IMAGE_REVIEW', total: 1,
  counts: { NOT_STARTED: 0, GENERATING: 0, REGENERATING: 0, WAITING: 0, READY: 1, FAILED: 0, UNKNOWN: 0 },
  can_continue: true, continue_block_reason: null, eligible_count: 1,
  items: [{ item_id: 'i1', position: 1, original_filename: 'a.png', ref_asset_url: null, job_id: 'j1', name: 'SP 01',
    job_status: 'DRAFT', error: null, image_prompt: 'p', image_state: 'READY', selected_asset_id: 'a1', selection: 'AUTO',
    current_asset_id: 'a1', ready_for_video: true, clips_started: false, clips_completed: 0, clips_total: 2,
    clip_state: 'NOT_STARTED', can_regenerate: true, regenerate_block_reason: null, auto_count: 0,
    versions: [{ asset_id: 'a1', version: 1, status: 'READY', decision: 'PENDING', prompt: null, preview_url: '/file', error: null, created_at: 'now' }] }],
})
function renderImageTab(state) {
  const jsx = ts.transpileModule(imageTabSource, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  }}).outputText
  let index = 0
  const values = { ...state }
  const hooks = {
    useState: initial => {
      const i = index++
      if (!(i in values)) values[i] = initial
      return [values[i], value => { values[i] = typeof value === 'function' ? value(values[i]) : value }]
    },
    useRef: current => ({ current }),
    useEffect: () => {},
    useCallback: fn => fn,
  }
  const mod = { exports: {} }
  const localRequire = Module.createRequire(imageTabFile)
  // Pause has real-hook coverage in phased-pause.test.cjs; this handler harness
  // has no React dispatcher for hooks called by imported modules.
  new Function('require', 'module', 'exports', jsx)(name => name === 'react' ? hooks
    : name === './PhasedPauseControls' ? { usePhasedPauseState: () => ({ videoPaused: false }), PhasedPauseButton: () => null }
    : localRequire(name), mod, mod.exports)
  const tree = mod.exports.PhasedImageReview({ batchId: 'B', orientation: 'VERTICAL', locked: false, onContinued: () => { values.__continued = (values.__continued || 0) + 1 } })
  return { tree, values }
}
const findNode = (node, predicate) => {
  if (Array.isArray(node)) { for (const child of node) { const found = findNode(child, predicate); if (found) return found } return undefined }
  if (!node || !node.props) return undefined
  if (predicate(node)) return node
  return findNode(node.props.children, predicate)
}

test('clicking Tiếp tục keeps the image review intact and opens the video tab', async () => {
  const startState = {
    [imageStateIndex('review')]: imageReviewFixture(),
    [imageStateIndex('selected')]: new Set(['j1']),
  }
  const view = renderImageTab(startState)
  const button = findNode(view.tree, node => typeof node.props.children === 'string' && /^Tiếp tục tạo video cho 1 sản phẩm$/.test(node.props.children))
  assert.ok(button && typeof button.props.onClick === 'function')
  const original = global.fetch, calls = []
  global.fetch = async (url, options) => {
    calls.push({ url: String(url), options: options || {} })
    if (String(url).endsWith('/vids/start')) return { ok: true, status: 202, json: async () => startPayload(), text: async () => '' }
    if (String(url).endsWith('/phased/review')) return { ok: true, status: 200, json: async () => imageReviewFixture(), text: async () => '' }
    throw new Error('unexpected URL: ' + url)
  }
  try {
    button.props.onClick()
    for (let i = 0; i < 12; i += 1) await new Promise(resolve => setImmediate(resolve))
  } finally { global.fetch = original }
  assert.deepEqual(calls.map(call => `${call.options.method || 'GET'} ${call.url}`), ['POST /api/production/input-batches/B/vids/start', 'GET /api/production/input-batches/B/phased/review'])
  assert.equal(view.values.__continued, 1)
  assert.ok(Object.values(view.values).some(value => typeof value === 'string' && /Đã chốt 2 ảnh/.test(value)))
  // The image state still holds the image review; re-rendering it cannot throw.
  const kept = view.values[imageStateIndex('review')]
  assert.equal(Array.isArray(kept.items), true)
  assert.equal(kept.review_mode, 'HYBRID')
  assert.doesNotThrow(() => renderImageTab(view.values))
})
