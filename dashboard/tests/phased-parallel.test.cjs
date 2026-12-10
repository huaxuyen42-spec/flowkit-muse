/* PER-BATCH MAX WORKERS (HYBRID): the video tab shows "Số video tạo đồng thời
 * (Max Workers)", saves it for THIS batch in one PUT and displays how many
 * generations really run. Lowering it only re-saves the limit — nothing that is
 * already generating is aborted. PHASED keeps its old tab untouched. */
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

const { vidsAPI } = require('../src/production/api.ts')
const page = fs.readFileSync(path.resolve(__dirname, '../src/production/PhasedVideoReview.tsx'), 'utf8')
const types = fs.readFileSync(path.resolve(__dirname, '../src/production/types.ts'), 'utf8')
const ok = body => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) })
async function withFetch(handler, fn) {
  const original = global.fetch
  const calls = []
  global.fetch = async (url, options) => { calls.push({ url: String(url), options: options || {} }); return handler(String(url), options || {}) }
  try { return await fn(calls) } finally { global.fetch = original }
}
const CONCURRENCY = '/api/production/input-batches/B/vids/concurrency'
const schedulerState = (overrides = {}) => ({
  reachable: true, running: false, scope_active: false, scope_size: 0, queued_tasks: 0,
  can_resume: false, resume_block_reason: null, error: null, max_workers: 1,
  max_concurrent_generations: 1, active_generations: 0, owned: false, ...overrides,
})
const review = mode => ({
  groups: [{ job_id: 'J', name: 'P', position: 1, source_url: '', ready: true, review_mode: mode,
    clips: [{ clip_id: 'C', name: 'Clip 1A', position: 1, status: 'NOT_STARTED', selected_asset_id: null,
      block_reason: null, prompt: 'p', versions: [] }] }],
  eligible_count: 0,
})
/** 0-based index of a useState slot, derived from the declaration order so the
 * harness never drifts from the component. */
