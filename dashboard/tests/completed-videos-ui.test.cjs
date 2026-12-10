/* UI-04B: real built frontend; APIs, sockets and media are mocked. No backend calls. */
const { test, before, after } = require('node:test')
const assert = require('node:assert/strict')
const { spawn, execFileSync } = require('node:child_process')
const path = require('node:path')
const fs = require('node:fs')
const Module = require('node:module')
const ts = require('typescript')
const { chromium } = require('playwright')
const helperPath = path.resolve(__dirname, '../src/production/completedVideoHelpers.ts')
const compiled = new Module(helperPath)
compiled._compile(ts.transpileModule(fs.readFileSync(helperPath, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText, helperPath)
const { completedFinalURL, downloadName } = compiled.exports
const origin = 'http://127.0.0.1:4175'
const uuid = n => `10000000-0000-4000-8000-${String(n).padStart(12, '0')}`
const makeJob = n => ({ id: uuid(n), name: n === 1 ? 'Bình gốm buổi sáng' : `Video sản phẩm ${n}`, status: 'COMPLETED', created_at: '2026-10-10T09:00:00Z', orientation: 'VERTICAL', final_video: { id: uuid(1000 + n), job_id: uuid(n), kind: 'FINAL_VIDEO', status: 'COMPLETED', download_status: 'COMPLETED', file_url: `/api/production/assets/${uuid(1000 + n)}/file`, metadata: {} } })
// Archived completed results must remain searchable/playable under UI-05B.4.
const rows = Array.from({ length: 129 }, (_, i) => makeJob(i + 1))
rows[0].archived_at = '2026-10-13T01:00:00Z'
const batches = Array.from({ length: 21 }, (_, i) => ({ id: uuid(500 + i), name: i ? `Lô sản phẩm ${i + 1}` : 'Gốm mùa thu', items: [{ job_id: rows[i].id }], jobs: [rows[i]] }))
let server, video, thumbnail, portrait
before(async () => {
  // Synthetic 1-second MP4 in memory; no production media is used or modified.
  video = execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=160x90:r=1', '-t', '1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'], { windowsHide: true })
  portrait = execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=90x160:r=1', '-t', '1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'], { windowsHide: true })
  thumbnail = execFileSync('ffmpeg', ['-v','error','-f','lavfi','-i','color=blue:s=90x160','-frames:v','1','-f','image2pipe','-vcodec','mjpeg','pipe:1'], {windowsHide:true})
  server = spawn(process.execPath, [path.resolve(__dirname, '../node_modules/vite/bin/vite.js'), 'preview', '--host', '127.0.0.1', '--port', '4175', '--strictPort'], { cwd: path.resolve(__dirname, '..'), stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true })
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Preview server did not start')), 15000)
    server.once('error', e => { clearTimeout(timer); reject(e) })
    server.once('exit', code => { clearTimeout(timer); reject(new Error(`Preview exit ${code}`)) })
    server.stdout.on('data', data => { if (data.toString().includes('127.0.0.1:4175')) { clearTimeout(timer); resolve() } })
  })
})
after(() => server?.kill())
async function setup(t, options = {}) {
  const browser = await chromium.launch({ channel: 'chrome', headless: true })
  t.after(() => browser.close())
  const context = await browser.newContext({ viewport: { width: 1500, height: 1100 }, serviceWorkers: 'block', acceptDownloads: true })
  const writes = [], external = [], errors = [], reads = [], media = [], thumbnails = []
  let release, fail = !!options.fail
  const gate = options.hold ? new Promise(resolve => { release = resolve }) : Promise.resolve()
  t.after(() => release?.())
  await context.routeWebSocket('**/*', () => {})
  await context.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url()), p = url.pathname
    if (url.origin !== origin) { external.push(url.origin); return route.abort() }
    if (!p.startsWith('/api/') && p !== '/health' && p !== '/ws') return route.continue()
    if (req.method() !== 'GET') { writes.push(p); return route.abort() }
    reads.push(url.pathname + url.search)
    if (p.endsWith('/thumbnail')) {
      thumbnails.push(p)
      return options.thumbnailFail ? route.fulfill({status:404,json:{detail:'Thumbnail unavailable.'}}) : route.fulfill({contentType:'image/jpeg',body:thumbnail})
    }
    if (p.includes('/assets/')) {
      const clip = options.landscapeVideo ? video : portrait
      media.push({ path: p, search: url.search, range: req.headers().range })
      if (options.mediaStatus) return route.fulfill({ status: options.mediaStatus, json: { detail: 'fixture error' } })
      if (options.invalidMedia) return route.fulfill({ contentType: 'text/html', body: 'not a video' })
      if (url.searchParams.has('download')) return route.fulfill({ contentType: 'video/mp4', body: clip, headers: { 'Content-Disposition': 'attachment; filename="fixture.mp4"' } })
      const match = /bytes=(\d+)-(\d*)/.exec(req.headers().range || '')
      if (match) {
        const start = Number(match[1]), end = Math.min(match[2] ? Number(match[2]) : clip.length - 1, clip.length - 1)
        return route.fulfill({ status: 206, contentType: 'video/mp4', body: clip.subarray(start, end + 1), headers: { 'Content-Range': `bytes ${start}-${end}/${clip.length}`, 'Accept-Ranges': 'bytes' } })
      }
      return route.fulfill({ contentType: 'video/mp4', body: clip })
    }
    if (p === '/api/production/jobs') {
      await gate
      if (fail) return route.fulfill({ status: 503, json: { detail: 'fixture offline' } })
      assert.equal(url.searchParams.get('status'), 'COMPLETED')
      assert.equal(url.searchParams.get('include_archived_completed'), 'true')
      assert.equal(url.searchParams.get('limit'), '12')
      const q = (url.searchParams.get('search') || '').toLowerCase(), offset = Number(url.searchParams.get('offset'))
      const jobs = (options.jobs || rows).filter(j => j.name.toLowerCase().includes(q))
      return route.fulfill({ json: jobs.slice(offset, offset + 12) })
    }
    if (p === '/api/production/input-batches') {
      if (options.batchFail) return route.fulfill({ status: 503, json: {} })
      const offset = Number(url.searchParams.get('offset'))
      return route.fulfill({ json: batches.slice(offset, offset + 20) })
    }
    if (p.startsWith('/api/production/input-batches/')) return route.fulfill({ json: batches.find(b => p.endsWith(b.id)) })
    if (p.includes('health') || p.endsWith('/status')) return route.fulfill({ json: { extension_connected: true, ws: { flow_url_supported: true }, workers: [] } })
    return route.fulfill({ json: [] })
  })
  const page = await context.newPage()
  page.on('pageerror', e => errors.push(e.message))
  await page.goto(origin + '/production/completed' + (options.query || ''))
  await page.getByRole('heading', { name: 'Video hoàn thành', exact: true }).waitFor()
  t.after(() => { assert.deepEqual(writes, []); assert.deepEqual(external, []); assert.deepEqual(errors, []) })
  return { page, reads, media, thumbnails, release, recover: () => { fail = false } }
}
const card = (page, name) => page.locator('.completed-card').filter({ has: page.getByRole('heading', { name, exact: true }) })

