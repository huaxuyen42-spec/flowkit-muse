/* Browser acceptance against the real frontend with ALL API/WebSocket traffic mocked.
 * Run with Playwright available in NODE_PATH and Vite running at UI_TEST_URL.
 * No production jobs, uploads or generation requests reach the backend. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')
const path = require('node:path')
const fs = require('node:fs')
const URL = process.env.UI_TEST_URL || 'http://127.0.0.1:5173'
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXioAAAAASUVORK5CYII=', 'base64')
const files = ['san-pham-01.png', 'san-pham-02.png', 'san-pham-03.png'].map(name => ({ name, mimeType: 'image/png', buffer: png }))
const projects = [{ id: 'p1', name: 'Studio sản phẩm', status: 'ACTIVE' }, { id: 'p2', name: 'Bộ sưu tập mùa thu', status: 'ACTIVE' }]
const preset = { id: 'preset1', name: 'Cận cảnh sản phẩm', flowkit_project_id: 'p2', orientation: 'VERTICAL', material: 'realistic', image_prompt: 'Sản phẩm trên bàn gỗ, ánh sáng buổi sáng dịu nhẹ.', clip_prompts: ['Máy quay tiến gần chậm.', 'Máy quay di chuyển nhẹ sang bên.'], kol_enabled: true, kol_asset: { id: 'kol1', file_url: '/api/test-image', metadata: {} } }

async function setup(t, { restored = false } = {}) {
  const browser = await chromium.launch({ channel: 'chrome', headless: true })
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1500, height: 1000 } })
  const writes = [], unexpected = [], errors = []
  let currentPreset = structuredClone(preset)
  let plan = restored ? { ...preset, id: 'plan1', name: 'Lô đã lưu', video_model_key: 'abra_i2v_8s', items: [{ id: 'i1', original_filename: 'saved.png', ref_asset: { file_url: '/api/test-image' } }], materialized_at: null, updated_at: 'v1', jobs: [], execution: [], stage_summary: {}, summary: {}, preset_name_at_creation: preset.name } : null
  const commitDrafts = () => { plan.materialized_at = 'now'; plan.jobs = plan.items.map(i => ({ id: i.id, name: 'Job ' + i.id, flowkit_project_id: plan.flowkit_project_id, video_model_key: plan.video_model_key, status: 'DRAFT', image_prompt: plan.image_prompt, clips: plan.clip_prompts.map((prompt,n)=>({id: i.id+'c'+n,position:n+1,prompt,status:'PENDING'})) })); plan.execution = plan.jobs.map(j=>({job_id:j.id,status:'DRAFT',image_completed:false,clips_completed:0,clips_expected:plan.clip_prompts.length,final_completed:false})); }
  if (restored) await context.addInitScript(() => localStorage.setItem('flowkit.production.autoBatch.plan.v1', 'plan1'))
  await context.routeWebSocket('**/*', () => {}) // Mock open sockets; never connect to the backend or Vite HMR.
  await context.route('**/*', async route => {
    const req = route.request(), u = new global.URL(req.url()), p = u.pathname, method = req.method()
    if (u.origin !== URL) { unexpected.push(req.url()); return route.abort() }
    if (!p.startsWith('/api/') && p !== '/health' && p !== '/ws') return route.continue()
    const send = data => {
      if (data === plan && plan) {
        const count = plan.items.length, clips = plan.clip_prompts.length
        plan.summary = { production_jobs_expected: count, generated_images_expected: count, generated_clips_expected: count * clips, final_videos_expected: count }
        plan.stage_summary = { images_completed: 0, clips_completed: 0, finals_completed: 0, ...plan.stage_summary }
      }
      return route.fulfill({ json: data })
    }
    if (p === '/api/test-image') return route.fulfill({ contentType: 'image/png', body: png })
    if (method !== 'GET') writes.push({ path: p, method, body: req.postData(), headers: req.headers() })
    if (p === '/api/projects') return send(projects)
    if (p === '/api/materials') return send([{ id: 'realistic', name: 'Chân thực' }, { id: 'anime', name: 'Anime' }])
    if (p === '/api/production/presets') return send([preset])
    if (p === '/api/production/presets/preset1') return send(currentPreset)
    if (p === '/api/production/input-batches' && method === 'POST') {
      plan = { ...JSON.parse(req.postData()), id: 'plan1', items: [], kol_asset: preset.kol_asset, materialized_at: null, jobs: [], execution: [], stage_summary: {}, summary: {}, updated_at: 'v1' }
      return send(plan)
    }
    if (p.endsWith('/input-batches/plan1/ref-a')) {
      plan.items = [{ id: 'i1', original_filename: 'san-pham-01.png', ref_asset: { file_url: '/api/test-image' } }, { id: 'i2', original_filename: 'san-pham-03.png', ref_asset: { file_url: '/api/test-image' } }]
      return send(plan)
    }
    if (p === '/api/production/input-batches/plan1/draft-edit') {
      const editable = !!plan?.materialized_at && plan.jobs.every(j=>j.status==='DRAFT') && plan.execution.every(e=>e.status==='DRAFT')
      const snapshot = () => ({editable,reason:editable?null:'Job đã bắt đầu sản xuất. Không thể sửa cấu hình của job này.',restriction:'Ảnh sản phẩm và KOL giữ nguyên.',revision:plan.updated_at,batch:plan})
      if (method === 'PATCH') {
        const body=req.postDataJSON()
        if(!editable||body.expected_revision!==plan.updated_at)return route.fulfill({status:409,json:{detail:'stale or started'}})
        Object.assign(plan,body,{updated_at:'edited-v2'})
        plan.jobs.forEach(j=>Object.assign(j,{image_prompt:body.image_prompt,video_model_key:body.video_model_key,orientation:body.orientation,clips:body.clip_prompts.map((prompt,i)=>({id:j.clips[i]?.id||j.id+'new'+i,position:i+1,prompt,status:'PENDING'}))}))
      }
      return send(snapshot())
    }
    if (p === '/api/production/input-batches/plan1/materialization-status') {
      const count=plan.items.length;plan.summary={production_jobs_expected:count,generated_images_expected:count,generated_clips_expected:count*plan.clip_prompts.length,final_videos_expected:count}
      return send({batch_id:plan.id,state:plan.materialized_at?'MATERIALIZED':'NOT_MATERIALIZED',batch:plan})
    }
    if (p === '/api/production/input-batches/plan1') return send(plan)
    if (p.endsWith('/items/order')) { const ids = JSON.parse(req.postData()).item_ids; plan.items.sort((a,b) => ids.indexOf(a.id) - ids.indexOf(b.id)); return send(plan) }
    if (p.includes('/items/') && method === 'DELETE') { plan.items = plan.items.filter(i => !p.endsWith(i.id)); return send(plan) }
    if (p.endsWith('/materialize')) { commitDrafts(); return send(plan) }
    if (p.includes('/health') || p.endsWith('/status')) return send({ extension_connected: true, status: 'connected', workers: [] })
    unexpected.push(`${method} ${p}`); return route.fulfill({ status: 404, json: {} })
  })
  const page = await context.newPage()
  page.on('pageerror', e => errors.push(e.message))
  page.on('dialog', d => d.accept())
  await page.goto(URL + '/production/bulk/auto')
  await page.locator('label').filter({ hasText: /^Flow project/ }).locator('select').waitFor({ timeout: 10000 }).catch(async error => { console.error({ errors: errors.slice(0, 5), unexpected, body: (await page.locator('body').innerText()).slice(0, 1800) }); throw error })
  await page.locator('label').filter({ hasText: /^Flow project/ }).locator('select').selectOption(restored ? 'p2' : 'p1')
  return { page, writes, unexpected, errors, commitDrafts, getPlan: () => plan, setPreset: value => { currentPreset = value } }
}

