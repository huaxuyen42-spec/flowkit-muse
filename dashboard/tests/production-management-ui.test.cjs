/* Real frontend, mocked API and sockets. No request reaches a backend or Google. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')
const path = require('node:path')
const fs = require('node:fs')
const origin = process.env.UI_TEST_URL || 'http://127.0.0.1:5173'
const completedAsset = { id: 'asset', status: 'COMPLETED', file_url: null, metadata: {} }
const makeJob = (id, name, status, extra = {}) => ({ id, name, status, current_stage: status, created_at: '2026-10-10T08:00:00Z', flowkit_project_id: 'project', image_prompt: 'Sản phẩm', material: 'realistic', orientation: 'VERTICAL', references: [], generated_image: null, final_video: null, error: null, clips: [{ id: id + '-clip', position: 1, status: 'PENDING', prompt: 'Move' }], ...extra })
const jobs = [
  makeJob('draft', 'Bình gốm mùa thu', 'DRAFT'),
  makeJob('running', 'Túi vải đang sản xuất', 'GENERATING_CLIPS', { generated_image: completedAsset }),
  makeJob('completed', 'Đèn bàn đã hoàn tất', 'COMPLETED', { generated_image: completedAsset, clips: [{ status: 'COMPLETED' }], final_video: completedAsset }),
  makeJob('failed', 'Bộ ly cần kiểm tra', 'FAILED', { current_stage: 'FINALIZING', error: 'local download failed', clips: [{ status: 'COMPLETED' }] }),
  makeJob('waiting', 'Đồng hồ chờ kết nối', 'WAITING_CONNECTION'),
  makeJob('unnamed', '', 'DRAFT', { created_at: '', clips: [] }),
]
const batches = [{ id: 'autumn', name: 'Bộ sưu tập mùa thu', items: [{ job_id: 'draft' }, { job_id: 'completed' }] }]
async function setup(t, options = {}) {
  const browser = await chromium.launch({ channel: 'chrome', headless: true, ignoreDefaultArgs: options.scrollbars ? ['--hide-scrollbars'] : [] })
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1600, height: 1100 }, serviceWorkers: 'block' })
  const writes = [], errors = [], external = [], reads = []
  let fail = !!options.fail, release, releasePost
  let eligible = ['draft', 'failed', 'waiting', 'unnamed']
  let eligibilityFailure = false
  const postGate = options.post === 'pending' ? new Promise(resolve => { releasePost = resolve }) : Promise.resolve()
  t.after(() => releasePost?.())
  const gate = options.hold ? new Promise(resolve => { release = resolve }) : Promise.resolve()
  t.after(() => release?.())
  await context.routeWebSocket('**/*', () => {})
  await context.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname
    if (url.origin !== origin) { external.push(request.url()); return route.abort() }
    if (!p.startsWith('/api/') && p !== '/health' && p !== '/ws') return route.continue()
    if (request.method() !== 'GET') {
      writes.push({ path: p, method: request.method(), body: request.postDataJSON() })
      await postGate
      if (options.post === 'unknown') return route.abort()
      if (['409', '422', '408', '503'].includes(options.post)) return route.fulfill({ status: Number(options.post), json: { detail: 'test rejection' } })
      if (options.post === 'incomplete') return route.fulfill({ json: { id: 'execution' } })
      const body = request.postDataJSON(), ids = body.run_all ? eligible : body.job_ids
      return route.fulfill({ json: { id: 'execution', source: body.run_all ? 'ALL' : 'SELECTED', items: ids.map(job_id => ({ job_id })), completed_items: 0, total_items: ids.length, status: 'QUEUED' } })
    }
    reads.push(p)
    const send = json => route.fulfill({ json })
    if (p === '/api/production/jobs') {
      await gate
      if (fail) return route.fulfill({ status: 503, json: { detail: 'test offline' } })
      let rows = options.jobs || jobs
      const search = (url.searchParams.get('search') || '').toLowerCase(), status = url.searchParams.get('status')
      rows = rows.filter(j => (!search || j.name.toLowerCase().includes(search)) && (!status || (status === 'RUNNING' ? ['PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'FINALIZING', 'WAITING_CONNECTION'].includes(j.status) : status === 'ARCHIVED' ? !!j.archived_at : j.status === status)))
      return send(rows)
    }
    if (p === '/api/production/input-batches') return options.batchFail ? route.fulfill({ status: 503, json: {} }) : send(batches)
    if (p === '/api/production/batches/eligible') return eligibilityFailure ? route.fulfill({ status: 503, json: {} }) : send({ count: eligible.length, job_ids: eligible })
    if (p === '/api/projects') return send([{ id: 'project', name: 'Studio thử nghiệm', status: 'ACTIVE' }])
    if (p === '/api/production/batches/execution') return send({ id: 'execution', items: [], completed_items: 0, total_items: 1, status: 'QUEUED' })
    if (p.match(/^\/api\/production\/jobs\/[^/]+$/)) return send(jobs.find(j => p.endsWith('/' + j.id)) || jobs[0])
    if (p.endsWith('/delivery')) return send({ eligible: false, delivery: null })
    if (p.includes('health') || p.endsWith('/status')) return send({ extension_connected: true, ws: { flow_url_supported: true }, workers: [], status: 'connected' })
    return send([])
  })
  const page = await context.newPage()
  page.on('pageerror', e => errors.push(e.message))
  await page.goto(origin + '/production')
  await page.getByRole('heading', { name: 'Sản xuất video', exact: true }).waitFor()
  const ready = async (n = 6) => { await page.waitForFunction(n => document.querySelectorAll('.management-job').length === n, n) }
  if (!options.hold && !options.fail) await ready((options.jobs || jobs).length)
  t.after(() => { assert.deepEqual(external, []); assert.deepEqual(errors, []) })
  return { page, writes, reads, ready, release, recover: () => { fail = false }, releasePost, setEligible: ids => { eligible = ids }, failEligibility: () => { eligibilityFailure = true } }
}
const names = page => page.locator('.management-job h2').allTextContents()

test('overview counts reflect authoritative statuses, not completed clip counts; missing metadata', async t => {
  const { page, writes } = await setup(t)
  assert.deepEqual(await page.locator('.management-metrics strong').allTextContents(), ['6', '2', '2', '1', '1'])
  assert.match(await page.locator('.management-scope').innerText(), /không phải tổng toàn bộ/)
  for (const status of ['DRAFT', 'GENERATING_CLIPS', 'COMPLETED', 'FAILED', 'WAITING_CONNECTION']) assert.ok(await page.locator(`.management-status[data-status="${status}"]`).count())
  const failed = page.locator('.management-job').filter({ hasText: 'Bộ ly' })
  assert.match(await failed.innerText(), /1\/1 hoàn tất/)
  assert.match(await failed.locator('.management-status').innerText(), /Lỗi/)
  assert.match(await failed.innerText(), /Chưa có/)
  assert.match(await page.locator('.management-job').last().innerText(), /Video chưa đặt tên.*Chưa có thông tin lô/s)
  assert.match(await page.locator('.management-job').last().innerText(), /Chưa ghi nhận/)
  assert.deepEqual(writes, [])
})

test('search/status filters, refresh and view switches never submit requests', async t => {
  const { page, writes, ready } = await setup(t)
  await page.getByLabel('Tìm video', { exact: true }).fill('Bình gốm')
  await ready(1); assert.deepEqual(await names(page), ['Bình gốm mùa thu'])
  await page.getByLabel('Tìm video', { exact: true }).fill('')
  await page.getByLabel('Trạng thái', { exact: true }).selectOption('RUNNING')
  await ready(2); assert.ok((await names(page)).includes('Đồng hồ chờ kết nối'))
  await page.getByLabel('Trạng thái', { exact: true }).selectOption('FAILED')
  await ready(1); assert.deepEqual(await names(page), ['Bộ ly cần kiểm tra'])
  await page.getByRole('button', { name: 'Làm mới', exact: true }).click()
  await page.getByRole('button', { name: 'Thẻ', exact: true }).click()
  await page.getByRole('button', { name: 'Danh sách', exact: true }).click()
  assert.deepEqual(writes, [])
})

test('batch links are explicit; filtering matches item job IDs and preserves selection', async t => {
  const { page, ready, writes } = await setup(t)
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  await page.getByLabel('Lô Auto Batch', { exact: true }).selectOption('autumn')
  await ready(2)
  assert.deepEqual(await names(page), ['Bình gốm mùa thu', 'Đèn bàn đã hoàn tất'])
  assert.equal(await page.getByRole('link', { name: 'Mở lô Bộ sưu tập mùa thu →' }).getAttribute('href'), '/production/bulk/auto?plan=autumn')
  assert.equal(await page.getByRole('link', { name: 'Lô: Bộ sưu tập mùa thu' }).first().getAttribute('href'), '/production/bulk/auto?plan=autumn')
  await page.getByRole('button', { name: 'Thẻ', exact: true }).click()
  assert.equal(await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).isChecked(), true)
  assert.equal(await page.getByLabel('Lô Auto Batch', { exact: true }).inputValue(), 'autumn')
  await page.getByRole('button', { name: 'Danh sách', exact: true }).click()
  assert.equal(await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).isChecked(), true)
  assert.deepEqual(writes, [])
})

