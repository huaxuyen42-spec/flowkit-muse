/* Regressions for FLOW_IMAGE_MODEL_V2 on Dashboard (Flow x Muse & Phased Batch):
 * - New Flow x Muse & Phased Batch drafts default to Banana 3 / MEDIUM / 1K.
 * - Google Vids (HYBRID) and AUTO drafts remain untouched.
 * - Flow x Muse uses "Engine tạo ảnh" and hides Flow model options when MUSE is chosen.
 * - Phased Batch hides "Phong cách", shows Flow model options, and keeps VideoModelSelect.
 * - Old presets without image_model default to Banana 3 / MEDIUM / 1K on Flow x Muse & Phased.
 */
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
  const output = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText
  module._compile(output, filename)
}
require.extensions['.css'] = () => {}

const api = require('../src/production/api.ts')
const helpers = require('../src/production/autoBatchHelpers.ts')
const presetHelpers = require('../src/production/autoPresetHelpers.ts')
const flowImg = require('../src/production/FlowImageModelFields.tsx')
const source = name => fs.readFileSync(path.resolve(__dirname, '../src', name), 'utf8')

test('new drafts: Flow x Muse and Phased default to Banana 3 / MEDIUM / 1K; Vids & Auto stay untouched', () => {
  const phased = helpers.newBatchDraft('PHASED')
  assert.equal(phased.image_model, 'NANO_BANANA_3')
  assert.equal(phased.image_thinking, 'MEDIUM')
  assert.equal(phased.image_resolution, '1K')

  const muse = helpers.newBatchDraft('MUSE')
  assert.equal(muse.image_engine, 'FLOW')
  assert.equal(muse.image_model, 'NANO_BANANA_3')
  assert.equal(muse.image_thinking, 'MEDIUM')
  assert.equal(muse.image_resolution, '1K')

  const vids = helpers.newBatchDraft('HYBRID')
  assert.equal(vids.video_engine, 'GOOGLE_VIDS')
  assert.equal(vids.image_model, undefined)

  const auto = helpers.newBatchDraft('AUTO')
  assert.equal(auto.image_model, undefined)
})

test('capabilities & normalization match active models; retired Banana Pro hidden from new choices but kept readable for legacy data', () => {
  assert.deepEqual(flowImg.FLOW_IMAGE_MODEL_OPTIONS.map(o => o.value), [
    'NANO_BANANA_3', 'NANO_BANANA_2_1', 'NANO_BANANA_2_LITE',
  ])
  assert.deepEqual(flowImg.normalizeFlowImageSelection('NANO_BANANA_3', 'HIGH', '2K'), {
    image_model: 'NANO_BANANA_3', image_thinking: 'HIGH', image_resolution: '2K',
  })
  assert.deepEqual(flowImg.normalizeFlowImageSelection('NANO_BANANA_2_1', 'LOW', '2K'), {
    image_model: 'NANO_BANANA_2_1', image_thinking: 'LOW', image_resolution: null,
  })
  assert.deepEqual(flowImg.normalizeFlowImageSelection('NANO_BANANA_2_LITE', 'HIGH', '2K'), {
    image_model: 'NANO_BANANA_2_LITE', image_thinking: null, image_resolution: null,
  })
  assert.deepEqual(flowImg.normalizeFlowImageSelection('NANO_BANANA_PRO', 'MEDIUM', '2K'), {
    image_model: 'NANO_BANANA_PRO', image_thinking: null, image_resolution: null,
  })
  assert.equal(flowImg.flowImageLabel('NANO_BANANA_PRO'), 'Banana Pro')

  const e = require('react').createElement
  const html = el => require('react-dom/server').renderToStaticMarkup(el)
  const freshMarkup = html(e(flowImg.FlowImageModelFields, {
    value: flowImg.defaultFlowImageConfig(), onChange: () => {},
  }))
  assert.ok(!freshMarkup.includes('NANO_BANANA_PRO') && !freshMarkup.includes('Banana Pro'), 'new batch dropdown hides Banana Pro')

  const legacyMarkup = html(e(flowImg.FlowImageModelFields, {
    value: { image_model: 'NANO_BANANA_PRO', image_thinking: null, image_resolution: null },
    allowLegacyUnset: true, onChange: () => {},
  }))
  assert.ok(legacyMarkup.includes('value="NANO_BANANA_PRO"') && legacyMarkup.includes('Nano Banana Pro (cũ)'), 'legacy batch preserves Banana Pro without silent switch')
})