test('final association fails closed for missing, cross-job, remote and non-final assets', () => {
  const job = makeJob(1)
  assert.equal(completedFinalURL(job), job.final_video.file_url)
  for (const patch of [{ job_id: uuid(99) }, { kind: 'CLIP' }, { status: 'PENDING' }, { download_status: 'FAILED' }, { file_url: 'https://example.org/signed?token=secret' }, { id: 'bad' }]) assert.equal(completedFinalURL({ ...job, final_video: { ...job.final_video, ...patch } }), null)
  assert.equal(completedFinalURL({ ...job, final_video: null }), null)
  assert.equal(completedFinalURL({ ...job, archived_at: 'now' }), job.final_video.file_url)
  assert.equal(completedFinalURL({ ...job, status: 'FAILED' }), null)
  assert.equal(downloadName('Bình gốm buổi sáng'), 'binh-gom-buoi-sang.mp4')
})

test('paginated browsing/search does not preload videos and can enumerate older jobs beyond 100', async t => {
  const { page, reads, media } = await setup(t, { query: '?page=9' })
  await page.getByRole('heading', { name: 'Video sản phẩm 109', exact: true }).waitFor()
  assert.equal(await page.locator('.completed-card').count(), 12)
  assert.match(await page.locator('.completed-scope').first().innerText(), /không phải tổng lịch sử/)
  await page.getByRole('button', { name: 'Trang sau', exact: true }).click()
  await page.getByRole('heading', { name: 'Video sản phẩm 129', exact: true }).waitFor()
  assert.equal(await page.getByRole('button', { name: 'Trang sau' }).isDisabled(), true)
  await page.getByRole('searchbox').fill('Bình gốm')
  await page.getByRole('button', { name: 'Tìm kiếm' }).click()
  await page.getByRole('heading', { name: rows[0].name }).waitFor()
  assert.equal(await page.locator('.completed-card').count(), 1)
  assert.ok(reads.some(p => p.includes('offset=108')))
  assert.equal(await page.locator('video').count(), 0)
  assert.deepEqual(media, [])
})