test('card view preference survives reload; job detail navigation uses existing route', async t => {
  const { page, writes } = await setup(t)
  await page.getByRole('button', { name: 'Thẻ', exact: true }).click()
  await page.reload()
  await page.locator('.management-cards .management-job').first().waitFor()
  await page.getByRole('link', { name: 'Mở Bình gốm mùa thu', exact: true }).click()
  await page.waitForURL('**/production/draft')
  assert.deepEqual(writes, [])
})

test('loading and empty results are distinct; errors recover by read-only refresh', async t => {
  const { page, release, ready, writes } = await setup(t, { hold: true })
  await page.getByText('Đang tải video…', { exact: true }).waitFor()
  assert.equal(await page.getByText('Chưa có video trong danh sách').count(), 0)
  release(); await ready()
  await page.getByLabel('Tìm video', { exact: true }).fill('No matching job')
  await page.getByRole('heading', { name: 'Không có video khớp bộ lọc' }).waitFor()
  assert.deepEqual(writes, [])
})

test('agent error is explicit, with no false empty state, refresh restores results', async t => {
  const { page, recover, ready, writes } = await setup(t, { fail: true })
  await page.getByRole('alert').filter({ hasText: 'Chưa đọc được danh sách' }).waitFor()
  assert.equal(await page.getByText('Chưa có video trong danh sách').count(), 0)
  recover(); await page.getByRole('button', { name: 'Làm mới', exact: true }).click(); await ready()
  assert.deepEqual(writes, [])
})

