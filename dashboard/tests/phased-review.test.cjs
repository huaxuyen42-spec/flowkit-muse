/* Phased Batch TASK 02: image review helpers, create identity and page wiring.
 * Same harness as auto-batch-idempotency.test.cjs; no network, no Flow call and no generation. */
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

const api = require('../src/production/api.ts')
const idem = require('../src/production/autoBatchIdempotency.ts')
const helpers = require('../src/production/phasedReviewHelpers.ts')
const source = name => fs.readFileSync(path.resolve(__dirname, '../src', name), 'utf8')

const draft = overrides => ({
  name: 'Lô theo giai đoạn', flowkit_project_id: '11111111-1111-4111-8111-111111111111', orientation: 'VERTICAL', material: 'realistic',
  image_prompt: 'Sản phẩm trên bàn đá', clip_prompts: ['Cận cảnh'], kol_enabled: false, ...overrides,
})
const version = (n, status, extra = {}) => ({ asset_id: `a${n}`, version: n, status, decision: 'PENDING', prompt: null, preview_url: status === 'READY' ? `/api/production/assets/a${n}/file` : null, error: null, created_at: 'now', ...extra })
const item = (job, state, versions, extra = {}) => ({ item_id: `i-${job}`, position: 1, original_filename: `${job}.png`, ref_asset_url: null, job_id: job, name: job, job_status: 'DRAFT', error: null, image_prompt: 'p', image_state: state, selected_asset_id: null, selection: null, current_asset_id: versions.at(-1)?.asset_id || null, ready_for_video: state === 'READY', can_regenerate: true, regenerate_block_reason: null, versions, ...extra })

test('AUTO create payload is byte-identical; PHASED adds review_mode to body and fingerprint', () => {
  assert.equal('review_mode' in api.inputBatchBody(draft()), false)
  assert.equal(api.inputBatchBody(draft({ review_mode: 'PHASED' })).review_mode, 'PHASED')
  assert.notEqual(idem.attemptFingerprint(draft(), [], null), idem.attemptFingerprint(draft({ review_mode: 'PHASED' }), [], null))
  // Saved-config comparison ignores the mode, so a phased plan is not reported as unsaved.
  assert.deepEqual(api.inputBatchAPI.toDraft(draft({ review_mode: 'PHASED' })), api.inputBatchAPI.toDraft(draft()))
})

test('card shows the version in use, else the newest finished one', () => {
  assert.equal(helpers.shownVersion(item('j', 'REGENERATING', [version(1, 'READY'), version(2, 'GENERATING')])).asset_id, 'a1')
  assert.equal(helpers.shownVersion(item('j', 'READY', [version(1, 'READY'), version(2, 'READY')])).asset_id, 'a2')
  assert.equal(helpers.shownVersion(item('j', 'READY', [version(1, 'READY'), version(2, 'READY')], { selected_asset_id: 'a1' })).asset_id, 'a1')
  assert.equal(helpers.shownVersion(item('j', 'FAILED', [version(1, 'FAILED')])).asset_id, 'a1')
  assert.equal(helpers.shownVersion(item('j', 'NOT_STARTED', [])), undefined)
})

test('gallery polls only while a result is owed', () => {
  const settled = { items: [item('a', 'READY', [version(1, 'READY')]), item('b', 'FAILED', [version(2, 'FAILED')])] }
  assert.equal(helpers.polling(settled), false)
  assert.equal(helpers.polling({ items: [...settled.items, item('c', 'REGENERATING', [version(3, 'READY'), version(4, 'GENERATING')])] }), true)
})

test('only a HYBRID READY image still in AUTO selection needs an explicit chốt', () => {
  const auto = item('j', 'READY', [version(1, 'READY')], { selected_asset_id: 'a1', selection: 'AUTO' })
  assert.equal(helpers.needsApproval(auto, true), true)
  assert.equal(helpers.needsApproval({ ...auto, selection: 'MANUAL' }, true), false)
  assert.equal(helpers.needsApproval(auto, false), false)
  assert.equal(helpers.needsApproval(item('j', 'GENERATING', [version(1, 'GENERATING')], { selection: 'AUTO' }), true), false)
})