const summary = page => page.getByRole('complementary', { name: 'Tóm tắt kế hoạch' })
const total = page => summary(page).locator('.auto-batch-total strong')

test('Auto Batch: actual inputs, summary, collapsible KOL, safe draft/create, responsive layout', async t => {
  const { page, writes, unexpected, errors } = await setup(t)
  await page.getByLabel('Tên lô', { exact: true }).fill('Bộ sưu tập tháng 10')
  await page.getByLabel('Preset đang hoạt động').selectOption('preset1')
  assert.equal(await page.locator('label').filter({ hasText: /^Prompt tạo ảnh/ }).locator('textarea').inputValue(), '')
  await page.getByRole('button', { name: 'Áp dụng preset', exact: true }).click()
  await page.getByRole('button', { name: 'Áp dụng thay đổi', exact: true }).click()
  await page.waitForFunction(() => document.querySelector('textarea').value.includes('Sản phẩm'))
  assert.equal(await page.locator('label').filter({ hasText: /^Flow project/ }).locator('select').inputValue(), 'p2')
  await page.locator('label').filter({ hasText: /^Video Model/ }).locator('select').selectOption('abra_i2v_8s')
  assert.match(await summary(page).innerText(), /Omni 1.1 Flash/)
  assert.match(await summary(page).innerText(), /Bộ sưu tập mùa thu/)
  await page.locator('label').filter({ hasText: /^Flow project/ }).locator('select').selectOption('p1')
  assert.match(await summary(page).innerText(), /Studio sản phẩm/)
  await page.locator('input[type=file][multiple]').setInputFiles(files)
  assert.equal(await total(page).innerText(), '6')
  await page.locator('.production-auto-refs > div').nth(1).getByRole('button', { name: 'Bỏ', exact: true }).click()
  assert.equal(await total(page).innerText(), '4')
  await page.getByLabel('Số clip', { exact: true }).fill('3')
  await page.locator('label').filter({ hasText: /^Clip Prompt 3/ }).locator('textarea').fill('Giữ khung hình ổn định.')
  assert.equal(await total(page).innerText(), '6')
  const prompt = await page.locator('label').filter({ hasText: /^Prompt tạo ảnh/ }).locator('textarea').inputValue()
  const kol = page.locator('.auto-batch-advanced')
  await kol.locator('summary').click()
  await kol.locator('summary').click()
  assert.equal(await page.getByLabel('Dùng ảnh KOL').isChecked(), true)
  assert.equal(await page.locator('label').filter({ hasText: /^Prompt tạo ảnh/ }).locator('textarea').inputValue(), prompt)
  assert.equal(await page.locator('label').filter({ hasText: /^Clip Prompt 3/ }).locator('textarea').inputValue(), 'Giữ khung hình ổn định.')
  assert.equal(writes.length, 0, 'editing/preset selection must not write jobs or execute')
  assert.equal(await page.locator('.production-auto-refs img').evaluateAll(imgs => imgs.every(i => i.complete && i.naturalWidth > 0)), true)
  // Desktop: summary beside configuration, sticky in the existing main scroller.
  await page.locator('main').evaluate(e => { e.scrollTop = 0 })
  const main = await page.locator('.auto-batch-main').boundingBox(), panel = await summary(page).boundingBox()
  assert.ok(panel.x > main.x + main.width)
  assert.equal(await summary(page).evaluate(e => getComputedStyle(e).position), 'sticky')
  await page.locator('main').evaluate(e => { e.scrollTop = 750 })
  const sticky = await summary(page).boundingBox()
  assert.ok(sticky.y >= 0 && sticky.y < panel.y)
  if (process.env.UI_SCREENSHOT_DIR) {
    fs.mkdirSync(process.env.UI_SCREENSHOT_DIR, { recursive: true })
    await page.locator('main').evaluate(e => { e.scrollTop = 0 })
    await page.screenshot({ path: path.join(process.env.UI_SCREENSHOT_DIR, 'auto-batch-desktop.png') })
  }
  for (const width of [1000, 600]) {
    await page.setViewportSize({ width, height: 900 })
    const a = await page.locator('.auto-batch-main').boundingBox(), b = await summary(page).boundingBox()
    assert.ok(b.y >= a.y + a.height - 1)
    assert.equal(await page.locator('.auto-batch').evaluate(e => e.scrollWidth <= e.clientWidth + 1), true)
  }
  await page.setViewportSize({ width: 1500, height: 1000 })
  await page.getByRole('button', { name: 'Lưu kế hoạch', exact: true }).click()
  await page.waitForFunction(() => document.querySelectorAll('.production-ref-actions').length === 2)
  const create = writes.find(r => r.path === '/api/production/input-batches')
  const body = JSON.parse(create.body)
  assert.equal(body.video_model_key, 'abra_i2v_8s')
  assert.equal(body.preset_id, 'preset1')
  assert.equal(body.preset_kol_asset_id, 'kol1')
  assert.equal(body.image_prompt, prompt)
  assert.deepEqual(body.clip_prompts, [preset.clip_prompts[0], preset.clip_prompts[1], 'Giữ khung hình ổn định.'])
  const upload = writes.find(r => r.path.endsWith('/ref-a')).body
  assert.ok(upload.indexOf('san-pham-01.png') < upload.indexOf('san-pham-03.png'))
  assert.ok(!upload.includes('san-pham-02.png'))
  assert.ok(writes.every(r => !/materialize|execute|requests|\/run/.test(r.path)))
  // Saved ordering/removal remain explicit, separate from creation/execution.
  await page.locator('.production-auto-refs > div').first().getByRole('button', { name: 'Xuống' }).click()
  await page.waitForFunction(() => document.querySelector('.production-filename')?.textContent === 'san-pham-03.png')
  assert.deepEqual(JSON.parse(writes.find(r => r.path.endsWith('/items/order')).body).item_ids, ['i2', 'i1'])
  await page.locator('.production-auto-refs > div').first().getByRole('button', { name: 'Bỏ', exact: true }).click()
  await page.waitForFunction(() => document.querySelectorAll('.production-auto-refs > div').length === 1)
  assert.equal(await total(page).innerText(), '3')
  await page.getByRole('button', { name: 'Xác nhận tạo job nháp', exact: true }).click()
  await page.getByRole('button', { name: 'Tạo job nháp', exact: true }).click()
  await page.getByRole('heading', { name: 'Trạng thái từng job' }).waitFor()
  assert.equal(writes.filter(r => r.path.endsWith('/materialize')).length, 1)
  assert.ok(!writes.some(r => /execute|requests|\/run/.test(r.path)))
  assert.deepEqual(errors, [])
  assert.deepEqual(unexpected, [])
})