test('Auto Batch filter and links use exact persisted job relationships; older batches are loadable', async t => {
  const { page, media } = await setup(t)
  await page.getByRole('heading', { name: rows[0].name }).waitFor()
  await page.getByLabel('Lô Auto Batch').selectOption(batches[0].id)
  await page.getByRole('link', { name: 'Mở lô Gốm mùa thu →' }).waitFor()
  assert.equal(await page.locator('.completed-card').count(), 1)
  assert.equal(await card(page, rows[0].name).getByRole('link', { name: 'Gốm mùa thu' }).getAttribute('href'), `/production/bulk/auto?plan=${batches[0].id}`)
  await page.getByRole('button', { name: 'Thêm lô cũ' }).click()
  await page.getByLabel('Lô Auto Batch').selectOption(batches[20].id)
  await page.getByRole('heading', { name: rows[20].name }).waitFor()
  assert.equal(await page.locator('.completed-card').count(), 1)
  assert.deepEqual(media, [])
})

test('preview and download belong to selected final; download bytes and filename are correct', async t => {
  const { page, media } = await setup(t, { jobs: [rows[0]] })
  const item = card(page, rows[0].name)
  await item.waitFor()
  assert.deepEqual(media, [])
  await item.getByRole('button', { name: 'Xem video' }).click()
  await page.getByRole('dialog').waitFor()
  await page.waitForFunction(() => document.querySelector('video')?.readyState >= 1)
  const player = page.locator('video')
  assert.equal(await player.getAttribute('src'), rows[0].final_video.file_url)
  assert.equal(await player.getAttribute('autoplay'), null)
  assert.equal(await player.getAttribute('preload'), 'metadata')
  await page.getByRole('button', { name: 'Close', exact: true }).click()
  assert.equal(await page.locator('video').count(), 0)
  const received = page.waitForEvent('download')
  await item.getByRole('button', { name: 'Tải MP4' }).click()
  const download = await received
  assert.equal(download.suggestedFilename(), 'binh-gom-buoi-sang.mp4')
  assert.deepEqual(fs.readFileSync(await download.path()), portrait)
  assert.ok(media.some(m => m.range === 'bytes=0-0'))
  assert.ok(media.some(m => m.search === '?download=true'))
  assert.ok(media.every(m => m.path === rows[0].final_video.file_url))
})

for (const status of [404, 403, 503]) test(`HTTP ${status} is a media error, with no broken player or false download`, async t => {
  const { page } = await setup(t, { jobs: [rows[0]], mediaStatus: status })
  const item = card(page, rows[0].name)
  await item.getByRole('button', { name: 'Xem video' }).click()
  await item.getByRole('alert').waitFor()
  assert.equal(await page.locator('video').count(), 0)
  await item.getByRole('button', { name: 'Tải MP4' }).click()
  await item.getByRole('alert').waitFor()
  assert.equal(await item.getByText('Đã chuyển MP4 cho trình duyệt tải xuống.').count(), 0)
})

