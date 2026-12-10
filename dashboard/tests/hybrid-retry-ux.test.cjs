/* HYBRID one-click retry UX: the per-clip "Tạo lại" is the single action —
 * it reuses a queued LAB task, creates + runs a missing one, and never
 * resubmits a running/UNKNOWN task. The bulk rescue is only rendered when
 * stored queued tasks exist and the scheduler is OFF. */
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
const ok = body => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) })
async function withFetch(handler, fn) {
  const original = global.fetch
  const calls = []
  global.fetch = async (url, options) => { calls.push({ url: String(url), options: options || {} }); return handler(String(url), options || {}) }
  try { return await fn(calls) } finally { global.fetch = original }
}
const clip = (overrides = {}) => ({ status: 'GENERATING', block_reason: null, vids: null, ...overrides })

test('clip state reads queued → running → ready or failed, without a separate LAB line', () => {
  assert.deepEqual(helpers.hybridClipState(clip({ vids: { status: 'SUBMITTED', lab_status: 'queued', lab_task_id: 'l1' } })), { label: 'Đang chờ', tone: 'waiting' })
  assert.deepEqual(helpers.hybridClipState(clip({ vids: { status: 'SUBMITTED', lab_status: 'retry_wait', lab_task_id: 'l1' } })), { label: 'Đang chờ', tone: 'waiting' })
  assert.deepEqual(helpers.hybridClipState(clip({ vids: { status: 'SUBMITTED', lab_status: null, lab_task_id: 'l1' } })), { label: 'Đang chờ', tone: 'waiting' })
  assert.deepEqual(helpers.hybridClipState(clip({ vids: { status: 'SUBMITTED', lab_status: 'running', lab_task_id: 'l1' } })), { label: 'Đang chạy', tone: 'running' })
  assert.deepEqual(helpers.hybridClipState(clip({ status: 'READY', vids: { status: 'COMPLETED', lab_status: 'completed', lab_task_id: 'l1' } })), { label: 'Sẵn sàng', tone: 'ready' })
  assert.deepEqual(helpers.hybridClipState(clip({ status: 'FAILED', vids: { status: 'FAILED', lab_status: 'failed', lab_task_id: 'l1' } })), { label: 'Lỗi', tone: 'failed' })
  assert.deepEqual(helpers.hybridClipState(clip({ status: 'UNKNOWN', vids: { status: 'UNKNOWN', lab_status: null, lab_task_id: null } })), { label: 'Chưa rõ kết quả', tone: 'unknown' })
  assert.deepEqual(helpers.hybridClipState(clip({ status: 'NOT_STARTED' })), { label: 'Chờ tạo', tone: 'idle' })
})

test('only a stored queued task is reusable; running or id-less tasks are not', () => {
  assert.equal(helpers.hybridQueuedTask(clip({ vids: { status: 'SUBMITTED', lab_status: 'queued', lab_task_id: 'l1' } })), true)
  assert.equal(helpers.hybridQueuedTask(clip({ vids: { status: 'SUBMITTED', lab_status: 'retry_wait', lab_task_id: 'l1' } })), true)
  assert.equal(helpers.hybridQueuedTask(clip({ vids: { status: 'SUBMITTED', lab_status: 'running', lab_task_id: 'l1' } })), false)
  assert.equal(helpers.hybridQueuedTask(clip({ vids: { status: 'SUBMITTED', lab_status: 'queued', lab_task_id: null } })), false)
  assert.equal(helpers.hybridQueuedTask(clip({ vids: { status: 'UNKNOWN', lab_task_id: 'l1' } })), false)
  assert.equal(helpers.hybridQueuedTask(clip({ vids: null })), false)
})

test('"Tạo lại" stays enabled for a queued task and fenced for running/UNKNOWN', () => {
  const reason = 'Chờ task Google Vids hiện tại hoàn tất.'
  assert.equal(helpers.hybridActionBlock(clip({ block_reason: reason, vids: { status: 'SUBMITTED', lab_status: 'queued', lab_task_id: 'l1' } })), null)
  assert.equal(helpers.hybridActionBlock(clip({ block_reason: reason, vids: { status: 'SUBMITTED', lab_status: 'running', lab_task_id: 'l1' } })), reason)
  assert.equal(helpers.hybridActionBlock(clip({ block_reason: reason, vids: { status: 'UNKNOWN', lab_task_id: 'l1' } })), reason)
  assert.equal(helpers.hybridActionBlock(clip({ block_reason: null, vids: null })), null)
})

