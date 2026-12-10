const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')
const resolve = Module._resolveFilename
Module._resolveFilename = function(name, ...args) {
  return resolve.call(this, name.startsWith('@/') ? path.resolve(__dirname, '../src', name.slice(2)) : name, ...args)
}
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (module, filename) => module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {compilerOptions: {module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true}}).outputText, filename)
require.extensions['.css'] = () => {}
const { chosenClipVersion, targetError } = require('../src/production/PhasedVideoReview.tsx')
test('delete lock blocks regeneration; per-clip parallelism and guard recovery remain intact', async () => {
  const src = fs.readFileSync(path.join(__dirname, '../src/production/PhasedVideoReview.tsx'), 'utf8')
  const tree = ts.createSourceFile('review.tsx', src, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  let handler
  function visit(node) {
    if (ts.isFunctionDeclaration(node) && node.name?.text === 'regenerate') handler = node.getText(tree)
    ts.forEachChild(node, visit)
  }
  visit(tree)
  assert.ok(handler)
  const js = ts.transpileModule(handler, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const retryingClips = { current: new Set() }, regenerating = { current: 0 }, reviewRef = { current: null }, pending = { current: true }
  const requests = [], errors = []
  const request = () => new Promise((resolve, reject) => requests.push({ resolve, reject }))
  const regenerate = new Function('retryingClips', 'regenerating', 'reviewRef', 'requestRegenerate',
    'setRegenError', 'setReview', 'base', 'generateVids', 'pending', 'targetError', `${js}; return regenerate`)(
    retryingClips, regenerating, reviewRef, request, error => errors.push(error), () => {}, '/offline', () => assert.fail('not HYBRID'), pending, targetError)
  const group = { review_mode: 'PHASED', job_id: 'job' }, clip = { clip_id: 'one' }
  assert.equal(await regenerate(group, clip), false)
  assert.equal(requests.length, 0)
  assert.equal(retryingClips.current.size, 0)
  assert.equal(regenerating.current, 0)
  pending.current = false
  const first = regenerate(group, clip)
  assert.equal(await regenerate(group, clip), false)
  const other = regenerate(group, { clip_id: 'two' })
  assert.equal(requests.length, 2)
  requests[0].resolve({ groups: [] }); requests[1].resolve({ groups: [] })
  assert.equal(await first, true); assert.equal(await other, true)
  const next = regenerate(group, clip)
  assert.equal(requests.length, 3)
  requests[2].reject(new Error('HTTP409: account mismatch'))
  assert.equal(await next, false)
  assert.equal(errors.at(-1).message, 'HTTP409: account mismatch')
  assert.equal(retryingClips.current.size, 0)
  assert.equal(regenerating.current, 0)
  const last = regenerate(group, clip)
  requests[3].resolve({ groups: [] })
  assert.equal(await last, true)
})
test('clip card follows persisted v1 selection even when v2 exists', () => {
  const versions = [{asset_id:'v1',version:1}, {asset_id:'v2',version:2}]
  assert.equal(chosenClipVersion({selected_asset_id:'v1',versions}).version, 1)
  assert.equal(chosenClipVersion({selected_asset_id:'v2',versions}).version, 2)
})
test('native media controls, real media thumbnails, source comparison and guarded per-slot actions', () => {
  const src = fs.readFileSync(path.join(__dirname, '../src/production/PhasedVideoReview.tsx'), 'utf8')
  const controller = fs.readFileSync(path.join(__dirname, '../src/production/clipPreviewController.ts'), 'utf8')
  for (const text of ['controls playsInline', 'group.source_url', 'c.clip_id', 'pending.current', 'Dùng phiên bản này']) assert.ok(src.includes(text), text)
  // Real thumbnails are the extracted preview controller: seek to a real frame
  // and preload metadata; every ready version still goes through it.
  assert.ok(src.includes('<ClipPreview url={v.url}'))
  assert.ok(controller.includes('#t=0.1') && controller.includes("video.preload = 'metadata'"))
  // The editor follows the same persisted selection/latest fallback as the card.
  assert.equal(chosenClipVersion({ selected_asset_id: null, versions: [{ asset_id: 'v1', version: 1, status: 'FAILED' }, { asset_id: 'v2', version: 2, status: 'FAILED' }] }).version, 2)
  assert.ok(src.includes('chosenClipVersion(c)?.prompt'))
  // TASK05 authorizes explicit finalization, never an effect/poll side effect.
  assert.ok(src.includes('onClick={() => void finalize()}'))
  assert.ok(!src.slice(src.indexOf('useEffect(() =>'), src.indexOf('}, [base])')).includes('/finalize'))
})

test('manual retry target errors map allowlisted codes; everything else keeps its message', () => {
  for (const [code, status] of [['FLOW_TARGET_UNAVAILABLE', 409], ['FLOW_TARGET_AMBIGUOUS', 409],
      ['FLOW_TARGET_ACCOUNT_MISMATCH', 422], ['FLOW_TARGET_PROJECT_MISMATCH', 422]]) {
    const cause = new Error(`API ${status}: {"detail": "${code}: extra operator-unsafe detail"}`)
    const msg = targetError(cause)
    assert.ok(!msg.includes(code) && !msg.includes('extra'), code)
    assert.ok(/tab flow|tab đã ràng buộc/i.test(msg), code)
  }
  const other = new Error('API 409: {"detail": "SomeOtherError: keep me"}')
  assert.ok(targetError(other).includes('SomeOtherError'))
  assert.equal(targetError(new Error('boom network')), 'boom network')
})