test('Auto Batch: restored plan counts pending photos immediately and keeps saved model/preset', async t => {
  const { page, writes, errors, unexpected } = await setup(t, { restored: true })
  await page.getByRole('button', { name: 'Lưu thay đổi và ảnh' }).waitFor()
  assert.match(await summary(page).innerText(), /Cận cảnh sản phẩm/)
  await page.locator('input[type=file][multiple]').setInputFiles(files)
  assert.equal(await total(page).innerText(), '8')
  assert.match(await summary(page).innerText(), /1 ảnh đã lưu · 3 ảnh chờ tải/)
  assert.equal(await page.getByRole('button', { name: 'Xác nhận tạo job nháp' }).isDisabled(), true)
  assert.equal(await page.locator('label').filter({ hasText: /^Video Model/ }).locator('select').inputValue(), 'abra_i2v_8s')
  assert.deepEqual(writes, []); assert.deepEqual(errors, []); assert.deepEqual(unexpected, [])
})

const field = (page, name) => page.getByRole('textbox', { name, exact: true, includeHidden: true })
async function screenshot(page, name) {
  if (!process.env.UI_SCREENSHOT_DIR) return
  fs.mkdirSync(process.env.UI_SCREENSHOT_DIR, { recursive: true })
  await page.screenshot({ path: path.join(process.env.UI_SCREENSHOT_DIR, name + '.png') })
}

test('UI-01.1: one primary scroller, sticky summary top/middle/bottom, compact and narrow layout', async t => {
  const { page, writes, errors, unexpected } = await setup(t)
  await page.getByLabel('Preset đang hoạt động').selectOption('preset1')
  await page.getByRole('button', { name: 'Áp dụng preset', exact: true }).click()
  await page.getByRole('button', { name: 'Áp dụng thay đổi', exact: true }).click()
  await field(page, 'Prompt tạo ảnh').fill('Prompt dài. '.repeat(150))
  await page.getByLabel('Số clip', { exact: true }).fill('5')
  await page.locator('input[type=file][multiple]').setInputFiles(files)
  for (const viewport of [{width:1500,height:1000}, {width:1366,height:768}, {width:1280,height:650}]) {
    await page.setViewportSize(viewport)
    for (const fraction of [0, .5, 1]) {
      await page.locator('main').evaluate((e, f) => { e.scrollTop = (e.scrollHeight - e.clientHeight) * f }, fraction)
      const geometry = await page.evaluate(() => {
        const main = document.querySelector('main'), panel = document.querySelector('.auto-batch-summary')
        return {
          documentScrolls: document.documentElement.scrollHeight > innerHeight + 1,
          horizontal: document.documentElement.scrollWidth > innerWidth + 1 || main.scrollWidth > main.clientWidth + 1,
          scrollers: [...document.querySelectorAll('body *')].filter(e => e.tagName !== 'TEXTAREA' && e.scrollHeight > e.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(e).overflowY)).map(e => e.tagName),
          main: main.getBoundingClientRect().toJSON(), panel: panel.getBoundingClientRect().toJSON(),
        }
      })
      assert.equal(geometry.documentScrolls, false, JSON.stringify(geometry))
      assert.equal(geometry.horizontal, false, JSON.stringify(geometry))
      assert.deepEqual(geometry.scrollers, ['MAIN'])
      assert.ok(geometry.panel.top >= geometry.main.top && geometry.panel.bottom <= viewport.height, JSON.stringify(geometry))
      if (viewport.width === 1366 && fraction < 1) await screenshot(page, fraction === 0 ? 'auto-batch-top' : 'auto-batch-middle')
    }
  }
  const inline = field(page, 'Prompt tạo ảnh')
  assert.equal(await inline.getAttribute('rows'), '3')
  assert.ok((await inline.boundingBox()).height < 100)
  assert.equal(await inline.evaluate(e => e.scrollHeight > e.clientHeight), true, 'textarea keeps its own meaningful scrolling')
  await page.locator('main').evaluate(e => { e.scrollTop = 0 })
  await page.mouse.move(800, 400); await page.mouse.wheel(0, 500)
  await page.waitForFunction(() => document.querySelector('main').scrollTop > 100)
  assert.equal(await page.evaluate(() => scrollY), 0, 'wheel scrolls main, not document')
  // Drag the one primary scrollbar; all content and the final actions remain reachable.
  const box = await page.locator('main').boundingBox()
  await page.locator('main').evaluate(e => { e.scrollTop = 0 })
  await page.mouse.move(box.x + box.width - 3, box.y + 30)
  await page.mouse.down(); await page.mouse.move(box.x + box.width - 3, box.y + box.height - 15, { steps: 12 }); await page.mouse.up()
  assert.ok(await page.locator('main').evaluate(e => e.scrollTop > 0))
  await page.getByRole('button', { name: 'Lưu kế hoạch', exact: true }).scrollIntoViewIfNeeded()
  assert.ok((await page.getByRole('button', {name:'Lưu kế hoạch',exact:true}).boundingBox()).y >= box.y)
  for (const viewport of [{width:1000,height:900}, {width:600,height:800}, {width:1500,height:500}]) {
    await page.setViewportSize(viewport)
    const a = await page.locator('.auto-batch-main').boundingBox(), b = await summary(page).boundingBox()
    assert.ok(b.y >= a.y + a.height - 1)
    assert.equal(await page.locator('main').evaluate(e => e.scrollWidth <= e.clientWidth + 1), true)
    assert.equal(await page.evaluate(() => document.documentElement.scrollHeight <= innerHeight + 1), true)
  }
  assert.deepEqual(writes, []); assert.deepEqual(errors, []); assert.deepEqual(unexpected, [])
})

