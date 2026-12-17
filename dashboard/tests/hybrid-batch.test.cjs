/* Hybrid Task 01 foundation: entry, route, four-tab workspace reuse, Vids config
 * payload/persistence shapes and the backend engine-isolation guard copy.
 * No network, no generation, same harness as phased-review.test.cjs. */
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
const source = name => fs.readFileSync(path.resolve(__dirname, '../src', name), 'utf8')
const backend = name => fs.readFileSync(path.resolve(__dirname, '../../agent', name), 'utf8')

const base = { name: 'Lô hybrid', flowkit_project_id: 'p1', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'SP', clip_prompts: ['A', 'B'], kol_enabled: false }
const vidsDraft = overrides => ({ ...base, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'prof_x', vids_model: 'OMNI_1080P', vids_aspect_ratio: '9:16', vids_duration_sec: 8, ...overrides })

test('Tạo nhiều video keeps AUTO/CUSTOM/PHASED cards and adds the Hybrid entry', () => {
  const chooser = source('production/CustomBatchPage.tsx')
  for (const copy of ['Tự động', 'Tùy chỉnh', 'Theo giai đoạn', '/production/bulk/auto', '/production/bulk/custom', '/production/bulk/phased'])
    assert.ok(chooser.includes(copy), copy)
  assert.ok(chooser.includes('/production/bulk/hybrid'), 'hybrid chooser card')
  assert.ok(chooser.includes('Google Vids'), 'hybrid card names the Vids engine')
})

test('hybrid route mounts the shared workspace component with mode=HYBRID; old routes unchanged', () => {
  const app = source('App.tsx')
  assert.match(app, /path="\/production\/bulk\/auto" element={<AutoBatchPage key="auto" \/>}/)
  assert.match(app, /path="\/production\/bulk\/phased" element={<AutoBatchPage key="phased" mode="PHASED" \/>}/)
  assert.match(app, /path="\/production\/bulk\/hybrid" element={<AutoBatchPage key="hybrid" mode="HYBRID" \/>}/)
})