test('empty dataset and unavailable batch metadata do not invent ownership', async t => {
  const { page, writes } = await setup(t, { jobs: [], batchFail: true })
  await page.getByRole('heading', { name: 'Chưa có video trong danh sách' }).waitFor()
  await page.getByText('Chưa đọc được thông tin lô. Bấm Làm mới để thử lại.').waitFor()
  assert.deepEqual(await page.locator('.management-metrics strong').allTextContents(), ['0', '0', '0', '0', '0'])
  assert.deepEqual(writes, [])
})

test('bulk selected execution keeps confirm, exact IDs and original API contract', async t => {
  const { page, writes } = await setup(t)
  assert.equal(await page.getByLabel('Chọn Đèn bàn đã hoàn tất', { exact: true }).isDisabled(), true)
  await page.getByRole('button', { name: 'Chọn tất cả đang hiển thị', exact: true }).click()
  assert.equal(await page.locator('.management-job input:checked').count(), 4)
  await page.getByRole('button', { name: 'Bỏ chọn', exact: true }).click()
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  await page.getByRole('button', { name: 'Hủy', exact: true }).click()
  assert.deepEqual(writes, [])
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  await page.getByRole('button', { name: 'Xác nhận chạy 1 job', exact: true }).click()
  await page.waitForURL('**/production/batches/execution')
  assert.equal(writes.length, 1); assert.equal(writes[0].path, '/api/production/batches')
  assert.deepEqual(writes[0].body.job_ids, ['draft']); assert.equal(writes[0].body.run_all, false)
  assert.match(writes[0].body.idempotency_key, /^[0-9a-f-]{36}$/)
})