test('the video tab wires state, reuse and a one-line outcome from the retry payload', () => {
  const src = source('production/PhasedVideoReview.tsx')
  for (const copy of ['hybridClipState(c)', 'hybridActionBlock(c)', 'hybridQueuedTask(c)',
                      'Task đã xếp hàng; bấm Tạo lại để LAB chạy tiếp.',
                      "value.retry.reused ? 'Đã dùng lại task đang chờ của' : 'Đã tạo task mới cho'",
                      'value.continue_missing', 'missingClips > 0']) assert.ok(src.includes(copy), copy)
  // The old fence disabled the click on every block_reason (including queued);
  // the raw LAB status line is gone in favour of the four operator states.
  assert.ok(!src.includes('disabled={busy || !!c.block_reason}'))
  assert.ok(!src.includes('LAB: ${c.vids.lab_status}'))
})

test('bulk rescue only exists while queued tasks wait and the scheduler is OFF', () => {
  const src = source('production/PhasedVideoReview.tsx')
  for (const copy of ['scheduler?.can_resume', 'Tiếp tục {scheduler.queued_tasks} task đang chờ', 'vidsAPI.resumeBatch(batchId)']) assert.ok(src.includes(copy), copy)
  // No always-on queue panel and no start/pause scheduler controls.
  for (const gone of ['startScheduler', 'start_scheduler', 'Bật scheduler', 'Tạm dừng scheduler', 'start-scope']) assert.ok(!src.includes(gone), gone)
})

test('queued HYBRID clip: one click sends exactly one generate request', async () => {
  const filename = path.join(__dirname, '../src/production/PhasedVideoReview.tsx')
  const jsx = ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  }}).outputText
  const queued = {
    clip_id: 'C', name: 'Clip 1A', position: 1, status: 'GENERATING', selected_asset_id: 'a1',
    block_reason: 'Chờ task Google Vids hiện tại hoàn tất.',
    vids: { status: 'SUBMITTED', lab_status: 'queued', lab_task_id: 'lab-1' },
    versions: [{ asset_id: 'a1', version: 1, status: 'READY', url: null }],
  }
  const review = { groups: [{ job_id: 'J', name: 'P', position: 1, source_url: '', ready: true, review_mode: 'HYBRID', clips: [queued] }], eligible_count: 0 }
  let stateIndex = 0
  const mod = { exports: {} }
  const localRequire = Module.createRequire(filename)
  const hooks = { useState: initial => [stateIndex++ === 1 ? review : initial, () => {}], useRef: current => ({ current }), useEffect: () => {} }
  new Function('require', 'module', 'exports', jsx)(name => name === 'react' ? hooks : localRequire(name), mod, mod.exports)
  const tree = mod.exports.PhasedVideoReview({ batchId: 'B', orientation: 'VERTICAL', active: true })
  const buttons = []
  const visit = node => {
    if (Array.isArray(node)) return node.forEach(visit)
    if (!node || !node.props) return
    if (node.props.children === 'Tạo lại') buttons.push(node)
    visit(node.props.children)
  }
  visit(tree)
  assert.equal(buttons.length, 1)
  assert.equal(buttons[0].props.disabled, false)
  let posts = 0
  await withFetch(url => {
    if (url.endsWith('/generate')) { posts += 1; return ok(review) }
    if (url.endsWith('/vids/scheduler')) return ok({ reachable: true, running: false, scope_active: false, scope_size: 0, queued_tasks: 1, can_resume: true, resume_block_reason: null, error: null })
    throw new Error('unexpected URL: ' + url)
  }, async calls => {
    buttons[0].props.onClick(); buttons[0].props.onClick()
    for (let i = 0; i < 5; i += 1) await new Promise(resolve => setImmediate(resolve))
    assert.equal(posts, 1)
    assert.ok(calls.some(call => call.url.endsWith('/generate') && call.options.method === 'POST'))
  })
})