test('payloads: Flow image options sent for Flow x Muse (FLOW) and Phased, omitted when MUSE image engine or Vids', () => {
  const base = { name: 'Lô', flowkit_project_id: 'p1', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'SP', clip_prompts: ['A'], kol_enabled: false }
  const phasedBody = api.inputBatchBody({ ...base, review_mode: 'PHASED', image_model: 'NANO_BANANA_3', image_thinking: 'HIGH', image_resolution: '2K' })
  assert.equal(phasedBody.image_model, 'NANO_BANANA_3')
  assert.equal(phasedBody.image_thinking, 'HIGH')
  assert.equal(phasedBody.image_resolution, '2K')

  const museImgBody = api.inputBatchBody({ ...base, review_mode: 'HYBRID', video_engine: 'MUSE', image_engine: 'MUSE', image_model: 'NANO_BANANA_3' })
  assert.equal(museImgBody.image_engine, 'MUSE')
  assert.ok(!('image_model' in museImgBody))

  const vidsBody = api.inputBatchBody({ ...base, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'vp1' })
  assert.ok(!('image_model' in vidsBody))
})

test('old preset missing image_model defaults to Banana 3 / MEDIUM / 1K on Phased & Flow x Muse', () => {
  const oldPreset = {
    id: 'pre1', name: 'Old', description: null, orientation: 'VERTICAL', material: 'realistic',
    image_prompt: 'P', clip_prompts: ['C1'], kol_enabled: false, kol_asset: null,
    archived_at: null, created_at: '2026-01-01', updated_at: '2026-01-01',
  }
  const applied = presetHelpers.applyPreset(helpers.newBatchDraft('PHASED'), oldPreset)
  assert.equal(applied.image_model, 'NANO_BANANA_3')
  assert.equal(applied.image_thinking, 'MEDIUM')
  assert.equal(applied.image_resolution, '1K')

  const newPreset = { ...oldPreset, image_model: 'NANO_BANANA_2_1', image_thinking: 'LOW', image_resolution: null }
  const applied2 = presetHelpers.applyPreset(helpers.newBatchDraft('MUSE'), newPreset)
  assert.equal(applied2.image_model, 'NANO_BANANA_2_1')
  assert.equal(applied2.image_thinking, 'LOW')
  assert.equal(applied2.image_resolution, null)
})

test('UI wiring: Engine tạo ảnh on Flow x Muse, Phong cách hidden on Phased, per-image regenerate fields in Tab 2', () => {
  const autoPage = source('production/AutoBatchPage.tsx')
  assert.ok(autoPage.includes('Engine tạo ảnh'), 'Flow x Muse label renamed to Engine tạo ảnh')
  assert.ok(!autoPage.includes('>Model tạo ảnh<select value={draft.image_engine'), 'Old Model tạo ảnh label removed')
  assert.ok(autoPage.includes("mode === 'PHASED' ? null : <label>Phong cách"), 'Phong cách hidden on Phased Batch')
  assert.ok(autoPage.includes('<FlowImageModelFields'), 'FlowImageModelFields mounted')
  assert.ok(autoPage.includes('<VideoModelSelect'), 'VideoModelSelect preserved')

  const reviewPage = source('production/PhasedImageReview.tsx')
  assert.ok(reviewPage.includes('<FlowImageModelFields'), 'Per-image Flow image model override in Tab 2 regenerate')
  assert.ok(reviewPage.includes('config_warning'), 'Downgrade warning rendered in Tab 2 card and lightbox')
})

test('summary shows Muse image engine and omits Google Flow project requirement when MUSE image engine is selected', () => {
  const { AutoBatchSummary } = require('../src/production/AutoBatchSummary.tsx')
  const e = require('react').createElement
  const html = el => require('react-dom/server').renderToStaticMarkup(el)
  const base = {
    ...helpers.newBatchDraft('MUSE'),
    name: 'Lô Muse',
    image_prompt: 'SP',
    clip_prompts: ['Clip 1'],
  }
  const museMarkup = html(e(AutoBatchSummary, {
    draft: { ...base, image_engine: 'MUSE', flowkit_project_id: '', flow_target: null },
    plan: null, projects: [], pendingCount: 1, pendingKol: false, mode: 'MUSE',
  }))
  assert.ok(museMarkup.includes('<dt>Engine ảnh</dt><dd>Muse</dd>'), 'shows Muse as image engine')
  assert.ok(!museMarkup.includes('Google Flow project'), 'hides Google Flow project row and missing requirement')
  assert.ok(!museMarkup.includes('Cần bổ sung:'), 'no missing fields when Muse image batch is complete')

  const flowMarkup = html(e(AutoBatchSummary, {
    draft: { ...base, image_engine: 'FLOW', flowkit_project_id: '' },
    plan: null, projects: [], pendingCount: 1, pendingKol: false, mode: 'MUSE',
  }))
  assert.ok(flowMarkup.includes('<dt>Engine ảnh</dt><dd>Google Flow</dd>'), 'shows Google Flow when FLOW image engine is chosen')
  assert.ok(flowMarkup.includes('Cần bổ sung: Google Flow project.'), 'still requires Google Flow project for FLOW image engine')
})