test('Run all remains global and confirmed even under a local batch filter', async t => {
  const { page, writes, ready } = await setup(t)
  await page.getByLabel('Lô Auto Batch', { exact: true }).selectOption('autumn'); await ready(2)
  await page.locator('.management-advanced summary').click()
  await page.getByRole('button', { name: 'Chạy tất cả', exact: true }).click()
  const dialog = page.getByRole('dialog')
  assert.match(await dialog.innerText(), /không giới hạn bởi bộ lọc/)
  assert.match(await dialog.innerText(), /số lượng có thể thay đổi/)
  assert.deepEqual(await dialog.locator('dd').allTextContents(), ['4', '4', '0', '3'])
  await page.getByRole('button', { name: 'Xác nhận chạy tất cả job đủ điều kiện', exact: true }).click()
  await page.waitForURL('**/production/batches/execution')
  assert.equal(writes.length, 1); assert.equal(writes[0].body.run_all, true); assert.deepEqual(writes[0].body.job_ids, [])
})

test('desktop/narrow layouts handle long names without nested scrollers; screenshots', async t => {
  const longName = 'Sản phẩm thủ công ' + 'rất-dài-'.repeat(30)
  const { page, writes } = await setup(t, { jobs: [...jobs, makeJob('long', longName, 'DRAFT')] })
  const output = process.env.UI_SCREENSHOT_DIR
  if (output) fs.mkdirSync(output, { recursive: true })
  const shot = async name => { if (output) await page.screenshot({ path: path.join(output, name + '.png'), fullPage: false }) }
  await shot('overview-list')
  await page.locator('.management-job').first().scrollIntoViewIfNeeded()
  await shot('compact-list')
  await page.locator('main').evaluate(e => { e.scrollTop = 0 })
  const listHeight = (await page.locator('.management-job').first().boundingBox()).height
  await page.getByRole('button', { name: 'Thẻ', exact: true }).click()
  assert.ok((await page.locator('.management-job').first().boundingBox()).height > listHeight)
  await shot('cards')
  for (const width of [1100, 768, 390]) {
    await page.setViewportSize({ width, height: 900 })
    for (const name of ['Danh sách', 'Thẻ']) {
      await page.getByRole('button', { name, exact: true }).click()
      const overflow = await page.locator('.production-management').evaluate(root => {
        const bad = [root, ...root.querySelectorAll('*')].filter(e => e.scrollWidth > e.clientWidth + 2 && e.clientWidth > 0 && getComputedStyle(e).position !== 'absolute')
        const scrolls = [...root.querySelectorAll('*')].filter(e => /(auto|scroll)/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight + 2)
        return { wide: bad.map(e => e.className), scrolls: scrolls.map(e => e.className), documentOverflow: document.documentElement.scrollWidth > innerWidth + 2 }
      })
      assert.deepEqual(overflow, { wide: [], scrolls: [], documentOverflow: false }, `${width} ${name}`)
    }
  }
  await page.getByRole('button', { name: 'Danh sách', exact: true }).click()
  await page.setViewportSize({ width: 768, height: 900 })
  await page.locator('main').evaluate(e => { e.scrollTop = 0 })
  await shot('narrow-overview')
  await page.locator('.management-job').first().scrollIntoViewIfNeeded()
  await shot('narrow-list')
  assert.deepEqual(writes, [])
})


test('UI-03B: no auto-selection; hidden selections and projects explicitly disclosed, keyboard cancel restores focus', async t => {
  const { page, writes, ready } = await setup(t)
  assert.equal(await page.locator('.management-job input:checked').count(), 0)
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  await page.getByLabel('Chọn Bộ ly cần kiểm tra', { exact: true }).check()
  await page.getByLabel('Chọn Bộ ly cần kiểm tra', { exact: true }).uncheck()
  await page.getByLabel('Chọn Bộ ly cần kiểm tra', { exact: true }).check()
  await page.getByLabel('Trạng thái', { exact: true }).selectOption('DRAFT'); await ready(2)
  assert.match(await page.locator('.management-selection').innerText(), /Đã chọn 2 · 1 đang ẩn/)
  assert.match(await page.locator('.management-selection-info').innerText(), /2 đủ điều kiện · 0 không đủ điều kiện/)
  await page.getByRole('button', { name: 'Thẻ', exact: true }).click()
  const trigger = page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true })
  await trigger.click()
  const dialog = page.getByRole('dialog')
  await dialog.waitFor()
  assert.deepEqual(await dialog.locator('dd').allTextContents(), ['2', '2', '0', '1'])
  assert.match(await dialog.innerText(), /Bộ ly cần kiểm tra/)
  assert.match(await dialog.innerText(), /Studio thử nghiệm · Ngoài bộ lọc/)
  assert.match(await dialog.innerText(), /credits Google Flow/)
  await page.keyboard.press('Tab')
  assert.equal(await dialog.evaluate(e => e.contains(document.activeElement)), true)
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'hidden' })
  await page.waitForFunction(() => document.activeElement?.textContent === 'Chạy các job đã chọn')
  assert.equal(await trigger.evaluate(e => e === document.activeElement), true)
  assert.deepEqual(writes, [])
})

