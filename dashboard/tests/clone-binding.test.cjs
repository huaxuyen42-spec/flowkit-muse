/* P0 regression (2026-10-27 incident): cloning a batch used to blank
 * `flowkit_project_id` and drop `flow_target`, so the copy was an unbound batch
 * that could be dispatched into whichever Flow tab happened to be open last.
 *
 * Same node:test + TypeScript hook as production.test.cjs. No network, no Flow
 * call, no generation: only the pure clone helper and the create payload. */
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
  module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'),
    { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true } }).outputText, filename)
}
require.extensions['.css'] = () => {}

const helpers = require('../src/production/batchCenterHelpers.ts')
const api = require('../src/production/api.ts')

const PROJECT = '90000000-0000-4000-8000-000000000001'
const OTHER = '90000000-0000-4000-8000-000000000009'
const BINDING = { project_id: PROJECT, account_path: '/u/1', tab_id: 2,
  connection_id: 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee' }

const source = overrides => ({
  id: '30000000-0000-4000-8000-000000000001',
  name: 'Lô mùa hè', flowkit_project_id: PROJECT, flow_target: BINDING,
  orientation: 'HORIZONTAL', material: 'realistic',
  image_prompt: 'Ảnh sản phẩm trên bàn gỗ', clip_prompts: ['Cận cảnh', 'Xoay sản phẩm'],
  kol_enabled: true, kol_asset_id: '40000000-0000-4000-8000-000000000001',
  review_mode: 'AUTO', video_model_key: 'veo-3-fast',
  applied_preset: { preset_id: '50000000-0000-4000-8000-000000000001',
    preset_name_at_creation: 'Preset cũ', preset_kol_asset_id: null, kol_asset: null },
  ...overrides,
})

test('clone keeps the chosen Flow project and its tab binding', () => {
  const copy = helpers.cloneBatchDraft(source())
  assert.equal(copy.flowkit_project_id, PROJECT)
  assert.deepEqual(copy.flow_target, BINDING)
})

test('clone still drops the source identity, preset snapshot and media files', () => {
  const copy = helpers.cloneBatchDraft(source())
  assert.ok(!('id' in copy), 'a clone must be a new draft, not an edit of the source')
  assert.ok(!('applied_preset' in copy), 'the preset snapshot is not re-applied')
  assert.ok(!('files' in copy), 'references are chosen again')
  assert.match(copy.name, /\(bản sao\)$/)
  assert.notEqual(copy.name, source().name)
})

test('clone copies prompts by value so editing the copy never rewrites the source', () => {
  const batch = source()
  const copy = helpers.cloneBatchDraft(batch)
  copy.clip_prompts.push('Cảnh 3')
  copy.image_prompt = 'khác'
  assert.deepEqual(batch.clip_prompts, ['Cận cảnh', 'Xoay sản phẩm'])
  assert.equal(batch.image_prompt, 'Ảnh sản phẩm trên bàn gỗ')
})

test('create payload of a clone carries the project and binding to the server', () => {
  const body = api.inputBatchBody(helpers.cloneBatchDraft(source()))
  assert.equal(body.flowkit_project_id, PROJECT)
  assert.deepEqual(body.flow_target, BINDING)
})

test('a clone never borrows another project or a PHASED flag it did not have', () => {
  const auto = helpers.cloneBatchDraft(source())
  assert.ok(!('review_mode' in auto), 'AUTO stays AUTO')
  const phased = helpers.cloneBatchDraft(source({ review_mode: 'PHASED' }))
  assert.equal(phased.review_mode, 'PHASED')
  assert.equal(phased.flowkit_project_id, PROJECT)
  assert.equal(phased.flow_target.project_id, phased.flowkit_project_id)
})

test('a source without a binding clones without inventing one', () => {
  const copy = helpers.cloneBatchDraft(source({ flow_target: null }))
  assert.equal(copy.flowkit_project_id, PROJECT)
  assert.ok(!('flow_target' in copy), 'no tab is fabricated for an unbound source')
  // A binding for a different project is copied verbatim; the server refuses it
  // with FLOW_TARGET_PROJECT_MISMATCH instead of silently retargeting the copy.
  const foreign = helpers.cloneBatchDraft(source({ flow_target: { ...BINDING, project_id: OTHER } }))
  assert.equal(foreign.flow_target.project_id, OTHER)
})