test('UI-01.1: expanded prompts save independently, cancel/close/Esc restore values and focus, no API writes', async t => {
  const { page, writes, errors, unexpected } = await setup(t)
  await field(page, 'Prompt tạo ảnh').fill('Ảnh ban đầu')
  await field(page, 'Clip Prompt 1').fill('Clip một')
  await field(page, 'Clip Prompt 2').fill('Clip hai')
  for (const name of ['Prompt tạo ảnh', 'Clip Prompt 1', 'Clip Prompt 2']) {
    const trigger = page.getByRole('button', {name: 'Mở rộng ' + name, exact:true})
    const old = await field(page, name).inputValue()
    await trigger.click()
    const dialog = page.getByRole('dialog', {name, exact:true}), editor = dialog.getByRole('textbox')
    await dialog.waitFor(); assert.equal(await editor.inputValue(), old)
    assert.equal(await editor.evaluate(e => e === document.activeElement), true)
    await editor.fill(old + ' đã sửa')
    // A backdrop click cannot silently discard the buffer.
    await page.mouse.click(5, 5)
    assert.equal(await dialog.isVisible(), true)
    assert.equal(await editor.inputValue(), old + ' đã sửa')
    await screenshot(page, 'expanded-prompt')
    await dialog.getByRole('button', {name:'Lưu prompt',exact:true}).click()
    await dialog.waitFor({state:'hidden'})
    assert.equal(await field(page, name).inputValue(), old + ' đã sửa')
    assert.equal(await trigger.evaluate(e => e === document.activeElement), true)
    for (const cancel of ['Hủy', 'Đóng trình sửa prompt', 'Escape']) {
      await trigger.click(); await dialog.waitFor()
      await editor.fill('Không lưu')
      if (cancel === 'Escape') await page.keyboard.press('Escape')
      else await dialog.getByRole('button', {name:cancel,exact:true}).click()
      await dialog.waitFor({state:'hidden'})
      assert.equal(await field(page, name).inputValue(), old + ' đã sửa')
      assert.equal(await trigger.evaluate(e => e === document.activeElement), true)
    }
  }
  assert.equal(await field(page,'Clip Prompt 1').inputValue(), 'Clip một đã sửa')
  assert.equal(await field(page,'Clip Prompt 2').inputValue(), 'Clip hai đã sửa')
  await page.getByLabel('Số clip', {exact:true}).fill('3')
  assert.equal(await field(page,'Clip Prompt 1').inputValue(), 'Clip một đã sửa')
  await page.getByLabel('Số clip', {exact:true}).fill('2')
  assert.equal(await field(page,'Clip Prompt 2').inputValue(), 'Clip hai đã sửa')
  await page.setViewportSize({width:600,height:650})
  await page.getByRole('button',{name:'Mở rộng Clip Prompt 2',exact:true}).click()
  const dialog = page.getByRole('dialog'), bounds = await dialog.boundingBox()
  assert.ok(bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= 600 && bounds.y + bounds.height <= 650)
  await dialog.getByRole('textbox').fill('Nội dung dài '.repeat(500))
  // Tab focus is trapped inside the modal and underlying form cannot submit.
  for (let i=0;i<7;i++) { await page.keyboard.press('Tab'); assert.equal(await dialog.evaluate(e=>e.contains(document.activeElement)),true) }
  await page.keyboard.press('Escape'); await dialog.waitFor({state:'hidden'})
  assert.equal(await field(page,'Clip Prompt 2').inputValue(), 'Clip hai đã sửa')
  assert.deepEqual(writes, []); assert.deepEqual(errors, []); assert.deepEqual(unexpected, [])
})

async function previewPreset(page) {
  await page.getByLabel('Preset đang hoạt động').selectOption('preset1')
  await page.getByRole('button', {name:'Áp dụng preset',exact:true}).click()
  const dialog = page.getByRole('dialog', {name:'Kiểm tra thay đổi preset'})
  await dialog.waitFor()
  return dialog
}
async function readyBatch(t) {
  const state = await setup(t, {restored:true})
  await state.page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).click()
  await state.page.getByRole('button',{name:'Tạo job nháp',exact:true}).click()
  await state.page.getByRole('heading',{name:'Trạng thái từng job'}).waitFor()
  return state
}

test('UI-02: preset before/after, cancel/Esc, stale preview, exact application, KOL and no-op', async t => {
  const {page,writes,errors,unexpected,setPreset} = await setup(t)
  await field(page,'Prompt tạo ảnh').fill('Prompt tự nhập')
  await field(page,'Clip Prompt 1').fill('Một')
  await field(page,'Clip Prompt 2').fill('Hai')
  await page.locator('label').filter({hasText:/^Video Model/}).locator('select').selectOption('abra_i2v_8s')
  await page.locator('input[type=file][multiple]').setInputFiles(files)
  await page.locator('.auto-batch-advanced summary').click()
  await page.getByLabel('Dùng ảnh KOL').check()
  await page.locator('input[type=file]:not([multiple])').setInputFiles(files[0])
  const before = await page.locator('main textarea').evaluateAll(es=>es.map(e=>e.value))
  let dialog = await previewPreset(page)
  assert.match(await dialog.innerText(), /Studio sản phẩm.*p1/s)
  assert.match(await dialog.innerText(), /Bộ sưu tập mùa thu.*p2/s)
  assert.match(await dialog.innerText(), /Video model giữ nguyên:.*Omni 1.1 Flash/s)
  assert.match(await dialog.innerText(), /Ảnh chờ tải: san-pham-01.png/)
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Prompt tự nhập')
  await screenshot(page,'preset-preview')
  await dialog.getByRole('button',{name:'Hủy',exact:true}).click()
  await dialog.waitFor({state:'hidden'})
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Prompt tự nhập')
  assert.equal(await page.locator('input[type=file]:not([multiple])').evaluate(e=>e.files.length),0) // copied into React state
  assert.match(await page.locator('.auto-batch-advanced').innerText(),/san-pham-01.png/)
  assert.deepEqual(await page.locator('main textarea').evaluateAll(es=>es.map(e=>e.value)),before)
  dialog = await previewPreset(page); await page.keyboard.press('Escape'); await dialog.waitFor({state:'hidden'})
  assert.equal(await field(page,'Clip Prompt 1').inputValue(),'Một')
  dialog = await previewPreset(page)
  setPreset({...preset,image_prompt:'Preset mới sau khi mở preview',updated_at:'v2'})
  await dialog.getByRole('button',{name:'Áp dụng thay đổi',exact:true}).click()
  await dialog.getByRole('alert').waitFor()
  assert.match(await dialog.innerText(),/Hãy đọc preview mới/)
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Prompt tự nhập')
  await dialog.getByRole('button',{name:'Áp dụng thay đổi',exact:true}).click()
  await dialog.waitFor({state:'hidden'})
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Preset mới sau khi mở preview')
  assert.equal(await field(page,'Clip Prompt 1').inputValue(),preset.clip_prompts[0])
  assert.equal(await page.locator('label').filter({hasText:/^Video Model/}).locator('select').inputValue(),'abra_i2v_8s')
  assert.equal(await page.locator('.production-auto-refs > div').count(),3)
  assert.equal(await page.getByRole('button',{name:'Bỏ ảnh chờ tải'}).count(),0)
  dialog = await previewPreset(page)
  assert.match(await dialog.innerText(),/Cấu hình hiện tại đã khớp preset; không có thay đổi/)
  await dialog.getByRole('button',{name:'Hủy',exact:true}).click()
  assert.deepEqual(writes,[]); assert.deepEqual(errors,[]); assert.deepEqual(unexpected,[])
})

