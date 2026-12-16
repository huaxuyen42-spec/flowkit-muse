/* Flow x Muse (M4): entry, route, payload/persistence shapes, page wiring and
 * the Muse API surface. No network, no generation; same harness as hybrid-batch. */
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
const helpers = require('../src/production/autoBatchHelpers.ts')
const center = require('../src/production/batchCenterHelpers.ts')
const muse = require('../src/production/museApi.ts')
const source = name => fs.readFileSync(path.resolve(__dirname, '../src', name), 'utf8')
const base = { name: 'Lô muse', flowkit_project_id: 'p1', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'SP', clip_prompts: ['A', 'B'], kol_enabled: false }

test('chooser adds the Flow x Muse card and keeps every existing mode', () => {
  const chooser = source('production/CustomBatchPage.tsx')
  for (const copy of ['/production/bulk/auto', '/production/bulk/custom', '/production/bulk/phased', '/production/bulk/hybrid', '/production/bulk/muse', 'Flow x Muse'])
    assert.ok(chooser.includes(copy), copy)
})

test('muse route mounts the shared workspace with mode=MUSE; other routes unchanged', () => {
  const app = source('App.tsx')
  assert.match(app, /path="\/production\/bulk\/muse" element={<AutoBatchPage key="muse" mode="MUSE" \/>}/)
  assert.match(app, /path="\/production\/bulk\/hybrid" element={<AutoBatchPage key="hybrid" mode="HYBRID" \/>}/)
  assert.match(app, /path="\/production\/bulk\/phased" element={<AutoBatchPage key="phased" mode="PHASED" \/>}/)
})

test('a new Muse draft is a portrait HYBRID batch on the MUSE engine', () => {
  const draft = helpers.newBatchDraft('MUSE')
  assert.equal(draft.review_mode, 'HYBRID')
  assert.equal(draft.video_engine, 'MUSE')
  assert.equal(draft.orientation, 'VERTICAL')
  assert.equal(draft.muse_duration_sec, 8)
  assert.ok(!('muse_silent' in draft), 'silent option was removed')
  assert.notEqual(draft, helpers.emptyDraft)
})

test('create payload: Muse sends only Muse fields; Vids and Phased payloads keep their shape', () => {
  const body = api.inputBatchBody({ ...base, review_mode: 'HYBRID', video_engine: 'MUSE', muse_duration_sec: 10 })
  assert.equal(body.review_mode, 'HYBRID')
  assert.equal(body.video_engine, 'MUSE')
  assert.equal(body.muse_aspect_ratio, '9:16')
  assert.equal(body.muse_duration_sec, 10)
  assert.ok(!('muse_silent' in body), 'silent option was removed')
  for (const key of ['vids_profile_id', 'vids_model', 'vids_aspect_ratio', 'vids_duration_sec']) assert.ok(!(key in body), key)
  const horizontal = api.inputBatchBody({ ...base, orientation: 'HORIZONTAL', review_mode: 'HYBRID', video_engine: 'MUSE' })
  assert.equal(horizontal.muse_aspect_ratio, '16:9')
  const vids = api.inputBatchBody({ ...base, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'prof' })
  assert.equal(vids.video_engine, 'GOOGLE_VIDS')
  assert.ok(!('muse_duration_sec' in vids) && !('muse_silent' in vids))
  const phased = api.inputBatchBody({ ...base, review_mode: 'PHASED' })
  assert.ok(!('video_engine' in phased) && !('muse_duration_sec' in phased))
})

test('toDraft is idempotent for a stored Muse batch and ignores a legacy silence column', () => {
  const stored = { ...base, id: 'b1', review_mode: 'HYBRID', video_engine: 'MUSE', muse_duration_sec: 6, muse_silent: 1, items: [], jobs: [] }
  const draft = api.inputBatchAPI.toDraft(stored)
  assert.equal(draft.video_engine, 'MUSE')
  assert.equal(draft.muse_duration_sec, 6)
  assert.ok(!('muse_silent' in draft))
  assert.ok(!('vids_profile_id' in draft))
  assert.deepEqual(api.inputBatchAPI.toDraft({ ...stored, ...draft }), draft)
  const vids = api.inputBatchAPI.toDraft({ ...base, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'prof' })
  assert.equal(vids.video_engine, 'GOOGLE_VIDS')
  assert.ok(!('muse_duration_sec' in vids))
})

