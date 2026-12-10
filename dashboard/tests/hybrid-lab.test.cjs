// A1: execute real component hooks/handlers with mocked HTTP; never starts a BAT.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const source = fs.readFileSync(path.join(__dirname, '../src/production/HybridLabControl.tsx'), 'utf8')

function harness() {
  const slots = [], effects = [], timers = [], calls = []
  let index = 0, next = { state: 'offline', message: 'LAB chưa chạy', can_start: true }, finish, reject
  const hooks = {
    useState(value) { const i = index++; if (!(i in slots)) slots[i] = value; return [slots[i], v => { slots[i] = v }] },
    useRef(value) { const i = index++; return slots[i] ||= { current: value } },
    useEffect(fn, deps) {
      const i = index++, old = slots[i]
      if (!old || deps.some((v, j) => !Object.is(v, old[j]))) { slots[i] = deps; effects.push(fn) }
    },
  }
  const jsx = (type, props) => ({ type, props })
  const module = { exports: {} }
  const requireMock = name => {
    if (name === 'react') return hooks
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
    if (name.includes('button')) return { Button: 'button' }
    if (name.includes('client')) return { fetchAPI: async (url, options) => {
      calls.push({ url, ...options })
      if (options.method === 'POST') return new Promise((resolve, fail) => { finish = resolve; reject = fail })
      if (next instanceof Error) throw next
      return next
    } }
    throw Error(name)
  }
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  new Function('require', 'module', 'exports', 'setTimeout', 'clearTimeout', js)(requireMock, module, module.exports,
    fn => { timers.push(fn); return timers.length }, () => {})
  let readyCount = 0
  const onReady = () => { readyCount++ }
  function render() { index = 0; return module.exports.HybridLabControl({ onReady }) }
  async function flush() { while (effects.length) effects.shift()(); await Promise.resolve(); await Promise.resolve() }
  return { render, flush, calls, timers, setNext: v => { next = v }, finish: v => finish(v), reject: () => reject(Error('network')), readyCount: () => readyCount }
}
function nodes(tree) {
  if (!tree || typeof tree !== 'object') return []
  return [tree, ...[tree.props?.children].flat(Infinity).flatMap(nodes)]
}
function text(tree) { return JSON.stringify(tree) }

test('offline -> single explicit POST -> starting -> ready, link and profile refresh', async () => {
  const h = harness()
  h.render(); await h.flush()
  let view = h.render()
  assert.match(text(view), /LAB chưa chạy/)
  assert.equal(h.calls.length, 1)
  assert.equal(h.calls[0].method, undefined, 'mount is read-only')
  const button = nodes(view).find(n => n.type === 'button')
  assert.equal(button.props.type, 'button', 'must not submit batch form')
  assert.equal(button.props.disabled, false)
  button.props.onClick(); button.props.onClick()
  assert.equal(h.calls.filter(c => c.method === 'POST').length, 1)
  view = h.render()
  assert.match(text(view), /Đang khởi động/)
  assert.equal(nodes(view).find(n => n.type === 'button').props.disabled, true)
  h.finish({ state: 'starting', message: 'Đang khởi động...', can_start: false }); await h.flush()
  h.setNext({ state: 'ready', message: 'LAB sẵn sàng', can_start: false })
  await h.timers.shift()(); view = h.render(); await h.flush()
  assert.match(text(view), /LAB sẵn sàng/)
  assert.equal(nodes(view).find(n => n.type === 'a').props.href, 'http://127.0.0.1:8088/')
  assert.equal(h.readyCount(), 1)
  assert.ok(h.calls.every(c => c.headers['X-FlowKit-UI'] === 'hybrid-lab'))
})

test('failure retry follows backend safety flag; no automatic POST', async () => {
  for (const can_start of [false, true]) {
    const h = harness()
    h.setNext({ state: 'failed', message: 'Kiểm tra launcher LAB', can_start })
    h.render(); await h.flush()
    const view = h.render()
    assert.match(text(view), /Kiểm tra launcher LAB/)
    assert.equal(nodes(view).find(n => n.type === 'button').props.disabled, !can_start)
    assert.equal(h.calls.filter(c => c.method === 'POST').length, 0)
  }
})

test('lost start response blocks retry until read-only reconciliation succeeds', async () => {
  const h = harness()
  h.render(); await h.flush()
  nodes(h.render()).find(n => n.type === 'button').props.onClick()
  h.reject(); await h.flush()
  let view = h.render()
  assert.match(text(view), /Chưa xác định kết quả/)
  assert.equal(nodes(view).find(n => n.type === 'button').props.disabled, true)
  h.setNext(Error('offline')); await h.timers.shift()()
  view = h.render()
  assert.equal(nodes(view).find(n => n.type === 'button').props.disabled, true)
  assert.equal(h.calls.filter(c => c.method === 'POST').length, 1)
})

test('control only at top of Hybrid config, outside read-only batch fieldset; profiles refresh without draft writes', () => {
  const page = fs.readFileSync(path.join(__dirname, '../src/production/AutoBatchPage.tsx'), 'utf8')
  assert.match(page, /<form[^\n]+hidden={phased && tab !== 'config'}>[\s\n]*{hybrid && <HybridLabControl onReady={labReady} \/>}\s*<fieldset/)
  assert.match(page, /<HybridVidsSection[^\n]+refreshKey={labRevision}/)
  assert.ok(!source.includes('onChange'))
  assert.ok(!source.includes('8091'))
})
