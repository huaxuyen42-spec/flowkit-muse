const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const read = name => fs.readFileSync(path.join(__dirname, '../src/production', name), 'utf8')
const source = read('PhasedVideoDelete.tsx')
function handler(name) {
  const tree = ts.createSourceFile('delete.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  let text
  function visit(node) {
    if (ts.isFunctionDeclaration(node) && node.name?.text === name) text = node.getText(tree)
    ts.forEachChild(node, visit)
  }
  visit(tree)
  assert.ok(text)
  return ts.transpileModule(text, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
}

test('submit locks synchronously, persists identity before POST, never invents success', async () => {
  const events = [], requests = [], lock = { current: false }
  const storage = { setItem: (...args) => events.push(['persist', ...args]) }
  const submit = new Function('lock', 'setBusy', 'setError', 'key', 'crypto', 'localStorage', 'storage', 'setKey', 'callbacks', 'accept', 'fetchAPI', 'base', 'canStart',
    `${handler('submit')}; return submit`)(lock, () => {}, () => {}, null, { randomUUID: () => 'stable-key' }, storage, 'batch-1', () => {},
    { current: { onBusy: () => {} } }, value => events.push(['accepted', value]),
    (url, options) => { events.push(['POST', url, options.headers]); return new Promise((resolve, reject) => requests.push({ resolve, reject })) }, '/delete', () => true)
  const first = submit()
  await submit()
  assert.equal(requests.length, 1)
  assert.deepEqual(events.slice(0, 2), [['persist', 'batch-1', 'stable-key'], ['POST', '/delete', { 'Idempotency-Key': 'stable-key' }]])
  requests[0].reject(new Error('network uncertain'))
  await first
  assert.equal(events.some(event => event[0] === 'accepted'), false)
  assert.equal(lock.current, false)
})

test('only backend management receipt releases pending operation and reports count', () => {
  const notices = [], errors = [], removed = [], callbacks = []
  const accept = new Function('localStorage', 'storage', 'setKey', 'callbacks', 'setConfirm', 'setNotice', 'setError',
    `${handler('accept')}; return accept`)({ removeItem: key => removed.push(key) }, 'batch-1', () => {},
    { current: { onBusy: value => callbacks.push(value), onDeleted: () => callbacks.push('deleted') } }, () => {}, value => notices.push(value), value => errors.push(value))
  accept({ lifecycle: 'EXECUTING' })
  assert.equal(notices.length, 0); assert.equal(removed.length, 0)
  accept({ receipt: { management_complete: true, deleted_video_jobs: 3, residual_files: [{ reason: 'SHARED_PATH' }] } })
  assert.equal(notices[0], 'Đã xóa 3 Job video.')
  assert.ok(errors.at(-1).includes('SHARED_PATH'))
  assert.deepEqual(callbacks, [false, 'deleted'])
})

test('one small confirmation; PHASED-only; failed GET hides stale clips', () => {
  assert.equal((source.match(/<DialogTitle>/g) || []).length, 1)
  assert.ok(source.includes('Xóa toàn bộ Job video của lô này?'))
  assert.ok(source.includes('Các Job, Clip và dữ liệu sản xuất video liên quan sẽ bị xóa. Ảnh đã tạo và cấu hình sản phẩm được giữ nguyên.'))
  assert.ok(source.includes('disabled={busy || !!key}'))
  assert.ok(!source.includes('window.confirm') && !source.includes('/dry-runs'))
  assert.ok(source.includes('`${base}/${key}`') && source.includes('localStorage.getItem(storage)'))
  const review = read('PhasedVideoReview.tsx')
  assert.ok(review.includes('const deleteControl = phased &&'))
  assert.ok(review.includes('epoch === resetEpoch.current'))
  assert.ok(review.includes('catch { if (alive) { reviewRef.current = { groups: [] }; setReview({ groups: [] })'))
  assert.ok(read('AutoBatchPage.tsx').includes("phased={plan.review_mode === 'PHASED'}"))
})