const stateIndex = name => {
  const at = page.indexOf(`const [${name}, `)
  assert.ok(at > 0, `state ${name} not found`)
  return (page.slice(0, at).match(/\buseState[<(]/g) || []).length
}
/** Render the real component with a mutable hook store: setters write into
 * `values`, a re-render reads them back. Effects never run (no timers, no fetch). */
function render({ mode = 'HYBRID', state = {} } = {}) {
  const filename = path.join(__dirname, '../src/production/PhasedVideoReview.tsx')
  const jsx = ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: {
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
  }
  const mod = { exports: {} }
  const localRequire = Module.createRequire(filename)
  new Function('require', 'module', 'exports', jsx)(name => {
    if (name === 'react') return hooks
    if (name === './PhasedPauseControls') return { usePhasedPauseState: () => ({ videoPaused: false }), PhasedPauseButton: 'pause-button' }
    return localRequire(name)
  }, mod, mod.exports)
  const tree = mod.exports.PhasedVideoReview({ batchId: 'B', orientation: 'VERTICAL', active: true })
  return { tree, values: new Proxy(values, {}) }
}
function hybridTree(state) {
  const base = render({ state })
  return { tree: base.tree, values: base.values }
}
const visit = (node, fn) => {
  if (Array.isArray(node)) return node.forEach(child => visit(child, fn))
  if (!node || !node.props) return
  fn(node)
  visit(node.props.children, fn)
}
const numberInput = tree => {
  let found
  visit(tree, node => { if (!found && node.type === 'input' && node.props.type === 'number') found = node })
  return found
}
const countLabel = tree => {
  let found
  visit(tree, node => {
    const children = node.props.children
    if (node.props.role === 'status' && typeof children === 'string' && children.startsWith('Đang tạo đồng thời: ')) {
      found = children
    }
  })
  return found
}
const workerNotice = tree => {
  const parts = []
  visit(tree, node => { if (node.props.role === 'status' && node.props.className === 'phased-retry-state' && typeof node.props.children === 'string') parts.push(node.props.children) })
  return parts.join('')
}
const flush = async () => { for (let i = 0; i < 6; i += 1) await new Promise(resolve => setImmediate(resolve)) }

test('the setting is saved for this batch with one PUT and an exact body', async () => {
  await withFetch(() => ok(schedulerState({ max_workers: 4, saved: 4 })), async calls => {
    const state = await vidsAPI.concurrency('B', 4)
    assert.equal(state.saved, 4)
    assert.equal(calls.length, 1)
    assert.equal(calls[0].url, CONCURRENCY)
    assert.equal(calls[0].options.method, 'PUT')
    assert.deepEqual(JSON.parse(calls[0].options.body), { max_workers: 4 })
  })
})

test('the control is HYBRID-only, numeric, bounded 1..5 and hot-saved on blur or Enter', () => {
  for (const copy of ['Số video tạo đồng thời (Max Workers):', '{hybridBatch && <div className="phased-concurrency">',
                      'type="number"', 'inputMode="numeric"', 'min={1}', 'max={5}', 'step={1}',
                      'onBlur={() => void saveMaxWorkers()}',
                      "if (e.key === 'Enter') void saveMaxWorkers()",
                      '{workerHeadline(scheduler, maxWorkers)}']) {
    assert.ok(page.includes(copy), copy)
  }
  // The saved value, the live limit and the count the LAB reports are all typed.
  for (const field of ['max_workers', 'max_concurrent_generations', 'active_generations', 'owned',
                       'saved', 'hot_applied', 'hot_error']) assert.ok(types.includes(field), field)
  assert.ok(fs.readFileSync(path.resolve(__dirname, '../src/production/phasedReview.css'), 'utf8').includes('.phased-concurrency'))
})

test('typing a new value saves once and the live count follows the LAB', async () => {
  const state = { [stateIndex('review')]: review('HYBRID'), [stateIndex('scheduler')]: schedulerState({ max_workers: 1, active_generations: 2 }), [stateIndex('maxWorkers')]: 1 }
  const first = render({ state })
  const input = numberInput(first.tree)
  assert.equal(input.props.value, 1)
  assert.equal(input.props.disabled, false)
  input.props.onChange({ target: { value: '4' } })
  assert.equal(first.values[stateIndex('maxWorkers')], 4)
  const typed = render({ state: first.values })
  await withFetch(() => ok(schedulerState({ max_workers: 4, max_concurrent_generations: 4,
    active_generations: 2, saved: 4, hot_applied: true, hot_error: null })), async calls => {
    typed.values[stateIndex('maxWorkers')] = 4
    numberInput(typed.tree).props.onBlur()
    await flush()
    assert.equal(calls.length, 1)
    assert.equal(calls[0].url, CONCURRENCY)
    assert.deepEqual(JSON.parse(calls[0].options.body), { max_workers: 4 })
  })
  assert.equal(typed.values[stateIndex('scheduler')].max_workers, 4)
  assert.equal(typed.values[stateIndex('maxWorkers')], 4)
  const after = render({ state: typed.values })
  assert.equal(numberInput(after.tree).props.value, 4)
  assert.equal(countLabel(after.tree), 'Đang tạo đồng thời: 2/4 video')
  assert.match(workerNotice(after.tree), /Đã lưu 4 video đồng thời và áp dụng ngay/)
})

test('an unchanged value sends nothing and a value below 1 reverts to the stored one', async () => {
  await withFetch(() => { throw new Error('must not call the API') }, async calls => {
    const same = render({ state: {
      [stateIndex('review')]: review('HYBRID'),
      [stateIndex('scheduler')]: schedulerState({ max_workers: 3 }),
      [stateIndex('maxWorkers')]: 3,
    } })
    numberInput(same.tree).props.onBlur()
    await flush()
    assert.equal(calls.length, 0)

    const invalid = render({ state: {
      [stateIndex('review')]: review('HYBRID'),
      [stateIndex('scheduler')]: schedulerState({ max_workers: 3 }),
      [stateIndex('maxWorkers')]: 0,
    } })
    numberInput(invalid.tree).props.onBlur()
    await flush()
    assert.equal(calls.length, 0)
    assert.equal(invalid.values[stateIndex('maxWorkers')], 3)
    assert.match(workerNotice(render({ state: invalid.values }).tree), /phải từ 1 trở lên/)
  })
})

test('lowering the limit only re-saves it; a generation in flight is never stopped', async () => {
  const state = { [stateIndex('review')]: review('HYBRID'),
    [stateIndex('scheduler')]: schedulerState({ max_workers: 3, max_concurrent_generations: 3, active_generations: 2 }),
    [stateIndex('maxWorkers')]: 1 }
  const view = render({ state })
  await withFetch(url => {
    if (!url.endsWith('/vids/concurrency')) throw new Error('unexpected URL: ' + url)
    return ok(schedulerState({ max_workers: 1, max_concurrent_generations: 1, active_generations: 2,
      saved: 1, hot_applied: true, hot_error: null }))
  }, async calls => {
    numberInput(view.tree).props.onBlur()
    await flush()
    // One limit update, no stop/abort/resume call of any kind.
    assert.deepEqual(calls.map(call => `${call.options.method} ${call.url}`), [`PUT ${CONCURRENCY}`])
  })
  assert.equal(view.values[stateIndex('scheduler')].active_generations, 2)
  assert.equal(view.values[stateIndex('maxWorkers')], 1)
  assert.equal(countLabel(render({ state: view.values }).tree), 'Đang tạo đồng thời: 2/1 video')
})

test('a PHASED batch keeps its old video tab: no Max Workers input and no live count', () => {
  const { tree, values } = hybridTree({ [stateIndex('review')]: review('PHASED') })
  assert.equal(numberInput(tree), undefined)
  assert.equal(countLabel(tree), undefined)
  assert.equal(values[stateIndex('maxWorkers')], 1)
})

test('confirming lost Flow videos sends only the IDs shown when the dialog opened', async () => {
  const initial = { ...review('PHASED'), unknown_video_request_ids: ['old-a', 'old-b'] }
  const find = (tree, predicate) => {
    let result
    visit(tree, node => { if (predicate(node)) result = node })
    return result
  }
  const state = { [stateIndex('review')]: initial }
  const tree = render({ state })
  const open = find(tree.tree, n => Array.isArray(n.props.children) && n.props.children[0] === 'Xác nhận các lượt không rõ kết quả đã mất và thử lại (')
  assert.ok(open)
  await withFetch(() => { throw new Error('dialog open must not call the API') }, async calls => {
    open.props.onClick()
    await flush()
    assert.equal(calls.length, 0)
  })
  tree.values[stateIndex('review')] = { ...initial, unknown_video_request_ids: ['old-a', 'old-b', 'new-c'] }
  const dialog = render({ state: tree.values })
  assert.ok(find(dialog.tree, n => typeof n.props.children === 'string' && n.props.children.includes('quota hai lần')))
  assert.ok(find(dialog.tree, n => Array.isArray(n.props.children) && n.props.children.join('').includes('Xác nhận 2 lượt không rõ kết quả')))
  const confirm = find(dialog.tree, n => n.props.children === 'Xác nhận đã mất và thử lại')
  const refreshed = { ...initial, unknown_video_request_ids: ['new-c'] }
  await withFetch(url => ok(url.endsWith('/confirm-lost') ? { abandoned: ['old-a', 'old-b'], skipped: 0 } : refreshed), async calls => {
    confirm.props.onClick()
    confirm.props.onClick()
    await flush()
    assert.equal(calls.length, 2)
    assert.equal(calls[0].url, '/api/production/input-batches/B/phased/videos/confirm-lost')
    assert.equal(calls[0].options.method, 'POST')
    assert.deepEqual(JSON.parse(calls[0].options.body), { confirm: true, request_ids: ['old-a', 'old-b'] })
    assert.equal(calls[1].url, '/api/production/input-batches/B/phased/videos')
  })
  assert.deepEqual(dialog.values[stateIndex('review')].unknown_video_request_ids, ['new-c'])
})