test('hybrid cards drop the per-image chốt; the bulk action is the one shared button', () => {
  const gallery = source('production/PhasedImageReview.tsx')
  // The card-level approve button is gone: the shared bulk button approves the
  // exact ticked images. The lightbox keeps its manual per-image path.
  assert.ok(!gallery.includes('Chốt ảnh để tạo clip'), 'per-card approve button removed')
  for (const copy of ['Chốt ảnh này để tạo clip', 'needsApproval(item, hybrid)',
                      "const hybrid = review?.review_mode === 'HYBRID'", 'tab Quản lý video', 'vidsAPI.startBatch(batchId, jobIds)']) assert.ok(gallery.includes(copy), copy)
  // One main button for both modes; no separate bulk "Chốt N ảnh" button/step.
  assert.ok(gallery.includes('{continueLabel(selectedCount)}'))
  assert.equal((gallery.match(/continueLabel\(/g) || []).length, 1)
  assert.ok(!/Chốt \$\{|Chốt.*\bselectedCount\b/.test(gallery))
  assert.ok(!gallery.includes('startScheduler') && !gallery.includes('Bật scheduler'))
})

test('both modes use a top-left product tick separate from zoom and version selection', () => {
  const gallery = source('production/PhasedImageReview.tsx')
  const css = source('production/phasedReview.css')
  assert.ok(gallery.includes('className="phased-thumb-wrap"'))
  assert.ok(gallery.includes('className="phased-check"'))
  const card = gallery.slice(gallery.indexOf('className="phased-thumb-wrap"'), gallery.indexOf('phased-name-row'))
  assert.ok(card.indexOf('</button>') < card.indexOf('phased-check'), 'tick is a sibling of the zoom button')
  assert.ok(!gallery.includes('{!hybrid && <input type="checkbox"'), 'PHASED no longer has a second name-row tick')
  assert.ok(!gallery.includes('{hybrid && <label className="phased-check"'), 'corner tick shared by both modes')
  assert.ok(css.includes('.phased-review .phased-check { position: absolute; top: 8px; left: 8px;'))
  assert.ok(css.includes('.phased-thumb-wrap > .phased-state'), 'state pill stays separate from tick and image')
  assert.ok(gallery.includes('data-selected={selected.has(entry.job_id)}'))
})

test('PHASED gallery exposes per-product ticks, select-all and the shared continue action', () => {
  const gallery = source('production/PhasedImageReview.tsx')
  for (const gone of ['Duyệt tất cả', '>Duyệt<', 'phasedAPI.approve', 'approveAll']) assert.ok(!gallery.includes(gone), gone)
  for (const copy of ['Dùng phiên bản này', 'Sửa prompt &amp; tạo lại', 'Ảnh sản phẩm gốc (Ref)', 'Ảnh Google Flow tạo', 'Đang tạo lại', 'Tạo lỗi', 'Sẵn sàng',
                      'Chọn tất cả', 'type="checkbox"', 'toggleAll', 'toggle(entry.job_id)']) assert.ok(gallery.includes(copy), copy)
  // Every in-use image is tickable; only video-eligible products are submitted.
  assert.ok(gallery.includes('eligibleForVideo(entry, hybrid)'))
  assert.ok(gallery.includes('disabled={disabled || !selectable}'))
  assert.ok(gallery.includes('disabled || selectedCount === 0'))
  // Zero ticked products is a local no-op: no bulk call is ever made.
  assert.ok(gallery.includes('if (!jobIds.length) return'))
  assert.ok(gallery.includes('selected.has(entry.job_id) && eligibleForVideo(entry, hybrid)'))
  assert.ok(gallery.includes('phasedAPI.continueClips(batchId, jobIds)'))
  assert.ok(gallery.includes('? new Set() : new Set(selectableIds)'))
  assert.ok(gallery.includes('disabled || submitting.current'))
})

test('clip progress polls while active and stops at the clip boundary', () => {
  assert.equal(helpers.continueLabel(8), 'Tiếp tục tạo video cho 8 sản phẩm')
  for (const n of [0, 1, 2]) {
    const value = item('j', 'READY', [version(1, 'READY')], {
      clips_started: true, clips_completed: n, clips_total: 2, clip_state: n === 2 ? 'READY' : 'GENERATING',
    })
    assert.ok(helpers.clipLabel(value).endsWith(`${n}/2`))
    assert.equal(helpers.polling({ items: [value] }), n !== 2)
  }
})

test('tickable products: PHASED follows backend eligibility, HYBRID needs a finished shown image', () => {
  const ready = item('j', 'READY', [version(1, 'READY')])
  const waiting = item('j', 'GENERATING', [version(1, 'GENERATING')])
  assert.equal(helpers.eligibleForVideo(ready, false), true)
  assert.equal(helpers.eligibleForVideo(waiting, false), false)
  assert.equal(helpers.eligibleForVideo({ ...ready, ready_for_video: false }, false), false)
  assert.equal(helpers.eligibleForVideo(ready, true), true)
  assert.equal(helpers.eligibleForVideo(waiting, true), false)
  // A product being regenerated is never ticked, even while an older READY version is shown.
  assert.equal(helpers.eligibleForVideo(item('j', 'REGENERATING', [version(1, 'READY'), version(2, 'GENERATING')]), true), false)
  assert.equal(item('j', 'READY', [version(1, 'READY')], { selected_asset_id: 'a1', selection: 'MANUAL' }).selection, 'MANUAL')
  assert.equal(helpers.eligibleForVideo(item('j', 'READY', [version(1, 'READY')], { selected_asset_id: 'a1', selection: 'MANUAL' }), true), true)
  assert.equal(helpers.selectionLabel(0, 3), 'Đã chọn 0/3 sản phẩm đủ điều kiện')
  assert.equal(helpers.selectionLabel(2, 3), 'Đã chọn 2/3 sản phẩm đủ điều kiện')
})

test('bulk summary reports approvals, clips, blocks, errors and the scheduler honestly', () => {
  assert.equal(helpers.bulkActionLabel({ approved: ['a', 'b'], submitted: [{}], blocked: [], errors: [], scheduler: { running: true } }),
    'Đã chốt 2 ảnh · gửi 1 clip · LAB scheduler đang chạy cho lượt này.')
  const partial = helpers.bulkActionLabel({ approved: [], submitted: [], blocked: [{ reason: 'LAB offline' }], errors: [{}], scheduler: null })
  assert.ok(partial.includes('1 sản phẩm bị chặn: LAB offline') && partial.includes('1 lỗi cần kiểm tra'))
  assert.ok(partial.includes('LAB scheduler chưa chạy'))
})

test('continue always sends an explicit selection; only an omitted argument stays legacy', async () => {
  const saved = global.fetch, calls = []
  global.fetch = async (url, init) => {
    calls.push({ url, ...init })
    return { ok: true, json: async () => ({ transitioned_job_ids: ['j'] }) }
  }
  try {
    assert.deepEqual(await api.phasedAPI.continueClips('batch', ['j1', 'j2']), { transitioned_job_ids: ['j'] })
    assert.equal(calls.length, 1)
    assert.equal(calls[0].url, '/api/production/input-batches/batch/phased/continue-clips')
    assert.equal(calls[0].method, 'POST')
    assert.equal(calls[0].body, JSON.stringify({ job_ids: ['j1', 'j2'] }))
    // An explicit empty selection is still sent so the server rejects it (422);
    // it can never silently turn into "everything".
    await api.phasedAPI.continueClips('batch', [])
    assert.equal(calls[1].body, JSON.stringify({ job_ids: [] }))
    assert.deepEqual(await api.phasedAPI.continueClips('batch'), { transitioned_job_ids: ['j'] })
    assert.equal(calls[2].body, undefined)
  } finally { global.fetch = saved }
})

test('hybrid shared action posts exactly the ticked job ids to the vids start route', async () => {
  const saved = global.fetch, calls = []
  global.fetch = async (url, init) => {
    calls.push({ url, ...init })
    return { ok: true, json: async () => ({ groups: [], eligible_count: 0, action: { approved: [], submitted: [] } }) }
  }
  try {
    await api.vidsAPI.startBatch('batch', ['j1', 'j3'])
    assert.equal(calls.length, 1)
    assert.equal(calls[0].url, '/api/production/input-batches/batch/vids/start')
    assert.equal(calls[0].method, 'POST')
    assert.equal(calls[0].body, JSON.stringify({ job_ids: ['j1', 'j3'] }))
    // An explicit empty selection reaches the server as-is and is refused there.
    await api.vidsAPI.startBatch('batch', [])
    assert.equal(calls[1].body, JSON.stringify({ job_ids: [] }))
  } finally { global.fetch = saved }
})

test('route, chooser and page keep AUTO intact while adding the phased mode', () => {
  const app = source('App.tsx'), chooser = source('production/CustomBatchPage.tsx'), page = source('production/AutoBatchPage.tsx')
  assert.match(app, /path="\/production\/bulk\/auto" element={<AutoBatchPage key="auto" \/>}/)
  assert.match(app, /path="\/production\/bulk\/phased" element={<AutoBatchPage key="phased" mode="PHASED" \/>}/)
  for (const copy of ['Tự động', 'Tùy chỉnh', 'Theo giai đoạn', '/production/bulk/phased']) assert.ok(chooser.includes(copy), copy)
  for (const copy of ["'flowkit.production.phasedBatch.draft.v1'", "'flowkit.production.phasedBatch.plan.v1'", 'Tạo ảnh toàn lô', '<PhasedImageReview', "execute('FINAL', true)"]) assert.ok(page.includes(copy), copy)
  // The phased page offers no clip/final action; the backend refuses them too.
  // TASK04.1 replaces the show/hide form with mounted panels; AUTO keeps the same form.
  assert.ok(page.includes("hidden={phased && tab !== 'config'}"))
  const phasedBlock = page.slice(page.indexOf('id="panel-images"'), page.indexOf('<form onSubmit'))
  assert.ok(phasedBlock.includes('<PhasedImageReview'))
  assert.doesNotMatch(phasedBlock, /execute\('(CLIPS|FINAL)'/)
})

test('image management: ordinary retries stay direct; unknown PHASED retries require confirmation', () => {
  const gallery = source('production/PhasedImageReview.tsx')
  assert.ok(gallery.includes('window.confirm'), 'unknown retries require explicit risk acceptance')
  assert.ok(gallery.includes('!hybrid && !!target.regenerate_requires_confirmation'))
  assert.ok(gallery.includes('if (acceptUnknown && !confirmUnknownImage()) return'))
  for (const copy of ['Tạo lại với prompt mới', 'quickRegenerate', 'shownVersion(target)?.prompt ?? target.image_prompt', 'show(entry, true)']) assert.ok(gallery.includes(copy), copy)
})

test('auto retry: shared numeric config, per-scope switch, status labels and PUT contract', () => {
  const { autoRetryLabel, autoRetryState } = require('../src/production/autoRetryHelpers.ts')
  assert.equal(autoRetryLabel(0, 5, 'ACTIVE'), '')
  assert.equal(autoRetryLabel(2, 5, 'ACTIVE'), 'Đang thử lại 2/5')
  assert.equal(autoRetryLabel(1, 5, 'SUCCESS'), 'Đã thành công')
  assert.equal(autoRetryLabel(5, 5, 'EXHAUSTED'), 'Hết lượt retry')
  assert.equal(autoRetryState(true, 1, 5), 'SUCCESS')
  assert.equal(autoRetryState(false, 5, 5), 'EXHAUSTED')
  assert.equal(autoRetryState(false, 2, 5), 'ACTIVE')
  assert.equal(autoRetryState(false, 0, 5), null)
  const controls = source('production/AutoRetryControls.tsx')
  for (const copy of ['Số lần retry tối đa', 'Khoảng cách retry (giây)', 'Lưu cấu hình retry',
                      "method: 'PUT'", '/phased/auto-retry']) assert.ok(controls.includes(copy), copy)
  // The interval is the user's number, never a hardcoded 30.
  assert.ok(!controls.includes('retry every 30') && !controls.includes("interval: 30"))
  // Both management tabs mount their own switch and per-item retry status.
  const gallery = source('production/PhasedImageReview.tsx')
  const videos = source('production/PhasedVideoReview.tsx')
  assert.ok(gallery.includes('scope="image"') && gallery.includes('phased-retry-state'))
  assert.ok(videos.includes('scope="video"') && videos.includes('phased-retry-state'))
})

test('auto retry PUT sends only edited fields, never batch identity or another lane switch', () => {
  const controls = source('production/AutoRetryControls.tsx')
  assert.ok(controls.includes("Partial<Omit<PhasedAutoRetryConfig, 'batch_id'>>"), 'identity excluded from changes')
  assert.ok(controls.includes('body: JSON.stringify(changes)'), 'only the edited subset is sent')
  assert.ok(controls.includes('save({ [switchKey]: e.target.checked })'), 'switch sends only its own lane')
  assert.ok(controls.includes('save({ max_attempts: config.max_attempts, interval_seconds: config.interval_seconds })'), 'numbers do not overwrite either switch')
  assert.ok(!controls.includes('body: JSON.stringify(next)'), 'must not PUT the GET response verbatim')
})

test('image manual retry maps allowlisted FLOW_TARGET_* codes; other errors keep friendlyError wording', () => {
  const { flowTargetError } = require('../src/production/autoBatchHelpers.ts')
  const gallery = source('production/PhasedImageReview.tsx')
  assert.equal((gallery.match(/targetAware: true/g) || []).length, 2)
  for (const [code, status] of [['FLOW_TARGET_UNAVAILABLE', 409], ['FLOW_TARGET_AMBIGUOUS', 409],
      ['FLOW_TARGET_ACCOUNT_MISMATCH', 422], ['FLOW_TARGET_PROJECT_MISMATCH', 422]]) {
    const msg = flowTargetError(new Error(`API ${status}: {"detail": "${code}: conn-77 secret-token-xyz"}`))
    assert.ok(msg && !msg.includes(code) && !msg.includes('conn-77') && !msg.includes('secret-token'), code)
  }
  assert.equal(flowTargetError(new Error('API 409: {"detail": "Materialized input batches: keep me"}')), null)
  assert.equal(flowTargetError(new Error('API 500: {"detail": "FLOW_TARGET_UNAVAILABLE"}')), null)
  assert.equal(flowTargetError(new Error('boom')), null)
})

test('manual reference-upload retry: shown only for eligible upload-failed cards', () => {
  const gallery = source('production/PhasedImageReview.tsx')
  assert.ok(gallery.includes('Thử lại upload ảnh tham chiếu'), 'button label')
  assert.ok(gallery.includes('{entry.can_retry_upload &&'), 'rendered only when backend says eligible')
  assert.ok(gallery.includes('/retry-upload'), 'hits the retry-upload endpoint')
  // The two regenerate buttons are untouched.
  for (const copy of ['quickRegenerate', 'show(entry, true)']) assert.ok(gallery.includes(copy), copy)
})