test('UI-03B: eligibility changes retain selection, disable confirmation, never silently skip', async t => {
  const { page, writes, setEligible } = await setup(t)
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  setEligible(['failed', 'waiting', 'unnamed'])
  await page.getByRole('button', { name: 'Làm mới', exact: true }).click()
  await page.waitForFunction(() => document.querySelector('.management-selection-info').textContent.includes('Trong lựa chọn: 0 đủ điều kiện · 1 không đủ điều kiện'))
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  assert.equal(await page.getByRole('button', { name: 'Xác nhận chạy 1 job', exact: true }).isDisabled(), true)
  assert.match(await page.getByRole('dialog').innerText(), /Không tự bỏ qua job/)
  await page.getByRole('button', { name: 'Hủy', exact: true }).click()
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).uncheck()
  assert.equal(await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).isDisabled(), true)
  assert.deepEqual(writes, [])
})

test('UI-03B: scope changed after review requires review again before any POST', async t => {
  const { page, writes, setEligible } = await setup(t)
  await page.locator('.management-advanced summary').click()
  await page.getByRole('button', { name: 'Chạy tất cả', exact: true }).click()
  await page.getByRole('dialog').waitFor()
  setEligible(['draft'])
  await page.getByRole('button', { name: 'Xác nhận chạy tất cả job đủ điều kiện', exact: true }).click()
  await page.getByRole('dialog').getByRole('alert').waitFor()
  assert.deepEqual(writes, [])
  assert.deepEqual(await page.getByRole('dialog').locator('dd').allTextContents(), ['1', '1', '0', '0'])
  assert.deepEqual(await page.getByRole('dialog').locator('li strong').allTextContents(), ['Bình gốm mùa thu'])
  await page.getByRole('button', { name: 'Hủy', exact: true }).click()
})

test('UI-03B: pending repeated confirm clicks yield one request; Esc cannot dismiss pending', async t => {
  const { page, writes, releasePost } = await setup(t, { post: 'pending' })
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  await page.getByRole('button', { name: 'Xác nhận chạy 1 job', exact: true }).evaluate(e => { e.click(); e.click(); e.click() })
  await page.waitForFunction(() => localStorage.getItem('flowkit.production.bulk.pending.v1') !== null)
  assert.equal(await page.getByRole('button', { name: 'Đang kiểm tra / gửi…' }).isDisabled(), true)
  await page.keyboard.press('Escape'); assert.equal(await page.getByRole('dialog').isVisible(), true)
  releasePost(); await page.waitForURL('**/production/batches/execution')
  assert.equal(writes.length, 1)
  assert.equal(await page.evaluate(() => localStorage.getItem('flowkit.production.bulk.pending.v1')), null)
})

for (const post of ['unknown', '408', '503', 'incomplete']) test(`UI-03B: ${post} response stays locked across refresh/reload without retry`, async t => {
  const { page, writes } = await setup(t, { post })
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  await page.getByRole('button', { name: 'Xác nhận chạy 1 job', exact: true }).click()
  await page.getByText('Chưa xác định được kết quả — cần kiểm tra', { exact: true }).waitFor()
  await page.getByRole('button', { name: 'Làm mới trạng thái (chỉ đọc)', exact: true }).click()
  assert.equal(await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).isDisabled(), true)
  await page.reload()
  await page.getByText('Chưa xác định được kết quả — cần kiểm tra', { exact: true }).waitFor()
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  assert.equal(await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).isDisabled(), true)
  await page.locator('.management-advanced summary').click()
  assert.equal(await page.getByRole('button', { name: 'Chạy tất cả', exact: true }).isDisabled(), true)
  assert.equal(writes.length, 1)
})