test('UI-02: existing preset save/update remain explicit and preserve payload semantics', async t => {
  const {page,writes,errors,unexpected} = await setup(t)
  const presetWrites=[]
  await page.route('**/api/production/presets', async route=>{
    if(route.request().method()!=='POST')return route.fallback()
    const body=route.request().postDataJSON(); presetWrites.push(body)
    return route.fulfill({json:{...preset,...body,id:'saved',kol_asset:null}})
  })
  await page.route('**/api/production/presets/preset1',async route=>{
    if(route.request().method()!=='PATCH')return route.fallback()
    const body=route.request().postDataJSON();presetWrites.push(body)
    return route.fulfill({json:{...preset,...body,updated_at:'v2'}})
  })
  await field(page,'Prompt tạo ảnh').fill('Ảnh lưu preset')
  await field(page,'Clip Prompt 1').fill('Một'); await field(page,'Clip Prompt 2').fill('Hai')
  page.removeAllListeners('dialog');page.on('dialog',d=>d.accept(d.type()==='prompt'?'Preset mới':undefined))
  await page.getByRole('button',{name:'Lưu thành preset mới',exact:true}).click()
  await page.getByText(/Đã lưu preset mới: Preset mới/).waitFor()
  assert.equal(presetWrites[0].image_prompt,'Ảnh lưu preset')
  assert.deepEqual(presetWrites[0].clip_prompts,['Một','Hai'])
  const dialog=await previewPreset(page)
  await dialog.getByRole('button',{name:'Áp dụng thay đổi',exact:true}).click(); await dialog.waitFor({state:'hidden'})
  await field(page,'Clip Prompt 2').fill('Cập nhật riêng')
  await page.getByRole('button',{name:'Cập nhật preset',exact:true}).click()
  await page.getByText(/Đã cập nhật preset:/).waitFor()
  assert.equal(presetWrites.length,2)
  assert.equal(presetWrites[1].clip_prompts[1],'Cập nhật riêng')
  assert.equal(presetWrites[1].kol_enabled,true)
  assert.deepEqual(writes,[]);assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})

test('UI-02: persisted pre-draft review, unsaved guard, cancel and stale plan re-review', async t => {
  const {page,writes,getPlan,errors,unexpected}=await setup(t,{restored:true})
  await field(page,'Prompt tạo ảnh').fill('Chưa lưu')
  await page.getByRole('button',{name:'Làm mới trạng thái'}).click()
  await page.getByRole('status').filter({hasText:/Đã (cập nhật|đọc) trạng thái|Kế hoạch đã lưu/}).waitFor()
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Chưa lưu')
  assert.equal(await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).isDisabled(),true)
  await field(page,'Prompt tạo ảnh').fill(preset.image_prompt)
  await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).click()
  let dialog=page.getByRole('dialog',{name:'Kiểm tra & tạo job nháp'})
  await dialog.waitFor(); assert.match(await dialog.innerText(),/Omni 1.1 Flash.*abra_i2v_8s/s)
  assert.match(await dialog.innerText(),/Lô đã lưu/)
  await dialog.getByRole('button',{name:'Hủy',exact:true}).click();await dialog.waitFor({state:'hidden'})
  assert.deepEqual(writes,[])
  await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).click();await dialog.waitFor()
  getPlan().name='Tên thay đổi từ nơi khác';getPlan().updated_at='v2'
  await dialog.getByRole('button',{name:'Tạo job nháp',exact:true}).click()
  await dialog.getByRole('alert').waitFor()
  assert.match(await dialog.innerText(),/Tên thay đổi từ nơi khác/)
  assert.deepEqual(writes,[])
  await screenshot(page,'batch-pre-draft')
  await dialog.getByRole('button',{name:'Tạo job nháp',exact:true}).click();await dialog.waitFor({state:'hidden'})
  assert.equal(writes.filter(w=>w.path.endsWith('/materialize')).length,1)
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  await page.locator('.production-execution').scrollIntoViewIfNeeded();await screenshot(page,'draft-ready')
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})

test('UI-02: explicit execution confirmation, cancellation, one pending submit and monitoring link', async t => {
  const {page,writes,getPlan,errors,unexpected}=await readyBatch(t)
  let release, calls=0
  const gate=new Promise(r=>{release=r})
  await page.route('**/api/production/input-batches/plan1/execute',async route=>{
    calls++; const body=route.request().postDataJSON()
    assert.equal(body.target,'FINAL');assert.ok(body.idempotency_key)
    await gate
    getPlan().execution[0].status='PREPARING'
    await route.fulfill({json:{batch:{id:'coordinator1'},eligible_count:1,excluded_count:0}})
  })
  await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).click()
  const dialog=page.getByRole('dialog',{name:'Xác nhận chạy sản xuất'})
  await dialog.waitFor();assert.match(await dialog.innerText(),/Omni 1.1 Flash/)
  assert.match(await dialog.innerText(),/còn 1 video cuối/)
  await screenshot(page,'batch-pre-run')
  await dialog.getByRole('button',{name:'Hủy',exact:true}).click();await dialog.waitFor({state:'hidden'})
  assert.equal(calls,0)
  await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).click();await dialog.waitFor()
  await page.keyboard.press('Escape');await dialog.waitFor({state:'hidden'});assert.equal(calls,0)
  await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).click();await dialog.waitFor()
  // Two synchronous clicks cannot bypass the pending lock.
  await dialog.getByRole('button',{name:'Xác nhận chạy',exact:true}).evaluate(e=>{e.click();e.click()})
  await page.waitForFunction(()=>[...document.querySelectorAll('[role=dialog] button')].some(e=>e.textContent.includes('Đang kiểm tra')&&e.disabled))
  assert.equal(await dialog.getByRole('button',{name:'Hủy',exact:true}).isDisabled(),true)
  await page.keyboard.press('Escape');assert.equal(await dialog.isVisible(),true)
  release();await dialog.waitFor({state:'hidden'})
  assert.equal(calls,1)
  assert.equal(await page.getByRole('link',{name:'Theo dõi lượt chạy'}).getAttribute('href'),'/production/batches/coordinator1')
  assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})