test('hybrid reuses the four-tab phased workspace with its own storage slots and route', () => {
  const page = source('production/AutoBatchPage.tsx')
  for (const copy of ["'flowkit.production.hybridBatch.draft.v1'", "'flowkit.production.hybridBatch.plan.v1'",
    "HYBRID: '/production/bulk/hybrid'", "const phased = mode !== 'AUTO'",
    "review_mode: mode as 'PHASED' | 'HYBRID' }", '<HybridVidsSection'])
    assert.ok(page.includes(copy), copy)
  // The four tabs and their gating stay exactly as Phased.
  for (const copy of ["hidden={tab !== 'images'}", "hidden={tab !== 'videos'}", "hidden={tab !== 'finals'}",
    "hidden={phased && tab !== 'config'}", 'disabled={phasedStarted}', 'Tạo ảnh toàn lô'])
    assert.ok(page.includes(copy), copy)
  // Owner detection routes a HYBRID plan back to the hybrid workspace (Flow x Muse
  // moved the rule into pageModeOf so a MUSE-engine HYBRID plan opens /bulk/muse).
  assert.ok(page.includes('const owner = pageModeOf(source)'), 'clone owner')
  assert.ok(page.includes('const owner = pageModeOf(value)'), 'plan owner')
  assert.equal(helpers.pageModeOf({ review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS' }), 'HYBRID')
  assert.equal(helpers.pageModeOf({ review_mode: 'HYBRID' }), 'HYBRID')
})

test('HYBRID create payload carries the Vids config; AUTO/PHASED payloads stay unchanged', () => {
  const hybrid = api.inputBatchBody(vidsDraft())
  assert.equal(hybrid.review_mode, 'HYBRID')
  assert.equal(hybrid.video_engine, 'GOOGLE_VIDS')
  assert.equal(hybrid.vids_profile_id, 'prof_x')
  assert.equal(hybrid.vids_model, 'OMNI_1080P')
  assert.equal(hybrid.vids_aspect_ratio, '9:16')
  assert.equal(hybrid.vids_duration_sec, 8)
  // ONE common aspect ratio: derived from the batch orientation, never a second choice.
  assert.equal(api.inputBatchBody(vidsDraft({ orientation: 'HORIZONTAL', vids_aspect_ratio: '9:16' })).vids_aspect_ratio, '16:9')
  assert.equal(api.vidsAspectRatio('HORIZONTAL'), '16:9')
  assert.equal(api.vidsAspectRatio('VERTICAL'), '9:16')
  assert.equal(api.vidsAspectRatio(undefined), '9:16')
  const auto = api.inputBatchBody(base)
  for (const key of ['review_mode', 'video_engine', 'vids_profile_id', 'vids_model', 'vids_aspect_ratio', 'vids_duration_sec'])
    assert.equal(key in auto, false, key)
  const phased = api.inputBatchBody({ ...base, review_mode: 'PHASED' })
  assert.equal(phased.review_mode, 'PHASED')
  for (const key of ['video_engine', 'vids_profile_id', 'vids_model'])
    assert.equal(key in phased, false, key)
  // Update body keeps vids fields for HYBRID only.
  assert.ok(source('production/api.ts').includes('...modelChange(persistedModel, draft.video_model_key), ...vidsBody(draft)'), 'update spreads vidsBody')
})

test('toDraft restores a saved HYBRID batch and saved-config comparison stays mode-blind', () => {
  const batch = { name: 'L', flowkit_project_id: 'p', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'i', clip_prompts: ['a'], kol_enabled: false, video_model_key: null, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'prof_x', vids_model: 'OMNI_720P', vids_aspect_ratio: '16:9', vids_duration_sec: 10 }
  const draft = api.inputBatchAPI.toDraft(batch)
  assert.equal(draft.vids_profile_id, 'prof_x')
  assert.equal(draft.vids_model, 'OMNI_720P')
  // The common ratio follows the orientation, even when a stale stored value disagrees.
  assert.equal(draft.vids_aspect_ratio, '9:16')
  assert.equal(draft.vids_duration_sec, 10)
  // Mode-blind comparison: a PHASED batch and an equivalent draft compare equal.
  assert.deepEqual(api.inputBatchAPI.toDraft({ ...batch, review_mode: 'PHASED', video_engine: undefined, vids_profile_id: undefined, vids_model: undefined, vids_aspect_ratio: undefined, vids_duration_sec: undefined }),
    api.inputBatchAPI.toDraft({ name: 'L', flowkit_project_id: 'p', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'i', clip_prompts: ['a'], kol_enabled: false, video_model_key: null }))
})

test('a hydrated HYBRID draft re-serializes equal to its plan, so a saved batch is not dirty', () => {
  const batch = { name: 'TEst GG', flowkit_project_id: 'p', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'i', clip_prompts: ['a'], kol_enabled: false, video_model_key: null, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'prof_e1f9db5a', vids_model: 'OMNI_1080P', vids_aspect_ratio: '9:16', vids_duration_sec: 10 }
  const hydrated = api.inputBatchAPI.toDraft(batch)
  // AutoBatchPage.savedConfig re-runs toDraft on the draft; without the marker the
  // vids fields vanish and `unsaved` stays true forever after a successful save.
  assert.equal(hydrated.review_mode, 'HYBRID')
  const savedConfig = draft => JSON.stringify(api.inputBatchAPI.toDraft(draft))
  assert.equal(savedConfig(hydrated), savedConfig(batch))
  assert.deepEqual(api.inputBatchAPI.toDraft(hydrated), api.inputBatchAPI.toDraft(batch))
  // Vids edits made after a reload still reach the PATCH body.
  const edited = { ...hydrated, vids_profile_id: 'prof_other', vids_duration_sec: 8 }
  assert.equal(api.vidsBody(edited).vids_profile_id, 'prof_other')
  assert.equal(api.vidsBody(edited).vids_duration_sec, 8)
  // PHASED output stays marker-free, unchanged for AUTO/PHASED comparisons.
  assert.equal('review_mode' in api.inputBatchAPI.toDraft({ ...batch, review_mode: 'PHASED' }), false)
})

test('newBatchDraft: HYBRID carries Vids defaults; AUTO/PHASED drafts unchanged', () => {
  const hybrid = helpers.newBatchDraft('HYBRID')
  assert.equal(hybrid.review_mode, 'HYBRID')
  assert.equal(hybrid.video_engine, 'GOOGLE_VIDS')
  assert.equal(hybrid.vids_model, 'OMNI_1080P')
  assert.equal(hybrid.vids_aspect_ratio, '9:16')
  assert.equal(hybrid.vids_duration_sec, 8)
  assert.equal(hybrid.vids_profile_id, null)
  assert.deepEqual(helpers.newBatchDraft('AUTO'), helpers.emptyDraft)
  assert.deepEqual(helpers.newBatchDraft('PHASED'), {
    ...helpers.emptyDraft,
    review_mode: 'PHASED',
    image_model: 'NANO_BANANA_3',
    image_thinking: 'MEDIUM',
    image_resolution: '1K',
  })
})

test('batch center recognizes HYBRID: label, href, clone href and cloned Vids config', () => {
  assert.equal(center.batchKinds.HYBRID, 'Hybrid Batch (Flow + Google Vids)')
  const summary = { kind: 'HYBRID', id: 'b1', next_tab: 'images' }
  assert.equal(center.batchHref(summary), '/production/bulk/hybrid?plan=b1&tab=images')
  assert.equal(center.cloneHref(summary), '/production/bulk/hybrid?clone=b1')
  const cloned = center.cloneBatchDraft({ name: 'Gốc', review_mode: 'HYBRID', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'i', clip_prompts: ['a'], kol_enabled: false, video_model_key: null, vids_profile_id: 'prof_x', vids_model: 'OMNI_720P', vids_aspect_ratio: '16:9', vids_duration_sec: 10 })
  assert.equal(cloned.review_mode, 'HYBRID')
  assert.equal(cloned.vids_profile_id, 'prof_x')
  assert.equal(cloned.vids_model, 'OMNI_720P')
  assert.equal(cloned.vids_aspect_ratio, '16:9')
  assert.equal(cloned.vids_duration_sec, 10)
  assert.deepEqual(center.cloneBatchDraft({ name: 'A', review_mode: 'AUTO', orientation: 'HORIZONTAL', material: 'm', image_prompt: 'i', clip_prompts: ['a'], kol_enabled: false, video_model_key: null }), { name: 'A (bản sao)', flowkit_project_id: undefined, orientation: 'HORIZONTAL', material: 'm', image_prompt: 'i', clip_prompts: ['a'], kol_enabled: false, video_model_key: null })
})

test('delete preview treats a HYBRID batch as an input batch', () => {
  const preview = source('production/BatchDeletePreview.tsx')
  const occurrences = preview.split("batch.kind === 'AUTO' || batch.kind === 'PHASED' || batch.kind === 'HYBRID'").length - 1
  assert.ok(occurrences >= 2, 'both input-batch branches include HYBRID')
})

test('Tab 1 Vids section: single account select, model, duration; NO second aspect ratio select', () => {
  const section = source('production/HybridVidsSection.tsx')
  for (const copy of ['Tài khoản thực thi', 'Video Model', 'Omni 1080p', 'Omni 720p', '8 giây', '10 giây',
    'vidsAPI.profiles()', 'available === false', 'LAB không khả dụng', 'vids_profile_id', 'vids_model', 'vids_duration_sec',
    'vidsAspectRatio(draft.orientation)', 'dùng chung một lựa chọn'])
    assert.ok(section.includes(copy), copy)
  // Exactly one account select and NO aspect select: one common ratio lives in Thông tin chung.
  assert.equal(section.split('<select').length - 1, 3)
  assert.ok(!section.includes("onChange({ vids_aspect_ratio"), 'aspect is not user-editable here')
  assert.ok(!section.toLowerCase().includes('worker'))
})

test('Flow Video Model select is hidden for Hybrid, kept for Phased/Auto', () => {
  const page = source('production/AutoBatchPage.tsx')
  // `external` = Hybrid (Google Vids) or Flow x Muse: neither uses the Flow video model.
  assert.ok(page.includes('external = hybrid || muse'), 'external covers hybrid')
  assert.ok(page.includes('{!external && <VideoModelSelect'), 'Flow model hidden for hybrid')
  // The Vids section is the only Omni control; the persisted Flow model value is untouched.
  assert.ok(page.includes('<HybridVidsSection draft={draft} disabled={busy || readOnly}'))
})

test('Vids section renders right after Thông tin chung, before Ảnh sản phẩm; steps renumbered for Hybrid only', () => {
  const page = source('production/AutoBatchPage.tsx')
  const vids = page.indexOf('<HybridVidsSection')
  assert.ok(vids > page.indexOf('Thông tin chung</h2>'), 'after Thông tin chung')
  assert.ok(vids < page.indexOf('Ảnh sản phẩm (Ref A)'), 'before Ảnh sản phẩm')
  assert.equal(page.split('<HybridVidsSection').length - 1, 1, 'single render site')
  // Steps are renumbered for every engine section (Hybrid Vids or Flow x Muse): `external`.
  for (const copy of ["{external ? '3' : '2'}", "{external ? '4' : '3'}", "{external ? '5' : '4'}"])
    assert.ok(page.includes(copy), copy)
  const section = source('production/HybridVidsSection.tsx')
  assert.ok(section.includes('<span className="auto-batch-step">2</span> Google Vids'), 'Vids is step 2')
})

test('summary shows Vids engines for Hybrid and the Flow model line otherwise', () => {
  const { AutoBatchSummary } = require('../src/production/AutoBatchSummary.tsx')
  const { emptyDraft } = require('../src/production/autoBatchHelpers.ts')
  const e = require('react').createElement
  const html = el => require('react-dom/server').renderToStaticMarkup(el)
  const draft = { ...emptyDraft, review_mode: 'HYBRID', video_engine: 'GOOGLE_VIDS', vids_profile_id: 'prof_e1f9db5a', vids_model: 'OMNI_720P', vids_duration_sec: 10, orientation: 'VERTICAL' }
  const markup = html(e(AutoBatchSummary, { draft, plan: null, projects: [], pendingCount: 3, pendingKol: false, mode: 'HYBRID' }))
  for (const copy of ['Google Flow', 'Google Vids', 'prof_e1f9db5a', 'Omni 720p', 'Dọc · 9:16', '10 giây', '3', 'Tổng clip dự kiến'])
    assert.ok(markup.includes(copy), copy)
  assert.ok(!markup.includes('Veo 3.1'), 'no Flow model line for hybrid')
  // The missing-account hint appears only when no profile is chosen.
  assert.ok(!markup.includes('Tài khoản Google Vids'), 'chosen account is not flagged missing')
  const noProfile = html(e(AutoBatchSummary, { draft: { ...draft, vids_profile_id: null }, plan: null, projects: [], pendingCount: 3, pendingKol: false, mode: 'HYBRID' }))
  assert.ok(noProfile.includes('Tài khoản Google Vids'), 'missing-account hint')
  // AUTO/PHASED render unchanged without the mode prop (existing callers).
  const autoMarkup = html(e(AutoBatchSummary, { draft: { ...emptyDraft, clip_prompts: ['a', 'b'] }, plan: null, projects: [], pendingCount: 2, pendingKol: false }))
  assert.ok(autoMarkup.includes('Video model'))
  assert.ok(!autoMarkup.includes('Engine video'))
})

test('vids API reads the LAB list through the read-only agent proxy', () => {
  assert.ok(api.vidsAPI && typeof api.vidsAPI.profiles === 'function')
  assert.ok(api.vidsAPI.profiles.toString().includes('/api/production/vids/profiles'))
})

test('backend blocks every Hybrid video path while no Vids adapter exists', () => {
  const guard = 'Google Vids adapter chưa sẵn sàng'
  const phased = backend('db/production_phased.py')
  assert.ok(phased.includes("REVIEW_MODES = (\"AUTO\", \"PHASED\", \"HYBRID\")"))
  assert.ok(phased.includes("def is_review_mode(mode):"), 'image-stage helper')
  // continue-clips and the image-review video block refuse Hybrid explicitly.
  assert.ok(phased.includes("if batch['review_mode'] == 'HYBRID':"), 'continue_clips guard')
  assert.ok(phased.includes("if job.get('review_mode') == 'HYBRID':"), 'job-level guards')
  const video = backend('db/production_phased_video.py')
  assert.ok(video.includes(guard), 'video review guard message')
  const workflow = backend('db/production_workflow.py')
  // Flow x Muse extends the same image-first guard to the MUSE engine.
  assert.ok(workflow.includes("job.get('review_mode') in ('PHASED', 'HYBRID') or job.get('video_engine') in ('GOOGLE_VIDS', 'MUSE')"), 'run_job image-first guard')
  assert.ok(workflow.includes("job.get('video_engine') == 'GOOGLE_VIDS'"), 'reconcile backstop')
  const input = backend('db/production_input.py')
  assert.ok(input.includes('review_mode") == "HYBRID" and target != "IMAGE"'), 'execute guard')
  assert.ok(input.includes('The Google Vids engine requires a Hybrid batch.'), 'symmetric engine guard')
  assert.ok(input.includes('identity.pop("video_engine", None)'), 'fingerprint stability for FLOW')
  const retry = backend('db/production_auto_retry.py')
  assert.ok(retry.includes('in ("PHASED", "HYBRID") or job["execution_target"] != "IMAGE"'), 'image auto-retry covers Hybrid')
  assert.ok(retry.includes('if job["review_mode"] != "PHASED" or job["execution_target"] != "CLIPS"'), 'video auto-retry stays PHASED-only')
})

test('model layer: HYBRID literal and direct GOOGLE_VIDS job creation rejected', () => {
  const models = backend('models/production.py')
  assert.match(models, /ReviewMode = Literal\["AUTO", "PHASED", "HYBRID"\]/)
  // Flow x Muse adds the MUSE engine; GOOGLE_VIDS stays a valid literal.
  assert.match(models, /VideoEngine = Literal\["FLOW", "GOOGLE_VIDS", "MUSE"\]/)
  assert.ok(models.includes('MUSE jobs are created only by materializing a Flow x Muse batch.'))
  assert.match(models, /VidsModel = Literal\["OMNI_1080P", "OMNI_720P"\]/)
  assert.match(models, /VidsDuration = Literal\[8, 10\]/)
  assert.ok(models.includes('GOOGLE_VIDS jobs are created only by materializing a Hybrid batch.'))
})

test('Tab 3 Hybrid: vids generate/poll wiring with phased buttons untouched', () => {
  const page = source('production/PhasedVideoReview.tsx')
  for (const copy of ['Tạo clip bằng Google Vids', 'vidsAPI.generate(batchId, g.job_id, c.clip_id, prompt)', 'vidsAPI.select(batchId, g.job_id, c.clip_id, asset)', 'vidsAPI.continueBatch(batchId)', 'Tạo các clip còn thiếu',
    "['PENDING', 'SUBMITTED'].includes(c.vids.status)", 'vids/poll', "review_mode === 'HYBRID'",
    'Kết quả chưa rõ; không tự gửi lại', "const reviewRef = useRef<Review>({ groups: [] })"])
    assert.ok(page.includes(copy), copy)
  // Phased/Flow paths stay exactly as they were.
  for (const copy of ['>Tạo lại</Button>', 'Sửa prompt &amp; tạo lại', 'if (pending.current) return',
    "`${base}/finalize`, { method: 'POST' }"])
    assert.ok(page.includes(copy), copy)
  // Task 03A: Auto Retry video now covers the Vids lane too.
  assert.ok(!page.includes('{!hybridBatch && <AutoRetryControls'), 'auto retry no longer hidden for hybrid')
  assert.ok(page.includes('<AutoRetryControls batchId={batchId} scope="video"'), 'auto retry shown')
  const api = source('production/api.ts')
  assert.ok(api.includes('/vids/jobs/${jobId}/clips/${clipId}/generate'), 'generate endpoint')
  assert.ok(api.includes('/vids/poll'), 'poll endpoint')
})

test('Hybrid COMPLETED with a null ref_asset renders instead of crashing (04A.1)', () => {
  const page = source('production/AutoBatchPage.tsx')
  // The fixture job materialized items without a persisted input asset upload,
  // so ref_asset arrives null; both consumers must be null-safe.
  assert.ok(page.includes('item.ref_asset?.file_url'), 'render guard')
  assert.ok(page.includes('Ảnh gốc không có sẵn'), 'placeholder instead of a fabricated file_url')
  const refsLine = page.split('\n').find(line => line.includes('production-auto-refs'))
  assert.ok(refsLine, 'Ref A render path')
  assert.match(refsLine, /item\.ref_asset\?\.file_url \? <img src=\{item\.ref_asset\.file_url\} alt=/, 'guarded image render')
  assert.equal((refsLine.match(/item\.ref_asset\.file_url/g) || []).length, 1, 'only the guarded image render reads file_url')
  assert.ok(page.includes('i.ref_asset?.id ?? null'), 'fingerprint guard')
  assert.ok(!page.includes('i.ref_asset.id]'), 'no unguarded fingerprint access')
  // SSR smoke: the HYBRID page (same shape as the acceptance job) must render.
  const React = require('react')
  const { renderToStaticMarkup } = require('react-dom/server')
  const { MemoryRouter } = require('react-router-dom')
  const { AutoBatchPage } = require('../src/production/AutoBatchPage.tsx')
  const previousWindow = global.window
  const previousStorage = global.localStorage
  const values = new Map()
  global.localStorage = { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)), removeItem: key => values.delete(key) }
  global.window = {
    location: { search: '' },
    addEventListener() {}, removeEventListener() {},
    setInterval, clearInterval,
    confirm: () => false, prompt: () => null,
  }
  try {
    const markup = renderToStaticMarkup(React.createElement(MemoryRouter, null,
      React.createElement(AutoBatchPage, { mode: 'HYBRID', key: 'hybrid' })))
    assert.ok(markup.includes('Tạo nhiều video') && markup.includes('Google Vids'))
  } finally {
    if (previousWindow === undefined) delete global.window
    else global.window = previousWindow
    if (previousStorage === undefined) delete global.localStorage
    else global.localStorage = previousStorage
  }
})

test('Hybrid Final opens through the Task 03B admission with honest Tab-3 states', () => {
  const video = source('production/PhasedVideoReview.tsx')
  // The old "will open later" gate is gone; Final still goes through the one
  // shared, provider-aware /phased/finalize endpoint (no new pipeline).
  assert.ok(!video.includes('Ghép Final cho Hybrid sẽ mở ở giai đoạn sau'), 'stale hybrid final gate removed')
  assert.ok(video.includes("`${base}/finalize`, { method: 'POST' }"), 'shared finalize endpoint')
  // Admission is bulk, so Hybrid renders ONE action for eligible + FAILED jobs.
  assert.ok(video.includes('Ghép / thử lại Final cho'), 'one merged bulk Final button')
  assert.ok(!video.includes('Thử lại ghép Final cho '), 'no second button sharing the same action')
  assert.ok(!video.includes('hybridRetry > 0 &&'), 'retry branch folded into the bulk count')
  const { hybridFinalHint, hybridRetryCount, hybridFinalCount } = require('../src/production/PhasedVideoReview.tsx')
  assert.equal(hybridRetryCount([{ final_state: 'Ghép lỗi' }, { final_state: 'Sẵn sàng ghép' }]), 1)
  assert.equal(hybridRetryCount([{ final_state: 'Sẵn sàng ghép' }]), 0)
  assert.equal(hybridFinalCount([{ final_state: 'Sẵn sàng ghép' }, { final_state: 'Ghép lỗi' }, { final_state: 'Đang ghép' }, { final_state: 'Đã hoàn thành' }], 1), 2)
  assert.equal(hybridFinalCount([{ final_state: 'Ghép lỗi' }], 0), 1)
  assert.equal(hybridFinalCount([{ final_state: 'Đã hoàn thành' }], 0), 0)
  assert.match(hybridFinalHint([{ final_state: 'Chưa đủ clip' }]), /đủ clip Google Vids đã chọn/)
  assert.match(hybridFinalHint([{ final_state: 'Đang ghép' }]), /đang được ghép/)
  assert.match(hybridFinalHint([{ final_state: 'Ghép lỗi' }]), /thử lại/)
  assert.match(hybridFinalHint([{ final_state: 'Đã hoàn thành' }]), /Tất cả sản phẩm đã ghép/)
})

test('Hybrid renders one Final action whose count is eligible + failed, and one click sends one bulk POST', async () => {
  const filename = path.join(__dirname, '../src/production/PhasedVideoReview.tsx')
  const sourceText = ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  }}).outputText
  const groups = [
    { job_id: 'job-a', name: 'SP 01', position: 1, source_url: '', ready: true, review_mode: 'HYBRID', final_state: 'Sẵn sàng ghép', clips: [] },
    { job_id: 'job-b', name: 'SP 02', position: 2, source_url: '', ready: true, review_mode: 'HYBRID', final_state: 'Đang ghép', clips: [] },
    { job_id: 'job-c', name: 'SP 03', position: 3, source_url: '', ready: true, review_mode: 'HYBRID', final_state: 'Ghép lỗi', clips: [] },
    { job_id: 'job-d', name: 'SP 04', position: 4, source_url: '', ready: true, review_mode: 'HYBRID', final_state: 'Đã hoàn thành', clips: [] },
  ]
  const mod = { exports: {} }
  const localRequire = Module.createRequire(filename)
  let stateIndex = 0
  const hooks = {
    useState: initial => [stateIndex++ === 1 ? { groups, eligible_count: 1 } : initial, () => {}],
    useRef: current => ({ current }), useEffect: () => {},
  }
  new Function('require', 'module', 'exports', sourceText)(name => name === 'react' ? hooks : localRequire(name), mod, mod.exports)
  const tree = mod.exports.PhasedVideoReview({ batchId: 'B', orientation: 'VERTICAL', active: false })
  const text = node => Array.isArray(node) ? node.map(text).join('')
    : typeof node === 'string' || typeof node === 'number' ? String(node) : ''
  const buttons = []
  const visit = node => {
    if (Array.isArray(node)) return node.forEach(visit)
    if (!node || typeof node !== 'object') return
    if (node.props && typeof node.props.onClick === 'function' && text(node.props.children)) buttons.push(node)
    visit(node.props && node.props.children)
  }
  visit(tree)
  const finalButtons = buttons.filter(button => text(button.props.children).includes('Final cho'))
  assert.equal(finalButtons.length, 1, 'exactly one Final action is rendered')
  assert.equal(text(finalButtons[0].props.children), 'Ghép / thử lại Final cho 2 sản phẩm')
  assert.equal(finalButtons[0].props.disabled, false)
  const original = global.fetch
  const calls = []
  global.fetch = async (url, options = {}) => {
    calls.push({ url: String(url), options })
    return { ok: true, status: 200, json: async () => ({ groups: [], eligible_count: 0 }), text: async () => '{}' }
  }
  try {
    finalButtons[0].props.onClick()
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(calls.length, 1, 'one click submits exactly one bulk request')
    assert.ok(calls[0].url.endsWith('/api/production/input-batches/B/phased/finalize'))
    assert.equal(calls[0].options.method, 'POST')
  } finally { global.fetch = original }
})
