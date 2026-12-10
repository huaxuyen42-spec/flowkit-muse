/* Real frontend, disposable browser storage, every API/socket mocked. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')
const BASE = process.env.UI_TEST_URL || 'http://127.0.0.1:4177'
const PLAN = 'flowkit.production.autoBatch.plan.v1'
const PENDING = 'flowkit.production.batchCleanup.pending.v1.plan1'
const revision = 'a'.repeat(64)
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC0lEQVR42mP8/x8AAwMCAO+aXioAAAAASUVORK5CYII=', 'base64')

async function setup(t, { materialized = true, allowed = true, outcome = 'success', initialPending = false, query = true } = {}) {
  const browser = await chromium.launch({ channel: 'chrome', headless: true })
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } })
  const writes = [], errors = [], unexpected = []
  const clips = [{ id: 'c1', position: 1, prompt: 'Pan left', status: 'PENDING' }, { id: 'c2', position: 2, prompt: 'Push in', status: 'PENDING' }]
  const job = { id: 'j1', name: 'Lô thử - 01', status: 'DRAFT', clips, flowkit_project_id: 'p1', video_model_key: 'veo_3_1_i2v_lite', image_prompt: 'Studio' }
  const plan = { id: 'plan1', name: 'Lô thử', flowkit_project_id: 'p1', material: 'realistic', orientation: 'VERTICAL', image_prompt: 'Studio', clip_prompts: ['Pan left', 'Push in'], video_model_key: 'veo_3_1_i2v_lite', kol_enabled: false, kol_asset: null,
    items: [{ id: 'i1', position: 1, job_id: materialized ? 'j1' : null, original_filename: 'input.png', ref_asset: { id: 'a1', file_url: '/api/image' } }],
    materialized_at: materialized ? 'now' : null, updated_at: 'v1', jobs: materialized ? [job] : [],
    execution: materialized ? [{ job_id: 'j1', status: 'DRAFT', image_completed: false, clips_completed: 0, clips_expected: 2, final_completed: false }] : [],
    summary: { production_jobs_expected: 1, generated_images_expected: 1, generated_clips_expected: 2, final_videos_expected: 1 }, stage_summary: { images_completed: 0, clips_completed: 0, finals_completed: 0 } }
  let deleted = false, previewMode = 'normal', reads = 0
  await context.routeWebSocket('**/*', () => {})
  await context.route('**/*', async route => {
    const req = route.request(), u = new URL(req.url()), p = u.pathname, method = req.method()
    if (u.origin !== BASE) { unexpected.push(req.url()); return route.abort() }
    if (!p.startsWith('/api/') && p !== '/health' && p !== '/ws') return route.continue()
    if (method !== 'GET') writes.push({ path: p, method, query: u.searchParams.get('expected_revision') })
    const send = json => route.fulfill({ json })
    const absent = () => route.fulfill({ status: 404, json: { detail: { code: 'INPUT_BATCH_NOT_FOUND' } } })
    if (p === '/api/projects') return send([{ id: 'p1', name: 'Project', status: 'ACTIVE' }])
    if (p === '/api/materials') return send([{ id: 'realistic', name: 'Chân thực' }])
    if (p === '/api/production/presets') return send([])
    if (p === '/api/image') return route.fulfill({ contentType: 'image/png', body: png })
    if (p.endsWith('/plan1/deletion-preview')) {
      reads++
      if (previewMode === 'generic404') return route.fulfill({ status: 404, json: { detail: 'Not Found' } })
      if (deleted) return absent()
      return send({ batch_id: 'plan1', name: plan.name, state: materialized ? 'MATERIALIZED' : 'NOT_MATERIALIZED', can_delete: allowed,
        reason: allowed ? null : 'Lô có lịch sử thực thi hoặc UNKNOWN; không thể xóa.', revision,
        counts: { input_batches: 1, input_items: 1, input_assets: 1, jobs: materialized ? 1 : 0, clips: materialized ? 2 : 0, references: materialized ? 1 : 0 } })
    }
    if (p.endsWith('/plan1/draft-edit')) return send({ editable: true, reason: null, restriction: 'Giữ nguyên ảnh', revision: 'v1', batch: plan })
    if (p.endsWith('/plan1/materialization-status')) return send({ batch_id: plan.id, state: materialized ? 'MATERIALIZED' : 'NOT_MATERIALIZED', batch: plan })
    if (p === '/api/production/input-batches/plan1') {
      if (method === 'DELETE') {
        if (outcome === 'conflict') return route.fulfill({ status: 409, json: { detail: 'Lô đã thay đổi. Kiểm tra lại.' } })
        if (outcome === 'unknown') return route.abort()
        deleted = true
        if (outcome === 'lost') return route.abort()
        return route.fulfill({ status: 204 })
      }
      return deleted ? absent() : send(plan)
    }
    if (['/api/production/jobs', '/api/videos', '/api/production/input-batches'].includes(p)) return send([])
    if (p === '/api/production/batches/eligible') return send({ count: 0, job_ids: [] })
    if (p === '/api/production/jobs/summary') return send({ total: 0, statuses: {} })
    if (p === '/health' || p.endsWith('/status')) return send({ extension_connected: true, status: 'connected', workers: [] })
    unexpected.push(method + ' ' + p); return route.fulfill({ status: 404, json: {} })
  })
  const page = await context.newPage()
  page.on('pageerror', e => errors.push(e.message))
  page.on('dialog', d => d.accept())
  await page.goto(BASE + '/production/bulk/auto')
  await page.evaluate(({ PLAN, PENDING, initialPending }) => { localStorage.setItem(PLAN, 'plan1'); if (initialPending) localStorage.setItem(PENDING, 'pending') }, { PLAN, PENDING, initialPending })
  await page.goto(BASE + '/production/bulk/auto' + (query ? '?plan=plan1' : ''))
  await page.getByRole('button', { name: initialPending ? 'Kiểm tra kết quả xóa lô' : 'Xóa lô nháp', exact: true }).waitFor()
  t.after(() => { assert.deepEqual(errors, []); assert.deepEqual(unexpected, []); assert.ok(writes.every(w => w.method === 'DELETE' && w.path === '/api/production/input-batches/plan1'), 'No generation, materialization or unrelated mutation') })
  return { page, writes, reads: () => reads, setPreviewMode: mode => { previewMode = mode } }
}
const confirm = page => page.getByRole('button', { name: 'Xóa toàn bộ lô', exact: true })
async function open(page, pending = false) {
  await page.getByRole('button', { name: pending ? 'Kiểm tra kết quả xóa lô' : 'Xóa lô nháp', exact: true }).click()
  await page.getByRole('dialog').getByRole('heading', { name: 'Lô thử', exact: true }).waitFor()
}