test('UI-02: unknown/HTTP failure results avoid duplicate execution and keep read-only inspection', async t => {
  for(const mode of ['network','500','409']) await t.test(mode,async child=>{
    const {page,getPlan,errors,unexpected}=await readyBatch(child)
    let calls=0
    await page.route('**/api/production/input-batches/plan1/execute',async route=>{
      calls++
      if(mode==='network')return route.abort('failed')
      return route.fulfill({status:Number(mode),json:{detail:mode==='409'?'No eligible safe jobs remain':'Internal error'}})
    })
    await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).click()
    const dialog=page.getByRole('dialog',{name:'Xác nhận chạy sản xuất'})
    await dialog.getByRole('button',{name:'Xác nhận chạy',exact:true}).click();await dialog.waitFor({state:'hidden'})
    assert.equal(calls,1)
    if(mode!=='409') {
      assert.match(await page.getByRole('alert').innerText(),/Chưa xác định.*Không gửi lại ngay/s)
      assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
    } else assert.match(await page.getByRole('alert').innerText(),/Không còn job nào đủ điều kiện/)
    await page.getByRole('button',{name:'Làm mới trạng thái'}).click()
    await page.getByRole('status').filter({hasText:/Đã (cập nhật|đọc) trạng thái|Kế hoạch đã lưu/}).waitFor()
    assert.equal(calls,1);assert.equal(getPlan().execution[0].status,'DRAFT')
    if(mode!=='409')assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
    assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
  })
})


test('UI-02: missing persisted requirements block creation, responsive confirmation is keyboard accessible', async t=>{
  const {page,writes,getPlan,errors,unexpected}=await setup(t,{restored:true})
  getPlan().kol_asset=null
  await page.setViewportSize({width:600,height:650})
  await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).click()
  const dialog=page.getByRole('dialog',{name:'Kiểm tra & tạo job nháp'})
  await dialog.waitFor()
  assert.match(await dialog.innerText(),/Cần bổ sung: Ảnh KOL/)
  assert.equal(await dialog.getByRole('button',{name:'Tạo job nháp',exact:true}).isDisabled(),true)
  const box=await dialog.boundingBox();assert.ok(box.x>=0&&box.y>=0&&box.x+box.width<=600&&box.y+box.height<=650)
  for(let i=0;i<5;i++){await page.keyboard.press('Tab');assert.equal(await dialog.evaluate(e=>e.contains(document.activeElement)),true)}
  await page.keyboard.press('Escape');await dialog.waitFor({state:'hidden'})
  assert.deepEqual(writes,[]);assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})


test('UI-02.1: actual persisted edit, cancel, independent prompts, atomic save and latest run review',async t=>{
  const {page,writes,getPlan,errors,unexpected}=await readyBatch(t)
  const editButton=page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true})
  await editButton.waitFor(); await page.waitForFunction(()=>[...document.querySelectorAll('button')].some(e=>e.textContent==='Chỉnh sửa kế hoạch'&&!e.disabled))
  await screenshot(page,'draft-edit-ready')
  // Starting edit must fetch actual saved values, even if the visible page was older.
  getPlan().image_prompt='Persisted fresh image'
  getPlan().jobs.forEach(j=>{j.image_prompt='Persisted fresh image'})
  getPlan().updated_at='fresh-v2'
  await editButton.click()
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).waitFor()
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Persisted fresh image')
  assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
  assert.equal(await page.getByLabel('Dùng ảnh KOL').isDisabled(),true)
  assert.equal(await page.locator('input[type=file][multiple]').count(),0)
  await field(page,'Clip Prompt 1').fill('Một thay đổi chưa lưu')
  assert.equal(await field(page,'Clip Prompt 2').inputValue(),preset.clip_prompts[1])
  const count=writes.length
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).click()
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).waitFor({state:'hidden'})
  assert.equal(writes.length,count)
  assert.equal(await field(page,'Clip Prompt 1').inputValue(),preset.clip_prompts[0])
  await editButton.click()
  // Presets that would replace copied KOL media are explicitly blocked.
  const preview=await previewPreset(page)
  assert.match(await preview.innerText(),/Không thể áp dụng sau khi tạo nháp/)
  assert.equal(await preview.getByRole('button',{name:'Áp dụng thay đổi',exact:true}).isDisabled(),true)
  await preview.getByRole('button',{name:'Hủy',exact:true}).click()
  await field(page,'Clip Prompt 1').fill('Một đã sửa')
  await page.locator('label').filter({hasText:/^Video Model/}).locator('select').selectOption('veo_3_1_i2v_lite')
  await page.locator('label').filter({hasText:/^Khung hình/}).locator('select').selectOption('HORIZONTAL')
  await screenshot(page,'editable-draft')
  await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).click()
  const dialog=page.getByRole('dialog',{name:'Kiểm tra thay đổi job nháp'})
  await dialog.waitFor();assert.match(await dialog.innerText(),/Video model/)
  await dialog.getByRole('button',{name:'Lưu thay đổi',exact:true}).click();await dialog.waitFor({state:'hidden'})
  const updates=writes.filter(w=>w.path.endsWith('/draft-edit')&&w.method==='PATCH')
  assert.equal(updates.length,1)
  assert.equal(getPlan().jobs[0].clips[0].prompt,'Một đã sửa')
  assert.equal(getPlan().jobs[0].clips[1].prompt,preset.clip_prompts[1])
  assert.equal(getPlan().jobs[0].video_model_key,'veo_3_1_i2v_lite')
  assert.equal(getPlan().jobs[0].orientation,'HORIZONTAL')
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).click()
  const run=page.getByRole('dialog',{name:'Xác nhận chạy sản xuất'})
  await run.waitFor();assert.match(await run.innerText(),/Veo 3.1 Lite.*veo_3_1_i2v_lite/s);assert.match(await run.innerText(),/Ngang · 16:9/)
  await screenshot(page,'edited-before-run')
  await run.getByRole('button',{name:'Hủy',exact:true}).click()
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})