for (const post of ['409', '422']) test(`UI-03B: confirmed ${post} rejection is distinct from unknown and does not auto-resend`, async t => {
  const { page, writes } = await setup(t, { post })
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  await page.getByRole('button', { name: 'Xác nhận chạy 1 job', exact: true }).click()
  await page.getByRole('alert').filter({ hasText: `HTTP ${post}` }).waitFor()
  assert.equal(await page.evaluate(() => localStorage.getItem('flowkit.production.bulk.pending.v1')), null)
  assert.equal(writes.length, 1)
})

test('UI-03B: missing authoritative eligibility blocks review; no misleading zero count', async t => {
  const { page, writes, failEligibility } = await setup(t)
  await page.getByLabel('Chọn Bình gốm mùa thu', { exact: true }).check()
  failEligibility()
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  await page.getByRole('alert').filter({ hasText: 'Chưa xác định được phạm vi' }).waitFor()
  assert.equal(await page.getByRole('dialog').count(), 0)
  await page.getByRole('button', { name: 'Làm mới', exact: true }).click()
  await page.getByText('Chưa xác minh được điều kiện chạy; bấm Làm mới.', { exact: false }).waitFor()
  assert.equal(await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).isDisabled(), true)
  assert.deepEqual(writes, [])
})


test('UI-03B: confirmation screenshots, large-set summary and single dialog scroller', async t => {
  const extra = Array.from({ length: 14 }, (_, i) => makeJob('extra' + i, 'Sản phẩm ' + i, 'DRAFT'))
  const { page, writes, setEligible } = await setup(t, { jobs: [...jobs, ...extra] })
  const ids = ['draft', 'failed', 'waiting', 'unnamed', ...extra.map(j => j.id)]
  setEligible(ids)
  await page.getByRole('button', { name: 'Làm mới', exact: true }).click()
  await page.waitForFunction(() => document.querySelectorAll('.management-job input:not(:disabled)').length === 18)
  await page.getByRole('button', { name: 'Chọn tất cả đang hiển thị', exact: true }).click()
  const output = process.env.UI_SCREENSHOT_DIR
  if (output) fs.mkdirSync(output, { recursive: true })
  const shot = async name => { if (output) await page.screenshot({ path: path.join(output, name + '.png') }) }
  await shot('multiple-selected')
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  const dialog = page.getByRole('dialog'); await dialog.waitFor()
  assert.match(await dialog.innerText(), /Còn 8 job/)
  await shot('selected-confirmation')
  for (const width of [1600, 390]) {
    await page.setViewportSize({ width, height: 800 })
    assert.equal(await dialog.evaluate(e => e.scrollWidth <= e.clientWidth + 1), true)
    assert.equal(await dialog.evaluate(e => [e, ...e.querySelectorAll('*')].filter(n => /(auto|scroll)/.test(getComputedStyle(n).overflowY) && n.scrollHeight > n.clientHeight + 2).length), 1)
    const box = await dialog.boundingBox(); assert.ok(box.y >= 0 && box.y + box.height <= 801, JSON.stringify({width,box,css: await dialog.evaluate(e => ({max:getComputedStyle(e).maxHeight,top:getComputedStyle(e).top,transform:getComputedStyle(e).transform}))}))
  }
  await page.getByRole('button', { name: 'Hủy', exact: true }).click()
  await page.setViewportSize({ width: 1600, height: 1100 })
  await page.locator('.management-advanced summary').click()
  await page.getByRole('button', { name: 'Chạy tất cả', exact: true }).click()
  await dialog.waitFor(); await shot('run-all-confirmation')
  await page.getByRole('button', { name: 'Hủy', exact: true }).click()
  assert.deepEqual(writes, [])
})