test('cleanup: exact record preview, cancel and Escape never mutate; narrow dialog usable', async t => {
  const { page, writes } = await setup(t)
  await open(page)
  const dialog = page.getByRole('dialog')
  assert.match(await dialog.innerText(), /1 kế hoạch, 1 mục sản phẩm, 1 metadata ảnh đầu vào, 1 job, 2 cấu hình clip, 1 metadata ảnh mẫu/)
  assert.match(await dialog.innerText(), /không thể hoàn tác/)
  await dialog.getByRole('button', { name: 'Hủy', exact: true }).click()
  await dialog.waitFor({ state: 'hidden' })
  await page.setViewportSize({ width: 600, height: 720 })
  await open(page)
  const box = await dialog.boundingBox()
  assert.ok(box.x >= 0 && box.x + box.width <= 601)
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'hidden' })
  assert.deepEqual(writes, [])
})

for (const materialized of [true, false]) test(`cleanup: explicit confirmed DELETE once, materialized=${materialized}`, async t => {
  const { page, writes } = await setup(t, { materialized })
  await open(page)
  assert.match(await page.getByRole('dialog').innerText(), new RegExp('Job nháp liên kết: ' + (materialized ? 1 : 0)))
  await confirm(page).evaluate(el => { el.click(); el.click() })
  await page.waitForURL(BASE + '/production')
  assert.deepEqual(writes, [{ path: '/api/production/input-batches/plan1', method: 'DELETE', query: revision }])
  assert.equal(await page.evaluate(key => localStorage.getItem(key), PENDING), null)
  assert.equal(await page.evaluate(key => localStorage.getItem(key), PLAN), null)
})