test('UI-02.1: failed/conflicting save blocks execution until persisted state is reloaded',async t=>{
  const {page,getPlan,errors,unexpected}=await readyBatch(t)
  await page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).click()
  await field(page,'Prompt tạo ảnh').fill('Must not run unsaved')
  getPlan().updated_at='concurrent change'
  await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).click()
  const dialog=page.getByRole('dialog',{name:'Kiểm tra thay đổi job nháp'})
  await dialog.getByRole('button',{name:'Lưu thay đổi',exact:true}).click();await dialog.waitFor({state:'hidden'})
  assert.match(await page.getByRole('alert').innerText(),/Cấu hình đã thay đổi hoặc job không còn được sửa/)
  assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
  assert.equal(await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).isDisabled(),true)
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).click()
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).waitFor({state:'hidden'})
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),preset.image_prompt)
  // Started state is checked again server-side when opening, not trusted from the old button.
  getPlan().jobs[0].status='PREPARING'
  await page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).click()
  assert.match(await page.getByRole('alert').innerText(),/Job đã bắt đầu sản xuất/)
  assert.equal(await field(page,'Prompt tạo ảnh').isDisabled(),true)
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})


test('UI-02.1: compatible preset edits saved drafts without replacing images or starting work',async t=>{
  const {page,writes,getPlan,setPreset,errors,unexpected}=await readyBatch(t)
  getPlan().kol_enabled=false;getPlan().kol_asset=null
  const mappings=structuredClone(getPlan().items)
  const compatible={...preset,kol_enabled:false,kol_asset:null,image_prompt:'Compatible preset image',clip_prompts:['Preset first','Preset second']}
  setPreset(compatible)
  await page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).click()
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).waitFor()
  const preview=await previewPreset(page)
  await preview.getByRole('button',{name:'Áp dụng thay đổi',exact:true}).click()
  await preview.waitFor({state:'hidden'})
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),compatible.image_prompt)
  assert.equal(await field(page,'Clip Prompt 2').inputValue(),'Preset second')
  assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
  await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).click()
  const save=page.getByRole('dialog',{name:'Kiểm tra thay đổi job nháp'})
  await save.getByRole('button',{name:'Lưu thay đổi',exact:true}).click();await save.waitFor({state:'hidden'})
  const updates=writes.filter(w=>w.path.endsWith('/draft-edit')&&w.method==='PATCH')
  assert.equal(updates.length,1)
  assert.equal(getPlan().image_prompt,compatible.image_prompt)
  assert.equal(getPlan().preset_id,preset.id)
  assert.deepEqual(getPlan().items,mappings)
  assert.equal(getPlan().kol_asset,null)
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})

test('UI-02.1: lost save response stays blocked and cancel reconciles the committed snapshot',async t=>{
  const {page,writes,getPlan,errors,unexpected}=await readyBatch(t)
  await page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).click()
  await field(page,'Prompt tạo ảnh').fill('Saved despite lost response')
  let submissions=0
  await page.route('**/api/production/input-batches/plan1/draft-edit',async route=>{
    if(route.request().method()!=='PATCH')return route.fallback()
    submissions++
    // The server committed but the response was lost. No retry is safe until read-back.
    getPlan().image_prompt='Saved despite lost response'
    getPlan().jobs.forEach(j=>{j.image_prompt=getPlan().image_prompt})
    getPlan().updated_at='committed-lost-response'
    return route.abort()
  })
  await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).click()
  const save=page.getByRole('dialog',{name:'Kiểm tra thay đổi job nháp'})
  await save.getByRole('button',{name:'Lưu thay đổi',exact:true}).click();await save.waitFor({state:'hidden'})
  assert.match(await page.getByRole('alert').innerText(),/Không xác nhận được việc lưu/)
  assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
  assert.equal(await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).isDisabled(),true)
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).click()
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).waitFor({state:'hidden'})
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Saved despite lost response')
  await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).click()
  const run=page.getByRole('dialog',{name:'Xác nhận chạy sản xuất'})
  await run.waitFor();await run.getByRole('button',{name:'Hủy',exact:true}).click()
  assert.equal(submissions,1)
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})


for(const status of [404,405,500,'network']) test(`UI-02.2: unavailable eligibility ${status} blocks draft actions, read-only refresh recovers`,async t=>{
  const {page,writes,getPlan,errors,unexpected}=await readyBatch(t)
  let broken=true,reads=0
  await page.route('**/api/production/input-batches/plan1/draft-edit',async route=>{
    assert.equal(route.request().method(),'GET')
    reads++
    if(!broken)return route.fallback()
    return status==='network'?route.abort():route.fulfill({status,json:{detail:'Not available'}})
  })
  await page.getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
  const alert=page.getByRole('alert')
  await alert.waitFor()
  assert.match(await alert.innerText(),status==='network'?/Không kết nối được agent/:new RegExp('HTTP '+status))
  assert.doesNotMatch(await alert.innerText(),/Không xác nhận được việc lưu/)
  for(const name of ['Chỉnh sửa kế hoạch','Kiểm tra & chạy sản xuất','Tạo ảnh hàng loạt'])assert.equal(await page.getByRole('button',{name,exact:true}).isDisabled(),true)
  broken=false
  await page.getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
  await alert.waitFor({state:'hidden'})
  await page.waitForFunction(()=>[...document.querySelectorAll('button')].some(b=>b.textContent==='Chỉnh sửa kế hoạch'&&!b.disabled))
  assert.equal(getPlan().jobs[0].status,'DRAFT')
  assert.ok(reads<=3,'no eligibility polling loop')
  assert.ok(!writes.some(w=>/draft-edit|execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})

test('UI-02.2: started evidence refresh locks editing with reason; normal status is compact',async t=>{
  const {page,writes,getPlan,errors,unexpected}=await readyBatch(t)
  await page.waitForFunction(()=>[...document.querySelectorAll('button')].some(b=>b.textContent==='Chỉnh sửa kế hoạch'&&!b.disabled))
  const primary=page.locator('.auto-batch-save-actions')
  assert.equal(await primary.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).count(),1)
  assert.equal(await primary.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).count(),1)
  assert.equal(await primary.getByRole('button',{name:'Làm mới trạng thái'}).count(),0)
  assert.equal(await page.locator('.production-notice[role=status]').count(),0)
  await screenshot(page,'draft-ready-compact')
  getPlan().jobs[0].status='PREPARING'
  await page.getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
  await page.getByText('Job đã bắt đầu sản xuất. Không thể sửa cấu hình của job này.',{exact:true}).waitFor()
  assert.equal(await primary.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).isDisabled(),true)
  assert.ok(!writes.some(w=>/draft-edit|execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})

test('UI-02.2: edit save reload uses persisted values and never starts generation',async t=>{
  const {page,writes,getPlan,errors,unexpected}=await readyBatch(t)
  await page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).click()
  await field(page,'Prompt tạo ảnh').fill('Persisted after page reload')
  await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).click()
  const save=page.getByRole('dialog',{name:'Kiểm tra thay đổi job nháp'})
  await save.getByRole('button',{name:'Lưu thay đổi',exact:true}).click();await save.waitFor({state:'hidden'})
  await page.reload()
  await page.waitForFunction(()=>[...document.querySelectorAll('button')].some(b=>b.textContent==='Chỉnh sửa kế hoạch'&&!b.disabled))
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),'Persisted after page reload')
  assert.equal(getPlan().jobs[0].image_prompt,'Persisted after page reload')
  await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).click()
  const run=page.getByRole('dialog',{name:'Xác nhận chạy sản xuất'})
  await run.waitFor();assert.match(await run.innerText(),/Omni 1.1 Flash/)
  await run.getByRole('button',{name:'Hủy',exact:true}).click()
  assert.equal(writes.filter(w=>w.path.endsWith('/draft-edit')&&w.method==='PATCH').length,1)
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})