test('missing final metadata is truthful and cannot request media; mock screenshots and responsive layout', async t => {
  const missing = { ...makeJob(3), final_video: null }
  const { page, media } = await setup(t, { jobs: [rows[0], rows[1], missing] })
  await card(page, missing.name).waitFor()
  assert.equal(await card(page, missing.name).getByRole('button', { name: 'Xem video' }).isDisabled(), true)
  assert.equal(await card(page, missing.name).getByRole('button', { name: 'Tải MP4' }).isDisabled(), true)
  const target = path.resolve(__dirname, '../../output/ui-04b')
  fs.mkdirSync(target, { recursive: true })
  await page.screenshot({ path: path.join(target, 'completed-desktop.png') })
  await page.setViewportSize({ width: 390, height: 900 })
  await page.screenshot({ path: path.join(target, 'completed-narrow.png') })
  assert.equal(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth + 1), true)
  assert.deepEqual(await page.locator('.completed-library *').evaluateAll(nodes => nodes.filter(el => ['auto', 'scroll'].includes(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight).map(el => el.className)), [])
  assert.ok(await page.locator('.completed-library').evaluate(el => el.getBoundingClientRect().right <= innerWidth))
  assert.deepEqual(media, [])
})

test('loading, empty and API failure remain distinct; refresh recovers without mutations', async t => {
  const { page, release, recover, media } = await setup(t, { hold: true, fail: true, jobs: [] })
  await page.getByText('Đang tải video hoàn thành…').waitFor()
  assert.equal(await page.getByRole('heading', { name: 'Chưa có video hoàn thành' }).count(), 0)
  release()
  await page.getByRole('alert').waitFor()
  assert.equal(await page.getByRole('heading', { name: 'Chưa có video hoàn thành' }).count(), 0)
  recover()
  await page.getByRole('button', { name: 'Thử lại', exact: true }).click()
  await page.getByRole('heading', { name: 'Chưa có video hoàn thành' }).waitFor()
  assert.deepEqual(media, [])
})

test('batch API failure never hides independently loaded videos', async t => {
  const { page } = await setup(t, { batchFail: true, jobs: [rows[0]] })
  await page.getByRole('heading', { name: rows[0].name }).waitFor()
  await page.getByText('Chưa tải được thông tin lô.', { exact: false }).waitFor()
  assert.equal(await page.locator('.completed-card').count(), 1)
})


test('non-MP4 response cannot be previewed or treated as a completed download', async t => {
  const { page } = await setup(t, { jobs: [rows[0]], invalidMedia: true })
  const item = card(page, rows[0].name)
  await item.getByRole('button', { name: 'Xem video' }).click()
  await item.getByText('Phản hồi không phải file MP4 hợp lệ.').waitFor()
  assert.equal(await page.locator('video').count(), 0)
  await item.getByRole('button', { name: 'Tải MP4' }).click()
  await item.getByText('Phản hồi không phải file MP4 hợp lệ.').waitFor()
  assert.equal(await item.getByText('Đã chuyển MP4 cho trình duyệt tải xuống.').count(), 0)
})


test('real thumbnail bytes render lazily with correct asset URLs and undistorted portrait; reload and old archived jobs supported', async t => {
  const {page, media, thumbnails} = await setup(t, {jobs:rows.slice(0,2)})
  const first = card(page, rows[0].name).locator('img.completed-thumbnail')
  await first.waitFor()
  await page.waitForFunction(() => [...document.querySelectorAll('img.completed-thumbnail')].every(img => img.complete && img.naturalWidth > 0))
  assert.equal(await first.getAttribute('src'), rows[0].final_video.file_url.replace('/file','/thumbnail'))
  assert.equal(await first.evaluate(img => getComputedStyle(img).objectFit), 'contain')
  assert.equal(await first.evaluate(img => img.naturalWidth/img.naturalHeight), 9/16)
  assert.equal(await first.getAttribute('loading'), 'lazy')
  assert.equal(await first.evaluate(img => getComputedStyle(img).opacity), '1')
  assert.equal(await card(page,rows[1].name).locator('img').getAttribute('src'), rows[1].final_video.file_url.replace('/file','/thumbnail'))
  assert.equal(new Set(thumbnails).size, 2)
  assert.deepEqual(media, []) // Thumbnails never preload MP4.
  await page.reload()
  await page.waitForFunction(() => document.querySelector('img.completed-thumbnail')?.naturalWidth > 0)
  assert.equal(await first.getAttribute('src'), rows[0].final_video.file_url.replace('/file','/thumbnail'))
  await page.setViewportSize({width:390,height:844})
  assert.equal(await first.evaluate(img => getComputedStyle(img).objectFit), 'contain')
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
})

