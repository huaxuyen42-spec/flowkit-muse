/* Task 2: execute actual JSON panel handlers offline, including unanswered apply reconciliation. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')
const source = fs.readFileSync(path.join(__dirname, '../src/production/PromptJSONPanel.tsx'), 'utf8')
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
const document = { schema_version: '1.0', batch_manifest_id: 'issued-manifest', products: [{ item_key: 'P001', clips: [{ position: 1, prompt: 'Unique product motion' }] }] }
const result = { valid: true, preview_fingerprint: 'fingerprint', batch_manifest_id: 'issued-manifest',
  products: [{ ...document.products[0], product_name: 'Product', job_id: 'job-1', selected_asset_id: 'asset-4', error: null }], missing: [{ item_key: 'P002', product_name: 'Missing product' }] }
const nodes = node => !node || typeof node !== 'object' ? [] : Array.isArray(node) ? node.flatMap(nodes) : [node, ...nodes(node.props?.children)]
const flush = async () => { for (let n = 0; n < 20; n++) await Promise.resolve() }

function panel({ valid = true, timeout = false, receiptApplied = true, storage = new Map(), batchId = 'batch', storageFails = false } = {}) {
  const states = [], refs = [], calls = [], saved = []
  let cursor, refCursor, tree, applied = 0
  const jsx = (type, props) => ({ type, props })
  const api = {
    async exportAI(batchId, ids) { calls.push(['export', batchId, ids]); return { blob: {}, filename: 'ai.zip', included: 1, skipped: 'job-2' } },
    async previewJSON(batchId, value) { calls.push(['preview', batchId, value]); return { ...result, valid } },
    async applyJSON(batchId, body, key) { calls.push(['apply', batchId, body, key]); if (timeout) throw new Error('network timeout'); return {} },
    async jsonReceipt(batchId, key) { calls.push(['receipt', batchId, key]); return { applied: receiptApplied, receipt: { applied_job_ids: ['job-1'] } } },
  }
  const module = { exports: {} }
  vm.runInNewContext(code, { module, exports: module.exports, JSON, crypto: { randomUUID: () => 'durable-key' },
    URL: { createObjectURL: () => 'blob:offline', revokeObjectURL() {} },
    window: { document: { createElement: () => ({ click() { saved.push(this.download) }, remove() {} }), body: { appendChild() {} } } },
    localStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => { if (storageFails) throw new Error('Storage full'); storage.set(key, value) }, removeItem: key => storage.delete(key) },
    require(name) {
      if (name === 'react') return {
        useState(initial) { const i = cursor++; if (!(i in states)) states[i] = typeof initial === 'function' ? initial() : initial; return [states[i], next => { states[i] = typeof next === 'function' ? next(states[i]) : next }] },
        useRef(initial) { return refs[refCursor++] ||= { current: initial } },
      }
      if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx }
      if (name === './api') return { phasedAPI: api }
      if (name === './autoBatchHelpers') return { apiFailure: () => ({}) }
      return { Button: 'Button' }
    },
  })
  function render() { cursor = refCursor = 0; tree = nodes(module.exports.PromptJSONPanel({ batchId, jobIds: ['job-1'], total: 3, prompted: 1, disabled: false, onApplied: async () => { applied++ } })); return tree }
  function button(label) { return render().find(n => n.type === 'Button' && n.props.children === label) }
  function paste() {
    button('Nhập JSON video').props.onClick()
    render().find(n => n.type === 'textarea').props.onChange({ target: { value: JSON.stringify(document) } })
  }
  render()
  return { render, button, paste, calls, saved, storage, applied: () => applied }
}

test('AI export uses ticked jobs, reports skipped jobs, does not call preview/apply/generation', async () => {
  const view = panel()
  view.button('Xuất gói ảnh cho AI').props.onClick(); await flush()
  assert.equal(JSON.stringify(view.calls), JSON.stringify([['export', 'batch', ['job-1']]]))
  assert.deepEqual(view.saved, ['ai.zip'])
  assert.ok(JSON.stringify(view.render()).includes('Bỏ qua job: job-2'))
})

test('preview is explicit, renders mapping/missing, edits invalidate apply, duplicate apply guarded', async () => {
  const view = panel(); view.paste()
  assert.equal(view.calls.length, 0)
  view.button('Kiểm tra & xem trước').props.onClick(); await flush()
  assert.equal(view.calls[0][0], 'preview')
  assert.ok(JSON.stringify(view.render()).includes('asset-4'))
  assert.ok(JSON.stringify(view.render()).includes('Missing product'))
  const apply = view.button('Áp dụng prompt')
  assert.equal(apply.props.disabled, false)
  apply.props.onClick(); apply.props.onClick(); await flush()
  assert.equal(view.calls.filter(c => c[0] === 'apply').length, 1)
  assert.equal(view.calls[1][2].confirmed, true)
  assert.equal(view.calls[1][3], 'durable-key')
  assert.equal(view.applied(), 1)
  assert.equal(view.storage.has('flowkit.promptJSON.pending.batch'), false)
  view.render().find(n => n.type === 'textarea').props.onChange({ target: { value: '{}' } })
  assert.equal(view.button('Áp dụng prompt'), undefined)
})

test('invalid preview cannot apply', async () => {
  const view = panel({ valid: false }); view.paste()
  view.button('Kiểm tra & xem trước').props.onClick(); await flush()
  assert.equal(view.button('Áp dụng prompt').props.disabled, true)
  view.button('Áp dụng prompt').props.onClick(); await flush()
  assert.equal(view.calls.filter(c => c[0] === 'apply').length, 0)
})

test('timeout reconciles committed receipt without resubmitting', async () => {
  const view = panel({ timeout: true }); view.paste()
  view.button('Kiểm tra & xem trước').props.onClick(); await flush()
  view.button('Áp dụng prompt').props.onClick(); await flush()
  assert.equal(view.calls.filter(c => c[0] === 'apply').length, 1)
  assert.equal(view.calls.filter(c => c[0] === 'receipt').length, 1)
  assert.equal(view.applied(), 1)
  assert.equal(view.storage.has('flowkit.promptJSON.pending.batch'), false)
})

test('uncommitted timeout persists exact body/key across reload; retry checks receipt and keeps same key', async () => {
  const view = panel({ timeout: true, receiptApplied: false }); view.paste()
  view.button('Kiểm tra & xem trước').props.onClick(); await flush()
  view.button('Áp dụng prompt').props.onClick(); await flush()
  assert.equal(view.calls.filter(c => c[0] === 'apply').length, 1)
  const saved = JSON.parse(view.storage.get('flowkit.promptJSON.pending.batch'))
  assert.equal(saved.key, 'durable-key')
  const reloaded = panel({ receiptApplied: false, storage: view.storage })
  assert.equal(reloaded.button('Gửi lại cùng khóa'), undefined)
  reloaded.button('Kiểm tra kết quả').props.onClick(); await flush()
  reloaded.button('Gửi lại cùng khóa').props.onClick(); await flush()
  const apply = reloaded.calls.find(c => c[0] === 'apply')
  assert.equal(apply[3], saved.key)
  assert.equal(JSON.stringify(apply[2]), JSON.stringify(saved.body))
  assert.deepEqual(reloaded.calls.map(c => c[0]), ['receipt', 'receipt', 'apply', 'receipt'])
})

test('image management only mounts JSON panel for PHASED or Flow x Muse JSON; original ZIP handler stays separate', () => {
  const image = fs.readFileSync(path.join(__dirname, '../src/production/PhasedImageReview.tsx'), 'utf8')
  // Flow x Muse (a HYBRID batch with muse=true) also takes JSON prompts; Google Vids Hybrid never does.
  assert.ok(image.includes("(!hybrid || muse) && review.video_prompt_mode === 'JSON'"))
  assert.ok(image.includes('jobIds={downloadable.map(entry => entry.job_id)}'))
  assert.ok(image.includes('phasedAPI.zipImages(batchId, downloadable.map(entry => entry.job_id))'))
})

test('draft survives close/remount per batch, never restores preview or applies automatically, can be cleared', async () => {
  const view = panel(); view.paste()
  view.button('Kiểm tra & xem trước').props.onClick(); await flush()
  view.button('Nhập JSON video').props.onClick()
  view.button('Nhập JSON video').props.onClick()
  assert.equal(view.render().find(n => n.type === 'textarea').props.value, JSON.stringify(document))
  const reloaded = panel({ storage: view.storage })
  assert.equal(reloaded.render().find(n => n.type === 'textarea').props.value, JSON.stringify(document))
  assert.equal(reloaded.button('Áp dụng prompt'), undefined)
  assert.equal(reloaded.calls.length, 0)
  assert.equal(panel({ storage: view.storage, batchId: 'other' }).render().find(n => n.type === 'textarea'), undefined)
  reloaded.render().find(n => n.type === 'textarea').props.onChange({ target: { value: '' } })
  assert.equal(view.storage.has('flowkit.promptJSON.draft.batch'), false)
  assert.ok(JSON.stringify(reloaded.render()).includes('sản phẩm còn thiếu'))
})

test('failed draft persistence warns without losing current input', () => {
  const view = panel({ storageFails: true }); view.paste()
  assert.equal(view.render().find(n => n.type === 'textarea').props.value, JSON.stringify(document))
  assert.ok(JSON.stringify(view.render()).includes('Sao chép nội dung trước khi đóng hoặc tải lại.'))
})
