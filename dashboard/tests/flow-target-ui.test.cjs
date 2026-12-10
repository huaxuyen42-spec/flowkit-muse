/* Build first. Serves only dist on a random local port; ALL API/WS traffic is mocked.
 * Chrome uses a disposable profile, never the user's running browser or extension. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const http = require('node:http')
const { chromium } = require('playwright')
const PROJECT = '90000000-0000-4000-8000-000000000001'
const CONNECTION = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
const target = { project_id: PROJECT, account_path: '/u/1', tab_id: 2, connection_id: CONNECTION }
const project = { id: PROJECT, name: 'Saved Project', status: 'ACTIVE' }
const key = t => `tab:${t.connection_id}:${t.tab_id}:${t.account_path}:${t.project_id}`

async function setup(t) {
  const root = path.resolve(__dirname, '../dist')
  const server = http.createServer((req, res) => {
    const pathname = decodeURIComponent(new URL(req.url, 'http://localhost').pathname)
    let file = path.resolve(root, '.' + pathname)
    if (!file.startsWith(root + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) file = path.join(root, 'index.html')
    const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2' }
    res.setHeader('Content-Type', types[path.extname(file)] || 'application/octet-stream')
    fs.createReadStream(file).pipe(res)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  t.after(() => new Promise(resolve => server.close(resolve)))
  const origin = `http://127.0.0.1:${server.address().port}`
  const browser = await chromium.launch({ channel: 'chrome', headless: true })
  t.after(() => browser.close())
  const context = await browser.newContext()
  const state = { tabs: [{ binding: { ...target, tab_id: 1, account_path: '/u/0' }, name: 'Same UUID account zero' },
    { binding: target, name: 'Google Flow – Chosen account one' }], listings: 0, selected: [], writes: [], unexpected: [], errors: [], reject: false, hold: null }
  await context.routeWebSocket('**/*', () => {})
  await context.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url()), p = url.pathname
    if (url.origin !== origin) { state.unexpected.push(req.url()); return route.abort() }
    if (!p.startsWith('/api/') && p !== '/health' && p !== '/ws') return route.continue()
    if (req.method() !== 'GET') state.writes.push(p)
    const send = json => route.fulfill({ json })
    if (p === '/health') return send({ extension_connected: true, ws: {flow_url_supported: true} })
    if (p === '/api/projects') return send([project])
    if (p === '/api/materials') return send([{id:'realistic', name:'Realistic'}])
    if (p === '/api/production/presets') return send([])
    if (p === '/api/production/flow-tabs') { state.listings++; return send({ tabs: state.tabs, errors: [] }) }
    if (p === '/api/production/flow-tabs/select') {
      state.selected.push(req.postDataJSON())
      if (state.hold) await state.hold
      return state.reject ? route.fulfill({status:409, json:{detail:'FLOW_TARGET_STALE'}}) : send({project, binding:req.postDataJSON()})
    }
    // Common app shell status polling; no backend connection exists.
    if (req.method() === 'GET' && ['/api/active-project', '/api/models', '/api/flow/status', '/api/settings', '/api/requests/stats'].includes(p)) return send({})
    state.unexpected.push(`${req.method()} ${p}`)
    return route.fulfill({status:404, json:{detail:'Unexpected mock API'}})
  })
  const page = await context.newPage()
  page.on('pageerror', error => state.errors.push(error.message))
  return { page, state, origin }
}

test('Auto Batch chooses B, preserves stale binding after refresh/reload and refuses a rejected selection', async t => {
  const {page, state, origin} = await setup(t)
  await page.goto(origin + '/production/bulk/auto')
  const select = page.getByLabel('Flow project', {exact:true})
  await select.locator('option').filter({hasText:'Chosen account one'}).waitFor({state:'attached'})
  assert.ok(state.listings > 0)
  assert.deepEqual(state.selected, [])
  assert.equal(await select.inputValue(), '')
  assert.equal(await select.locator('optgroup').first().getAttribute('label'), 'Tab Google Flow đang mở')
  assert.equal(await select.locator(`option[value="${key(target)}"]`).textContent(), 'Chosen account one')
  await select.selectOption(key(target))
  await page.waitForFunction(expected => [...document.querySelectorAll('select')].some(s => s.value === expected), key(target))
  assert.deepEqual(state.selected, [target])
  assert.match(await select.innerText(), /Same UUID account zero/)
  assert.match(await select.innerText(), /Chosen account one/)
  state.tabs = state.tabs.slice(0,1)
  await page.getByRole('button', {name:'Làm mới danh sách tab Flow', exact:true}).click()
  assert.equal(await select.inputValue(), key(target))
  state.reject = true
  await select.selectOption(key(state.tabs[0].binding))
  await page.getByRole('alert').filter({hasText:'Tab không còn hợp lệ'}).waitFor()
  assert.equal(await select.inputValue(), key(target))
  await page.waitForFunction(() => Object.values(localStorage).some(v => v.includes('flow_target') && v.includes('"tab_id":2')))
  await page.reload()
  assert.equal(await select.inputValue(), key(target))
  assert.deepEqual([...new Set(state.writes)], ['/api/production/flow-tabs/select'])
  assert.deepEqual(state.errors, [])
  assert.deepEqual(state.unexpected, [])
})