test('UI-03B: select all visible replaces hidden selection without selecting database-wide jobs', async t => {
  const { page, ready, writes } = await setup(t)
  await page.getByLabel('Chọn Bộ ly cần kiểm tra', { exact: true }).check()
  await page.getByLabel('Trạng thái', { exact: true }).selectOption('DRAFT'); await ready(2)
  await page.getByRole('button', { name: 'Chọn tất cả đang hiển thị', exact: true }).click()
  assert.equal(await page.locator('.management-job input:checked').count(), 2)
  assert.match(await page.locator('.management-selection').innerText(), /Đã chọn 2 · 0 đang ẩn/)
  await page.getByRole('button', { name: 'Chạy các job đã chọn', exact: true }).click()
  await page.getByRole('dialog').waitFor()
  assert.deepEqual(await page.getByRole('dialog').locator('li strong').allTextContents(), ['Bình gốm mùa thu', 'Video chưa đặt tên'])
  await page.getByRole('button', { name: 'Hủy', exact: true }).click()
  assert.deepEqual(writes, [])
})

for (const width of [1500, 800, 390]) test(`UI-05A: only main scrolls in List/Card at ${width}px; final job reachable and shell fixed`, async t => {
  const manyJobs = Array.from({ length: 60 }, (_, i) => makeJob(`scroll-${i}`, `Video kiểm tra ${i + 1}`, 'DRAFT'))
  const { page, writes } = await setup(t, { jobs: manyJobs, scrollbars: true })
  await page.setViewportSize({ width, height: 900 })
  for (const view of ['Danh sách', 'Thẻ']) {
    await page.getByRole('button', { name: view, exact: true }).click()
    const main = page.locator('main')
    await main.evaluate(el => { el.scrollTop = 0 })
    const layout = await page.evaluate(() => ({
      documentHeight: document.documentElement.scrollHeight,
      viewport: innerHeight,
      horizontal: document.documentElement.scrollWidth > innerWidth + 1,
      scrollers: [...document.querySelectorAll('*')].filter(el => /(auto|scroll)/.test(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight + 2).map(el => el.tagName),
      leakedLabels: [...document.querySelectorAll('.management-job .sr-only')].filter(el => el.offsetParent === document.body).length,
    }))
    assert.equal(layout.documentHeight, layout.viewport, JSON.stringify(layout))
    assert.equal(layout.horizontal, false)
    assert.deepEqual(layout.scrollers, ['MAIN'])
    assert.equal(layout.leakedLabels, 0)
    assert.equal(await main.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true)
    const header = await page.locator('main').locator('..').locator(':scope > header').boundingBox()
    const sidebar = await page.locator('aside').boundingBox()
    const box = await main.boundingBox()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.wheel(0, 650)
    await page.waitForFunction(() => document.querySelector('main').scrollTop > 0)
    assert.equal(await page.evaluate(() => window.scrollY), 0)
    // Exercise the actual main scrollbar thumb, not only programmatic scrolling.
    await main.evaluate(el => { el.scrollTop = 0 })
    await page.mouse.move(box.x + box.width - 3, box.y + 8)
    await page.mouse.down()
    await page.mouse.move(box.x + box.width - 3, box.y + box.height - 3, { steps: 15 })
    await page.mouse.up()
    await page.waitForFunction(() => {
      const el = document.querySelector('main')
      return el.scrollTop >= el.scrollHeight - el.clientHeight - 2
    })
    const last = await page.locator('.management-job').last().boundingBox()
    assert.ok(last.y + last.height <= box.y + box.height + 1)
    assert.ok(last.y + last.height > box.y)
    assert.deepEqual(await page.locator('main').locator('..').locator(':scope > header').boundingBox(), header)
    assert.deepEqual(await page.locator('aside').boundingBox(), sidebar)
    assert.equal(await page.evaluate(() => window.scrollY), 0)
    if (width === 1500) {
      const output = path.resolve(__dirname, '../../output/ui-05a')
      fs.mkdirSync(output, { recursive: true })
      await page.screenshot({ path: path.join(output, view === 'Thẻ' ? 'production-cards-bottom.png' : 'production-list-bottom.png') })
      await main.evaluate(el => { el.scrollTop = 0 })
      await page.screenshot({ path: path.join(output, view === 'Thẻ' ? 'production-cards.png' : 'production-list.png') })
    }
    await main.evaluate(el => { el.scrollTop = 0 })
  }
  assert.deepEqual(writes, [])
})