for(const status of [404,422]) test(`UI-02.2: answered PATCH ${status} is specific, locked and never automatically replayed`,async t=>{
  const {page,writes,errors,unexpected}=await readyBatch(t)
  await page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).click()
  await field(page,'Prompt tạo ảnh').fill('Rejected edit')
  let patches=0
  await page.route('**/api/production/input-batches/plan1/draft-edit',async route=>{
    if(route.request().method()!=='PATCH')return route.fallback()
    patches++;return route.fulfill({status,json:{detail:'Rejected'}})
  })
  await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).click()
  const save=page.getByRole('dialog',{name:'Kiểm tra thay đổi job nháp'})
  await save.getByRole('button',{name:'Lưu thay đổi',exact:true}).click();await save.waitFor({state:'hidden'})
  const message=await page.getByRole('alert').innerText()
  assert.match(message,new RegExp('HTTP '+status))
  assert.doesNotMatch(message,/Không xác nhận được việc lưu/)
  assert.equal(await page.getByRole('button',{name:'Kiểm tra & chạy sản xuất',exact:true}).isDisabled(),true)
  await page.getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
  await page.getByRole('status').filter({hasText:'Đã cập nhật trạng thái.'}).waitFor()
  assert.equal(await page.getByRole('button',{name:'Lưu thay đổi',exact:true}).isDisabled(),true)
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).click()
  await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).waitFor({state:'hidden'})
  assert.equal(await field(page,'Prompt tạo ảnh').inputValue(),preset.image_prompt)
  assert.equal(patches,1)
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})


for(const mode of ['success','failure','lost-success','not-created','unknown']) test(`UI-02.3: draft receipt ${mode} reconciles without automatic resubmission`,async t=>{
  const {page,writes,getPlan,commitDrafts,errors,unexpected}=await setup(t,{restored:true})
  let posts=0, key
  await page.route('**/api/production/input-batches/plan1/materialize',async route=>{
    posts++;key=route.request().headers()['idempotency-key']
    if(mode==='success'||mode==='lost-success')commitDrafts()
    if(mode==='success')return route.fulfill({json:getPlan()})
    if(mode==='failure')return route.fulfill({status:422,json:{detail:'Upload at least one Ref A image.'}})
    return route.abort()
  })
  if(mode==='unknown')await page.route('**/api/production/input-batches/plan1/materialization-status',route=>posts?route.fulfill({json:{batch_id:'plan1',state:'UNKNOWN',batch:null}}):route.fallback())
  await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).click()
  const create=page.getByRole('dialog',{name:'Kiểm tra & tạo job nháp'})
  await create.getByRole('button',{name:'Tạo job nháp',exact:true}).click();await create.waitFor({state:'hidden'})
  assert.equal(posts,1);assert.equal(key,'production-materialize:plan1')
  if(mode==='failure') {
    assert.match(await page.getByRole('alert').innerText(),/Tạo job nháp thất bại.*422/)
    assert.equal(await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).isDisabled(),false)
  } else if(mode!=='success') {
    assert.match(await page.getByRole('alert').innerText(),/Chưa xác định được kết quả/)
    assert.equal(await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).isDisabled(),true)
    let releaseRefresh, refreshStarted
    if(mode==='not-created') {
      // Hold the read-only refresh deterministically: an earlier success notice
      // can still be visible while this new request is in flight.
      let started
      refreshStarted=new Promise(resolve=>{started=resolve})
      const gate=new Promise(resolve=>{releaseRefresh=resolve})
      t.after(()=>releaseRefresh?.())
      await page.route('**/api/production/input-batches/plan1',async route=>{
        started();await gate;return route.fallback()
      })
    }
    await page.getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
    if(mode==='lost-success') {
      await page.getByRole('status').filter({hasText:'Job nháp đã tạo.'}).waitFor()
      await page.getByRole('button',{name:'Chỉnh sửa kế hoạch',exact:true}).click()
      await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).click()
      await page.getByRole('button',{name:'Hủy chỉnh sửa',exact:true}).waitFor({state:'hidden'})
      assert.equal(getPlan().jobs.length,1)
    } else if(mode==='not-created') {
      await refreshStarted
      await page.getByRole('status').filter({hasText:'Agent xác nhận chưa tạo job nháp'}).waitFor()
      const draftButton=page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true})
      assert.equal(await draftButton.isDisabled(),true,'an old notice must not unlock an in-flight refresh')
      releaseRefresh()
      // Wait for the actual outcome, not a success notice from a previous GET.
      await draftButton.and(page.locator(':enabled')).waitFor()
      assert.equal(await draftButton.isDisabled(),false)
      assert.equal(getPlan().jobs.length,0)
    } else {
      await page.getByRole('alert').filter({hasText:'Chưa đối soát được'}).waitFor()
      assert.equal(await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).isDisabled(),true)
      await page.reload()
      await page.getByRole('alert').filter({hasText:'Chưa đối soát được'}).waitFor()
      assert.equal(await page.getByRole('button',{name:'Xác nhận tạo job nháp',exact:true}).isDisabled(),true)
    }
  } else {
    await page.getByRole('heading',{name:'Trạng thái từng job'}).waitFor()
    assert.equal(getPlan().jobs.length,1)
  }
  assert.equal(posts,1,'refresh/reload must never retry POST')
  assert.ok(!writes.some(w=>/execute|requests|\/run/.test(w.path)))
  assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[])
})