test('thumbnail failure leaves fallback and does not block playback or download', async t => {
  const {page, media} = await setup(t, {jobs:[rows[0]],thumbnailFail:true})
  const item = card(page,rows[0].name)
  await item.getByText('Chưa có ảnh xem trước',{exact:true}).waitFor()
  assert.equal(await item.locator('img').count(),0)
  assert.deepEqual(media,[])
  await item.getByRole('button',{name:'Xem video',exact:true}).click()
  await page.getByRole('dialog').locator('video').waitFor()
  await page.keyboard.press('Escape')
  const downloading = page.waitForEvent('download')
  await item.getByRole('button',{name:'Tải MP4',exact:true}).click()
  assert.ok((await downloading).suggestedFilename().endsWith('.mp4'))
})

const box = (page, selector) => page.locator(selector).evaluate(el => { const r = el.getBoundingClientRect(); return { w: r.width, h: r.height } })
for (const [name, options, ratio] of [['portrait 9:16', {}, 9 / 16], ['landscape 16:9', { landscapeVideo: true }, 16 / 9]]) for (const viewport of [{ width: 1500, height: 1100 }, { width: 390, height: 700 }])
  test(`${name} player fits the real video ratio without side bars at ${viewport.width}px`, async t => {
    const { page } = await setup(t, { jobs: [rows[0]], ...options })
    await page.setViewportSize(viewport)
    await card(page, rows[0].name).getByRole('button', { name: 'Xem video', exact: true }).click()
    await page.getByRole('dialog').waitFor()
    await page.waitForFunction(() => document.querySelector('video')?.videoWidth > 0)
    await page.waitForFunction(() => document.querySelector('.completed-preview')?.style.getPropertyValue('--preview-ratio'))  // ratio taken from the video's own metadata
    const v = await box(page, 'video'), d = await box(page, '.completed-preview')
    assert.ok(Math.abs(v.w / v.h - ratio) < 0.02, `video box ${v.w}x${v.h} must follow ${ratio}`)   // not stretched or cropped
    assert.ok(v.h <= viewport.height * 0.65 + 1 && d.h <= viewport.height && d.w <= viewport.width)  // fits the viewport
    assert.ok(d.w - v.w <= 34, `dialog ${d.w} must hug the video ${v.w}`)                             // no wide black sidebars
    assert.equal(await page.locator('video').getAttribute('controls'), '')
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  })

test('portrait thumbnail card uses a blurred backdrop of the same image over the uncropped foreground', async t => {
  const { page, thumbnails } = await setup(t, { jobs: [rows[0]] })
  const item = card(page, rows[0].name)
  await item.locator('.completed-thumbnail-backdrop').waitFor()
  const img = item.locator('img.completed-thumbnail')
  assert.equal(await img.evaluate(el => getComputedStyle(el).objectFit), 'contain')                  // foreground never cropped
  assert.equal(await img.evaluate(el => el.naturalWidth / el.naturalHeight), 9 / 16)
  const back = await item.locator('.completed-thumbnail-backdrop').evaluate(el => ({ filter: getComputedStyle(el).filter, image: getComputedStyle(el).backgroundImage, hidden: el.getAttribute('aria-hidden') }))
  assert.match(back.filter, /blur/); assert.ok(back.image.includes('/thumbnail')); assert.equal(back.hidden, 'true')
  assert.equal(new Set(thumbnails).size, 1)                                                           // same URL, no extra asset
  assert.equal(await item.locator('img').count(), 1)
})