test('cleanup: authoritative ineligible result blocks confirm with reason', async t => {
  const { page, writes } = await setup(t, { allowed: false })
  await open(page)
  assert.equal(await confirm(page).isDisabled(), true)
  assert.match(await page.getByRole('dialog').innerText(), /lịch sử thực thi hoặc UNKNOWN/)
  assert.deepEqual(writes, [])
})

test('cleanup: changed state conflict requires fresh preview, never auto-retries', async t => {
  const { page, writes, reads } = await setup(t, { outcome: 'conflict' })
  await open(page); await confirm(page).click()
  await page.getByText('Lô đã thay đổi. Kiểm tra lại.', { exact: true }).waitFor()
  assert.equal(await confirm(page).isDisabled(), true)
  assert.equal(await page.evaluate(key => localStorage.getItem(key), PENDING), null)
  await page.getByRole('button', { name: 'Làm mới điều kiện xóa' }).click()
  await page.getByRole('dialog').getByRole('heading', { name: 'Lô thử', exact: true }).waitFor()
  assert.equal(reads(), 2); assert.equal(writes.length, 1)
})

test('cleanup: lost successful response survives reload; typed absence reconciles with GET only', async t => {
  const { page, writes } = await setup(t, { outcome: 'lost', query: false })
  await open(page); await confirm(page).click()
  await page.getByText(/Chưa xác định được kết quả — chỉ kiểm tra/).waitFor()
  await page.reload()
  await page.getByRole('button', { name: 'Kiểm tra kết quả xóa lô' }).waitFor()
  assert.equal(await page.evaluate(key => localStorage.getItem(key), PLAN), 'plan1')
  await page.reload()
  await page.getByRole('button', { name: 'Kiểm tra kết quả xóa lô' }).click()
  await page.waitForURL(BASE + '/production')
  assert.equal(writes.length, 1)
  assert.equal(await page.evaluate(key => localStorage.getItem(key), PENDING), null)
})

test('cleanup: unknown existing batch stays locked after reload/read; generic 404 not success', async t => {
  const { page, writes, setPreviewMode } = await setup(t, { outcome: 'unknown' })
  await open(page); await confirm(page).click()
  await page.getByText(/Chưa xác định được kết quả — chỉ kiểm tra/).waitFor()
  await page.reload()
  await open(page, true)
  assert.equal(await confirm(page).isDisabled(), true)
  await page.getByRole('button', { name: 'Hủy', exact: true }).click()
  assert.equal(await page.getByRole('button', { name: 'Chỉnh sửa kế hoạch', exact: true }).isDisabled(), true)
  assert.equal(await page.getByRole('button', { name: 'Kiểm tra & chạy sản xuất', exact: true }).isDisabled(), true)
  setPreviewMode('generic404')
  await page.getByRole('button', { name: 'Kiểm tra kết quả xóa lô' }).click()
  await page.getByText('Chưa xác minh được trạng thái lô. Không gửi lại yêu cầu xóa.', { exact: true }).waitFor()
  assert.equal(await confirm(page).isDisabled(), true)
  assert.ok(await page.evaluate(key => localStorage.getItem(key), PENDING))
  assert.equal(writes.length, 1)
})