test('single tab loads automatically with a clean name; legacy selection remains explicit and survives refresh', async t => {
  const {page, state, origin} = await setup(t)
  state.tabs = [{binding:target, name:'Google Flow – Test Tháng 10 15 - 09:06'}]
  await page.goto(origin + '/production/new')
  const select = page.getByLabel('Flow project', {exact:true})
  const option = select.locator(`option[value="${key(target)}"]`)
  await option.waitFor({state:'attached'})
  assert.equal(await option.textContent(), 'Test Tháng 10 15 - 09:06')
  assert.equal(await select.inputValue(), '')
  assert.deepEqual(state.selected, [])
  await select.selectOption(PROJECT)
  await page.getByRole('button', {name:'Làm mới danh sách tab Flow', exact:true}).click()
  await page.getByRole('button', {name:'Làm mới danh sách tab Flow', exact:true}).waitFor()
  assert.equal(await select.inputValue(), PROJECT)
  assert.deepEqual(state.writes, [])
  assert.deepEqual(state.errors, [])
  assert.deepEqual(state.unexpected, [])
})

test('single-job save is blocked while tab selection is pending', async t => {
  const {page, state, origin} = await setup(t)
  await page.goto(origin + '/production/new')
  await page.getByLabel('Flow project', {exact:true}).locator('option').filter({hasText:'Chosen account one'}).waitFor({state:'attached'})
  let release
  state.hold = new Promise(resolve => { release = resolve })
  await page.getByLabel('Flow project', {exact:true}).selectOption(key(target))
  await page.getByRole('button', {name:'Đang kiểm tra…', exact:true}).waitFor()
  assert.equal(await page.getByRole('button', {name:'Đang lưu…', exact:true}).isDisabled(), true)
  release()
  await page.waitForFunction(expected => [...document.querySelectorAll('select')].some(s => s.value === expected), key(target))
  assert.deepEqual(state.selected, [target])
  assert.deepEqual(state.writes, ['/api/production/flow-tabs/select'])
  assert.deepEqual(state.errors, [])
  assert.deepEqual(state.unexpected, [])
})

test('Custom Batch keeps an asynchronous tab selection attached to its original row after reordering', async t => {
  const {page, state, origin} = await setup(t)
  await page.goto(origin + '/production/bulk/custom')
  await page.getByRole('button', {name:'+ Thêm video', exact:true}).click()
  const rows = page.locator('.custom-job')
  await rows.nth(0).getByLabel('Tên video', {exact:true}).fill('Alpha')
  await rows.nth(1).getByLabel('Tên video', {exact:true}).fill('Beta')
  await rows.nth(0).getByLabel('Flow project', {exact:true}).locator('option').filter({hasText:'Chosen account one'}).waitFor({state:'attached'})
  let release
  state.hold = new Promise(resolve => { release = resolve })
  await rows.nth(0).getByLabel('Flow project', {exact:true}).selectOption(key(target))
  await rows.nth(0).getByRole('button', {name:'Đang kiểm tra…', exact:true}).waitFor()
  await rows.nth(0).getByRole('button', {name:'Xuống', exact:true}).click()
  release()
  await page.waitForFunction(expected => [...document.querySelectorAll('.custom-job')][1]
    ?.querySelector('select[aria-label="Flow project"]')?.value === expected, key(target))
  assert.equal(await rows.nth(1).getByLabel('Tên video', {exact:true}).inputValue(), 'Alpha')
  assert.equal(await rows.nth(1).getByLabel('Flow project', {exact:true}).inputValue(), key(target))
  assert.equal(await rows.nth(0).getByLabel('Tên video', {exact:true}).inputValue(), 'Beta')
  assert.notEqual(await rows.nth(0).getByLabel('Flow project', {exact:true}).inputValue(), key(target))
  assert.deepEqual(state.selected, [target])
  assert.deepEqual(state.errors, [])
  assert.deepEqual(state.unexpected, [])
})
