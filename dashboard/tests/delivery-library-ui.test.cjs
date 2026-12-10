/* Real Delivery Library UI; all API and socket traffic is intercepted. */
const { test, before, after } = require('node:test')
const { spawn } = require('node:child_process')
const path = require('node:path')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')
const origin = process.env.UI_TEST_URL || 'http://127.0.0.1:4174'
let server
before(async () => {
  if (process.env.UI_TEST_URL) return
  server = spawn(process.execPath, [path.resolve(__dirname, '../node_modules/vite/bin/vite.js'), 'preview', '--host', '127.0.0.1', '--port', '4174', '--strictPort'], { cwd: path.resolve(__dirname, '..'), stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true })
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Preview server did not start')), 15000)
    server.once('error', error => { clearTimeout(timer); reject(error) })
    server.once('exit', code => { clearTimeout(timer); reject(new Error(`Preview server exited: ${code}`)) })
    server.stdout.on('data', data => { if (data.toString().includes('127.0.0.1:4174')) { clearTimeout(timer); resolve() } })
  })
})
after(() => server?.kill())
const statuses = ['IN_REVIEW', 'APPROVED', 'REJECTED', 'PUBLISHED', 'ARCHIVED']
const delivery = {
  id: 'delivery-test', job_id: 'job-test', final_asset_id: 'asset-test',
  final_sha256: 'a'.repeat(64), final_size_bytes: 1024, final_duration: 8,
  final_width: 720, final_height: 1280, final_fps: 24, audio_present: false,
  orientation: 'VERTICAL', material: 'realistic', flowkit_project_id: 'project-test',
  preset_id: null, preset_name_at_creation: null, clip_count: 1,
  title: 'Delivery fixture video', description: null, tags: [], channel: null,
  language: null, scheduled_for: null, published_url: null, status: 'IN_REVIEW',
  review_note: null, notes: null, previous_status: null,
  job_created_at: '2026-10-01T00:00:00Z', created_at: '2026-10-01T00:00:00Z',
  updated_at: '2026-10-01T00:00:00Z', reviewed_at: null, published_at: null,
  archived_at: null, format_hint: 'SHORT', file_url: '/api/production/assets/asset-test/file',
}
async function setup(t, { items = [], fail = false, hold = false } = {}) {
  const browser = await chromium.launch({ channel: 'chrome', headless: true })
  t.after(() => browser.close())
  const context = await browser.newContext({ serviceWorkers: 'block' })
  const writes = [], external = [], errors = [], reads = []
  let release
  const gate = hold ? new Promise(resolve => { release = resolve }) : Promise.resolve()
  t.after(() => release?.())
  await context.routeWebSocket('**/*', () => {})
  await context.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname
    if (url.origin !== origin) { external.push(url.origin); return route.abort() }
    if (!p.startsWith('/api/') && p !== '/health' && p !== '/ws') return route.continue()
    if (request.method() !== 'GET') { writes.push(p); return route.abort() }
    reads.push(p)
    if (p === '/api/production/deliveries' || p === '/api/production/deliveries/summary') {
      await gate
      if (fail) return route.fulfill({ status: 503, json: { detail: 'Fixture unavailable' } })
      const counts = Object.fromEntries(statuses.map(s => [s, items.filter(i => i.status === s).length]))
      return route.fulfill({ json: p.endsWith('/summary')
        ? { total: items.length, total_bytes: items.length * 1024, by_status: Object.fromEntries(statuses.map(s => [s, { count: counts[s], bytes: counts[s] * 1024 }])) }
        : { total: items.length, limit: 50, offset: 0, items, by_status: counts } })
    }
    if (p.includes('health') || p.endsWith('/status')) return route.fulfill({ json: { extension_connected: true, ws: { flow_url_supported: true }, workers: [] } })
    return route.fulfill({ json: [] })
  })
  const page = await context.newPage()
  page.on('pageerror', error => errors.push(error.message))
  await page.goto(origin + '/production/deliveries')
  await page.getByRole('heading', { name: 'Thư viện giao hàng', exact: true }).waitFor()
  t.after(() => {
    assert.deepEqual(writes, [])
    assert.deepEqual(external, [])
    assert.deepEqual(errors, [])
    assert.ok(reads.includes('/api/production/deliveries'))
    assert.ok(reads.includes('/api/production/deliveries/summary'))
  })
  return { page, release }
}
test('loading becomes a valid empty library, without a false 404', async t => {
  const { page, release } = await setup(t, { hold: true })
  await page.getByText('Đang tải thư viện giao hàng…', { exact: true }).waitFor()
  assert.equal(await page.getByTestId('delivery-empty-library').count(), 0)
  release()
  await page.getByTestId('delivery-empty-library').waitFor()
  assert.equal(await page.getByRole('alert').count(), 0)
})
test('persisted delivery response renders its own delivery and job links', async t => {
  const { page } = await setup(t, { items: [delivery] })
  await page.getByText(delivery.title, { exact: true }).waitFor()
  assert.ok(await page.locator('a[href="/production/deliveries/delivery-test"]').count())
  assert.ok(await page.locator('a[href="/production/job-test"]').count())
  assert.equal(await page.getByTestId('delivery-empty-library').count(), 0)
  assert.equal(await page.getByRole('alert').count(), 0)
})
test('API error stays visible and is never represented as an empty library', async t => {
  const { page } = await setup(t, { fail: true })
  await page.getByRole('alert').waitFor()
  await page.getByRole('button', { name: 'Thử lại', exact: true }).waitFor()
  assert.equal(await page.getByTestId('delivery-empty-library').count(), 0)
  assert.equal(await page.getByTestId('delivery-empty-filtered').count(), 0)
})