test('a stored batch opens on the page that owns it', () => {
  assert.equal(helpers.pageModeOf({ review_mode: 'HYBRID', video_engine: 'MUSE' }), 'MUSE')
  assert.equal(helpers.pageModeOf({ review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS' }), 'HYBRID')
  assert.equal(helpers.pageModeOf({ review_mode: 'PHASED' }), 'PHASED')
  assert.equal(helpers.pageModeOf({ review_mode: 'AUTO' }), 'AUTO')
  const page = source('production/AutoBatchPage.tsx')
  assert.equal((page.match(/const owner = pageModeOf\(/g) || []).length, 2, 'clone + restore both route by owner')
  assert.ok(page.includes("MUSE: '/production/bulk/muse'"))
  assert.ok(page.includes("MUSE: { draft: 'flowkit.production.museBatch.draft.v1', plan: 'flowkit.production.museBatch.plan.v1' }"))
})

test('clone keeps the Muse engine and settings, never accounts or media', () => {
  const copy = center.cloneBatchDraft({ ...base, id: 'b1', review_mode: 'HYBRID', video_engine: 'MUSE', muse_duration_sec: 10, muse_silent: 1, items: [], jobs: [] })
  assert.equal(copy.video_engine, 'MUSE')
  assert.equal(copy.muse_duration_sec, 10)
  assert.ok(!('muse_silent' in copy))
  assert.ok(!('vids_profile_id' in copy))
})

test('page wiring: Muse gets its own Tab 1 section and Tab 3, Vids sections stay HYBRID-only', () => {
  const page = source('production/AutoBatchPage.tsx')
  assert.ok(page.includes('{muse && <MuseConfigSection'), 'Tab 1 Muse section')
  assert.ok(page.includes('muse ? <MuseVideoReview'), 'Tab 3 Muse review')
  assert.ok(page.includes("{mode === 'HYBRID' && <HybridVidsSection"), 'Vids section stays HYBRID-only')
  assert.ok(page.includes('{!external && <VideoModelSelect'), 'no Flow video model for external engines')
  assert.ok(page.includes('<PhasedImageReview batchId={plan.id} muse={muse}'), 'all three modes use the same image review')
})

test('museAPI sends exactly the documented requests', async () => {
  const original = global.fetch, calls = []
  global.fetch = async (url, options = {}) => {
    calls.push({ url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : undefined })
    return { ok: true, json: async () => ({}) }
  }
  try {
    await muse.museAPI.scheduler('b1')
    await muse.museAPI.setAccounts('b1', ['a', 'b'])
    await muse.museAPI.setLimits('b1', { max_workers: 3 })
    await muse.museAPI.start('b1')
    await muse.museAPI.pause('b1')
    await muse.museAPI.regenerate('b1', 'j1', 'c1', '  closer  ')
    await muse.museAPI.regenerate('b1', 'j1', 'c1')
    await muse.museAPI.select('b1', 'j1', 'c1', 'a1')
    await muse.museAPI.reconcile('b1', 'j1', 'c1', ' checked ')
  } finally { global.fetch = original }
  const p = '/api/production/input-batches/b1/muse'
  assert.deepEqual(calls.map(c => [c.method, c.url.slice(c.url.indexOf('/api/'))]), [
    ['GET', `${p}/scheduler`], ['PUT', `${p}/accounts`], ['PUT', `${p}/limits`], ['POST', `${p}/start`],
    ['POST', `${p}/pause`], ['POST', `${p}/jobs/j1/clips/c1/regenerate`], ['POST', `${p}/jobs/j1/clips/c1/regenerate`],
    ['POST', `${p}/jobs/j1/clips/c1/select`], ['POST', `${p}/jobs/j1/clips/c1/reconcile`]])
  assert.deepEqual(calls[1].body, { account_ids: ['a', 'b'] })
  assert.deepEqual(calls[5].body, { prompt: 'closer' })
  assert.deepEqual(calls[6].body, {})
  assert.deepEqual(calls[8].body, { confirm_no_video: true, note: 'checked' })
})

test('labels: ETA, quota and task states', () => {
  assert.equal(muse.etaLabel(0), 'Không còn clip chờ')
  assert.equal(muse.etaLabel(150), '~2 phút 30 giây')
  assert.equal(muse.etaLabel(45), '~45 giây')
  assert.equal(muse.quotaLabel(null), 'Chưa đọc quota')
  assert.equal(muse.quotaLabel({ weekly_used_pct: 10, weekly_reset: 'Nov 28', extra_left: '1B tokens left' }), 'Tuần 10% (reset Nov 28) · token: 1B tokens')
  assert.equal(muse.museTaskLabel({ status: 'SUBMITTED', gateway_status: 'processing', account: { account_id: 'a', label: 'x@y', sent: true } }), 'Muse đang tạo · x@y')
  assert.equal(muse.museTaskLabel({ status: 'UNKNOWN' }), 'Chưa rõ kết quả')
  assert.equal(muse.museTaskLabel({ status: 'FAILED', error_code: 'QUOTA_EXHAUSTED' }), 'Lỗi QUOTA_EXHAUSTED')
  assert.equal(muse.museTaskLabel({ status: 'FAILED', error_code: 'WEEKLY_VIDEO_LIMIT' }), 'Hết hạn mức video tuần')
  assert.equal(muse.museTaskLabel(null), null)
})

test('JSON video prompts: Muse batches may opt in; Vids/Auto never send the JSON mode', () => {
  const muse = { ...base, review_mode: 'HYBRID', video_engine: 'MUSE', video_prompt_mode: 'JSON', clip_prompts: ['ignored'] }
  assert.equal(helpers.jsonVideoPrompts(muse), true)
  assert.equal(helpers.missingClipPrompts({ ...muse, clip_prompts: [] }), false, 'JSON needs no common clip prompts')
  const body = api.inputBatchBody(muse)
  assert.equal(body.video_prompt_mode, 'JSON')
  assert.deepEqual(body.clip_prompts, [], 'COMMON text never becomes fallback clips')
  assert.equal(body.video_engine, 'MUSE')
  const common = api.inputBatchBody({ ...muse, video_prompt_mode: 'COMMON' })
  assert.equal(common.video_prompt_mode, 'COMMON')
  assert.deepEqual(common.clip_prompts, ['ignored'])
  const vids = api.inputBatchBody({ ...base, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'p', video_prompt_mode: 'JSON' })
  assert.ok(!('video_prompt_mode' in vids), 'Google Vids never sends JSON mode')
  assert.equal(helpers.jsonVideoPrompts({ ...base, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', video_prompt_mode: 'JSON' }), false)
  const draft = api.inputBatchAPI.toDraft({ ...base, id: 'b1', review_mode: 'HYBRID', video_engine: 'MUSE', video_prompt_mode: 'JSON', clip_prompts: [], items: [], jobs: [] })
  assert.equal(draft.video_prompt_mode, 'JSON')
  assert.deepEqual(api.inputBatchAPI.toDraft({ ...draft, id: 'b1', items: [], jobs: [] }), draft, 'idempotent')
  const copy = center.cloneBatchDraft({ ...base, id: 'b1', review_mode: 'HYBRID', video_engine: 'MUSE', video_prompt_mode: 'JSON', clip_prompts: [], items: [], jobs: [] })
  assert.equal(copy.video_prompt_mode, 'JSON')
  const page = source('production/AutoBatchPage.tsx')
  assert.ok(page.includes("{(mode === 'PHASED' || muse) && <label className=\"production-check\"><input type=\"checkbox\" checked={jsonPrompts}"), 'Tab 1 toggle for Muse')
  assert.ok(page.includes("review_mode: muse ? 'HYBRID' : 'PHASED'"), 'toggling JSON keeps a Muse batch HYBRID')
  assert.ok(source('production/PhasedImageReview.tsx').includes("(!hybrid || muse) && review.video_prompt_mode === 'JSON' && <PromptJSONPanel"), 'Tab 2 JSON panel for Muse')
  assert.ok(source('production/MuseVideoReview.tsx').includes('counts.json_waiting'), 'Tab 3 shows products waiting for JSON')
})

test('account helpers: usable accounts, select-all toggle and one-time pre-selection', () => {
  const pool = [{ id: 'a', ok: true }, { id: 'b', ok: false }, { id: 'c', enabled: false }, { id: 'd' }]
  assert.deepEqual(muse.usableAccountIds(pool), ['a', 'd'])
  assert.deepEqual(muse.toggleAllAccounts([], pool), ['a', 'd'])
  assert.deepEqual(muse.toggleAllAccounts(['a'], pool), ['a', 'd'])
  assert.deepEqual(muse.toggleAllAccounts(['a', 'd'], pool), [], 'second click clears')
  assert.deepEqual(muse.toggleAllAccounts([], [{ id: 'x', ok: false }]), [])
  const empty = { accounts: [], running: false }
  assert.deepEqual(muse.autoSelectAccounts(empty, pool, false), ['a', 'd'])
  assert.equal(muse.autoSelectAccounts(empty, pool, true), null, 'only once per batch')
  assert.equal(muse.autoSelectAccounts({ accounts: [{ id: 'a' }], running: false }, pool, false), null, 'saved choice wins')
  assert.equal(muse.autoSelectAccounts({ accounts: [], running: true }, pool, false), null)
  assert.equal(muse.autoSelectAccounts(null, pool, false), null)
  assert.equal(muse.autoSelectAccounts(empty, [{ id: 'b', ok: false }], false), null)
})

test('Tab 2 Muse: "Tiếp tục tạo video" approves images through the Muse path, never Google Vids', async () => {
  const review = source('production/PhasedImageReview.tsx')
  const museBranch = review.slice(review.indexOf('if (muse) {'), review.indexOf('if (!hybrid) {'))
  assert.ok(museBranch.includes('museAPI.startSelected(batchId, jobIds)'))
  assert.ok(!museBranch.includes('vidsAPI'), 'no Google Vids call on the Muse path')
  const original = global.fetch, calls = []
  global.fetch = async (url, options = {}) => { calls.push({ url, body: JSON.parse(options.body) }); return { ok: true, json: async () => ({}) } }
  try { await muse.museAPI.startSelected('b1', ['j1', 'j2']) } finally { global.fetch = original }
  assert.ok(calls[0].url.endsWith('/api/production/input-batches/b1/muse/start-selected'))
  assert.deepEqual(calls[0].body, { job_ids: ['j1', 'j2'] })
})

test('Tab 3 Muse: one POST per generation click, and polling never submits', () => {
  const review = source('production/MuseVideoReview.tsx')
  for (const copy of ['museAPI.start(batchId)', 'museAPI.pause(batchId)', 'museAPI.setAccounts(batchId, ids)',
    'museAPI.regenerate(batchId, g.job_id, c.clip_id, prompt)', 'museAPI.select(batchId', 'museAPI.reconcile(batchId',
    'Xác nhận không có video', 'không tự gửi lại', '/finalize', 'window.confirm('])
    assert.ok(review.includes(copy), copy)
  assert.ok(!/setInterval\([^)]*regenerate/.test(review), 'polling never regenerates')
  assert.ok(review.includes("disabled={busy || savingAccounts || !saved.length || !queued}"), 'run needs saved accounts and queued clips')
  assert.ok(!review.includes('Lưu tài khoản'), 'no separate save-accounts button: every tick saves')
  assert.ok(review.includes('onChange={() => toggle(account.id)}') && review.includes('void saveAccounts('), 'tick saves at once')
  assert.ok(review.includes("'Chọn tài khoản để ước tính'"), 'no fake ETA without accounts')
  assert.ok(review.includes('Để trống = mỗi tài khoản 1 video cùng lúc'), 'max workers is explained')
  assert.ok(!source('production/MuseConfigSection.tsx').includes('muse_silent'), 'Tab 1 has no silent option')
})

test('Tab 3 Muse: Auto Retry saves per-batch limits without starting a batch', async () => {
  const original = global.fetch, calls = []
  global.fetch = async (url, options) => {
    calls.push([options.method, url.slice(url.indexOf('/api/')), JSON.parse(options.body)])
    return { ok: true, json: async () => ({}) }
  }
  try {
    await muse.museAPI.setLimits('b1', { retry_enabled: true })
    await muse.museAPI.setLimits('b1', { retry_max_attempts: 120, retry_interval_seconds: 30 })
  } finally { global.fetch = original }
  assert.deepEqual(calls, [
    ['PUT', '/api/production/input-batches/b1/muse/limits', { retry_enabled: true }],
    ['PUT', '/api/production/input-batches/b1/muse/limits', { retry_max_attempts: 120, retry_interval_seconds: 30 }],
  ])
  const review = source('production/MuseVideoReview.tsx')
  assert.match(review, /Số lượt retry<input type="number" min=\{1\} value=\{retryCount\}/)
  assert.match(review, /counts\.unknown && !retryEnabled/)
  assert.match(review, /counts\.needs_operator && !retryEnabled/)
  assert.doesNotMatch(review.slice(review.indexOf('function toggleRetry'), review.indexOf('async function regenerate')), /confirm|museAPI\.start/)
})

test('gateway API: read state, then explicit start/stop; nothing else', async () => {
  const original = global.fetch, calls = []
  global.fetch = async (url, options = {}) => { calls.push([options.method || 'GET', url.slice(url.indexOf('/api/'))]); return { ok: true, json: async () => ({}) } }
  try {
    await muse.museAPI.gateway()
    await muse.museAPI.startGateway()
    await muse.museAPI.stopGateway()
  } finally { global.fetch = original }
  assert.deepEqual(calls, [['GET', '/api/production/muse/gateway'], ['POST', '/api/production/muse/gateway/start'],
    ['POST', '/api/production/muse/gateway/stop']])
})

test('auto-select waits for a loaded account list; a stopped gateway never marks the batch done', () => {
  assert.equal(muse.shouldAutoSelect(false, false), false, 'gateway off: no list, no auto-select')
  assert.equal(muse.shouldAutoSelect(true, true), false, 'never while another save is running')
  assert.equal(muse.shouldAutoSelect(true, false), true)
  const review = source('production/MuseVideoReview.tsx')
  const effect = review.slice(review.indexOf('const autoKey'), review.indexOf('async function run('))
  assert.ok(effect.includes('if (!shouldAutoSelect(poolLoaded, pending.current)) return'), 'guard comes first')
  assert.ok(effect.indexOf('shouldAutoSelect(') < effect.indexOf("localStorage.setItem(autoKey, '1')"), 'mark only after the guard')
  const loader = review.slice(review.indexOf('function loadPool('), review.indexOf('const workersSeeded'))
  assert.ok(loader.includes('setPoolOff(true); setPoolLoaded(false)'), 'failed pool read leaves poolLoaded false')
  assert.ok(!loader.includes('.finally('), 'poolLoaded is never set on failure')
})

test('gateway control: Tab 1 can start and stop, Tab 3 can only start; off state is a hint, not a raw error', () => {
  const control = source('production/MuseGatewayControl.tsx')
  for (const copy of ['Khởi động Muse', 'Tắt Muse', 'museAPI.startGateway', 'museAPI.stopGateway', 'disabled={busy || !!state.open_tasks}'])
    assert.ok(control.includes(copy), copy)
  assert.ok(control.includes('canStop && <Button'), 'stop button is optional')
  const config = source('production/MuseConfigSection.tsx')
  assert.ok(config.includes('<MuseGatewayControl onStarted='), 'Tab 1 shows the full control')
  assert.ok(config.indexOf('<MuseGatewayControl') < config.indexOf('Tài khoản Muse trong gateway'), 'status sits above the account list')
  assert.ok(config.includes('Muse đang tắt — bấm "Khởi động Muse"'))
  assert.ok(!config.includes('Chưa kết nối được gateway Muse'), 'no raw connection error')
  const review = source('production/MuseVideoReview.tsx')
  assert.ok(review.includes('<MuseGatewayControl canStop={false}'), 'Tab 3: start only')
  assert.ok(review.includes('{poolOff && <div className="muse-gateway-off"><p>Muse đang tắt — bấm "Khởi động Muse".</p>'), 'Tab 3 shows the button only while off')
})

test('gateway control always releases the button and says what it is doing', () => {
  const control = source('production/MuseGatewayControl.tsx')
  // The stop call is the one that used to leave `busy` true for good: its button
  // stayed disabled until a reload, and the label read "đang khởi động".
  assert.ok(/finally\s*\{[^}]*setBusy\(false\)/.test(control), 'busy is cleared for both start and stop')
  assert.ok(!control.includes('setInterval'), 'no poll to get stuck in')
  assert.ok(control.includes("pending === 'stop' ? 'đang tắt…'"), 'stop has its own label')
})
