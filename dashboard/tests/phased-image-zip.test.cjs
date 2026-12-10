/* "Tải ảnh đã chọn": one GET-built ZIP, exactly the in-use image per product. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')
const resolve = Module._resolveFilename
Module._resolveFilename = function (name, ...args) { return resolve.call(this, name.startsWith('@/') ? path.resolve(__dirname, '../src', name.slice(2)) : name, ...args) }
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (m, filename) => m._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText, filename)
require.extensions['.css'] = () => {}
const { phasedAPI } = require('../src/production/api.ts')
const read = name => fs.readFileSync(path.join(__dirname, '../src/production', name), 'utf8')

test('the image tab mounts the ZIP download button with a live count and a zipping guard', () => {
  const image = read('PhasedImageReview.tsx')
  assert.ok(image.includes('`Tải ảnh đã chọn (${downloadable.length})`'), 'label with live count')
  assert.ok(image.includes('disabled={disabled || zipping || downloadable.length === 0}'), 'disabled while zipping or nothing to download')
  assert.ok(image.includes('Đang tải ảnh…'), 'in-flight label')
  // Only the in-use image counts; other versions are never fetched.
  assert.ok(image.includes('entry.selected_asset_id'), 'downloadable = ticked products with an in-use image')
  assert.ok(image.includes('Đã tải ZIP gồm ${downloadable.length} ảnh.'), 'notice uses the shared selection count')
  // One click = one request: a second click while zipping is ignored.
  assert.ok(image.includes('zippingRef.current'), 'duplicate-download guard')
  assert.ok(image.includes('phasedAPI.zipImages('), 'reuses the shared API client')
})

test('one job selection drives ZIP and filters video through the existing guard', () => {
  const image = read('PhasedImageReview.tsx')
  assert.ok(!image.includes('zipSelected') && !image.includes('toggleZip'), 'no second selection state')
  assert.equal((image.match(/className="phased-select-all"/g) || []).length, 1)
  assert.equal((image.match(/type="checkbox"/g) || []).length, 3, 'select-all, one checkbox per job, and upload confirmation')
  assert.ok(image.includes('const selectable = !!entry.selected_asset_id'))
  assert.ok(image.includes('setSelected(allSelected ? new Set() : new Set(selectableIds))'))
  const videoBody = image.slice(image.indexOf('async function startVideos'), image.indexOf('async function chooseVersion'))
  assert.ok(videoBody.includes('selected.has(entry.job_id) && eligibleForVideo(entry, hybrid)'), 'continue uses selected')
  assert.ok(image.includes('entry => selected.has(entry.job_id) && entry.selected_asset_id'), 'ZIP uses the same set')
  const zipBody = image.slice(image.indexOf('async function downloadSelected'), image.indexOf('if (!review) return <section'))
  assert.ok(zipBody.includes('downloadable.map(entry => entry.job_id)'), 'zip download uses downloadable')
})

// Handler-level render, matching hybrid-continue.test.cjs. Pause has separate
// real-hook tests; this harness supplies its snapshot without a React dispatcher.
const imageFile = path.join(__dirname, '../src/production/PhasedImageReview.tsx')
const imageSource = fs.readFileSync(imageFile, 'utf8')
const stateIndex = name => (imageSource.slice(0, imageSource.indexOf(`const [${name}, `)).match(/\buseState[<(]/g) || []).length
const nodes = node => !node || typeof node !== 'object' ? [] : Array.isArray(node)
  ? node.flatMap(nodes) : [node, ...nodes(node.props?.children)]
const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve)) }
function fixture(mode, count = 41) {
  return { batch_id: 'B', review_mode: mode, total: count, counts: { READY: count, GENERATING: 0, NOT_STARTED: 0, WAITING: 0, REGENERATING: 0, FAILED: 0, UNKNOWN: 0 },
    can_continue: true, eligible_count: 1, items: Array.from({ length: count }, (_,i) => ({
      job_id: `j${i}`, position: i + 1, name: `Job ${i}`, original_filename: `${i}.png`,
      job_status: i === count - 1 ? 'DRAFT' : 'COMPLETED', image_state: 'READY',
      selected_asset_id: `a${i}-v1`, current_asset_id: `a${i}-v2`, selection: 'MANUAL',
      ready_for_video: i === count - 1, clips_started: i !== count - 1,
      clips_completed: i === count - 1 ? 0 : 2, clips_total: 2,
      clip_state: i === count - 1 ? 'NOT_STARTED' : 'READY', auto_count: 0,
      versions: [1, 2].map(v => ({ asset_id: `a${i}-v${v}`, version: v, status: 'READY', preview_url: `/asset/${i}/v${v}` })),
    })) }
}
function gallery(review, pause = { videoPaused: false }, props = {}) {
  const values = { [stateIndex('review')]: review }, refs = [], effects = []
  let s, r
  const hooks = {
    useState(initial) { const i = s++; if (!(i in values)) values[i] = initial; return [values[i], next => { values[i] = typeof next === 'function' ? next(values[i]) : next }] },
    useRef(initial) { return refs[r++] ||= { current: initial } },
    useEffect(fn, deps) { effects.push({ fn, deps }) }, useCallback: fn => fn,
  }
  const mod = { exports: {} }, localRequire = Module.createRequire(imageFile)
  const compiled = ts.transpileModule(imageSource, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText
  new Function('require', 'module', 'exports', compiled)(name => name === 'react' ? hooks
    : name === './PhasedPauseControls' ? { usePhasedPauseState: () => pause, PhasedPauseButton: () => null } : localRequire(name), mod, mod.exports)
  const render = () => { s = 0; r = 0; effects.length = 0; return nodes(mod.exports.PhasedImageReview({ batchId: 'B', orientation: 'VERTICAL', locked: false, ...props })) }
  return {
    values, render,
    tick(i) { const boxes = render().filter(n => n.type === 'input' && n.props.type === 'checkbox'); assert.equal(boxes[i].props.disabled, false); boxes[i].props.onChange() },
    button(prefix) { return render().find(n => typeof n.props?.children === 'string' && n.props.children.startsWith(prefix)) },
    prune() { render(); effects.find(e => e.deps?.length === 1 && e.deps[0] === values[stateIndex('review')]).fn() },
    resetBatch() { render(); effects.find(e => e.fn.toString().includes('setSelected(new Set())')).fn() },
  }
}

test('single and bulk uploads default to using the new image, honor opt-out, and refresh the card', async t => {
  const review = fixture('HYBRID', 1)
  const item = review.items[0]
  item.can_upload_manual = true
  const view = gallery(review, { videoPaused: false }, { muse: true })
  const saved = { createImageBitmap: global.createImageBitmap, fetch: global.fetch }
  t.after(() => Object.assign(global, saved))
  global.createImageBitmap = async () => ({ width: 90, height: 160, close() {} })
  const requests = []
  global.fetch = async (url, options) => {
    const query = new URL(url, 'http://test').searchParams
    assert.equal(options.method, 'POST')
    requests.push(query.get('use_immediately'))
    const useNow = requests.at(-1) === 'true'
    const next = structuredClone(view.values[stateIndex('review')])
    const entry = next.items[0]
    const version = entry.versions.length + 1
    const asset = `a0-v${version}`
    entry.current_asset_id = asset
    entry.versions.push({ asset_id: asset, version, status: 'READY', preview_url: `/asset/0/v${version}`, history_only: !useNow })
    if (useNow) {
      entry.selected_asset_id = asset
      entry.ai_export_stale = true
    }
    return { ok: true, json: async () => next }
  }
  const checkbox = () => view.render().find(node => node.type === 'label' && node.props.children.includes('Dùng ngay ảnh vừa tải')).props.children[0]
  const cardAsset = () => view.render().find(node => node.props.alt === 'Ảnh #01').props.version.asset_id
  const pick = async (multiple) => {
    const input = view.render().find(node => node.type === 'input' && node.props.type === 'file' && !!node.props.multiple === multiple)
    input.props.onChange({ target: { files: [new File(['PNG'], '#01.png', { type: 'image/png' })], value: 'file' } })
    await flush()
  }
  const confirm = () => view.render().find(node => node.props.children === 'Xác nhận tải ảnh' && typeof node.props.onClick === 'function')
  view.render().find(node => node.props.children === 'Tải ảnh tay').props.onClick()
  await pick(false)
  assert.equal(checkbox().props.checked, true)
  assert.deepEqual(requests, [], 'file picker only opens confirmation')
  confirm().props.onClick()
  await flush()
  assert.deepEqual(requests, ['true'])
  assert.equal(cardAsset(), 'a0-v3')
  assert.ok(view.render().some(node => node.props.children === 'Ảnh đã đổi — hãy xuất lại gói ảnh cho AI'))

  await pick(true)
  assert.equal(checkbox().props.checked, true)
  checkbox().props.onChange({ target: { checked: false } })
  assert.equal(checkbox().props.checked, false)
  confirm().props.onClick()
  await flush()
  assert.deepEqual(requests, ['true', 'false'])
  assert.equal(cardAsset(), 'a0-v3')
  await pick(true)
  assert.equal(checkbox().props.checked, true, 'new dialog resets checkbox')
})

for (const mode of ['PHASED', 'HYBRID']) {
  test(`${mode}: manual 1–3, completed-only, mixed and all 41 use one selection`, async () => {
    const review = fixture(mode), view = gallery(review)
    assert.equal(view.render().filter(n => n.type === 'input' && n.props.type === 'checkbox').length, 42)
    for (let n = 1; n <= 3; n++) {
      view.tick(n)
      assert.equal(view.button('Tải ảnh đã chọn').props.children, `Tải ảnh đã chọn (${n})`)
      assert.equal(view.button('Tải ảnh đã chọn').props.disabled, false)
      assert.equal(view.button('Tiếp tục').props.disabled, true, 'completed jobs never enable video')
    }
    view.tick(41)
    assert.equal(view.button('Tải ảnh đã chọn').props.children, 'Tải ảnh đã chọn (4)')
    assert.equal(view.button('Tiếp tục').props.children, 'Tiếp tục tạo video cho 1 sản phẩm')
    view.tick(0)
    assert.equal(view.button('Tải ảnh đã chọn').props.children, 'Tải ảnh đã chọn (41)')
    assert.equal(view.button('Tiếp tục').props.children, 'Tiếp tục tạo video cho 1 sản phẩm')
    const old = { fetch: global.fetch, document: global.document }, calls = [], saved = []
    const filename = 'Ảnh đã chọn - Lô thử - 41 ảnh - 02-12 14h30.zip'
    global.fetch = async (url, options) => {
      calls.push({ url, method: options?.method || 'GET', body: options?.body && JSON.parse(options.body) })
      if (url.includes('/images/zip')) return { ok: true, headers: new Headers({
        'Content-Disposition': `attachment; filename="selected.zip"; filename*=UTF-8''${encodeURIComponent(filename)}`,
      }), blob: async () => new Blob(['ZIP']) }
      return { ok: true, json: async () => url.endsWith('/vids/start') ? { groups: [] } : review }
    }
    global.document = { createElement: () => ({ click() { saved.push(this.download) }, remove() {} }), body: { appendChild() {} } }
    try {
      view.button('Tải ảnh đã chọn').props.onClick(); await flush()
      assert.deepEqual(saved, [filename])
      assert.equal(calls[0].method, 'GET')
      assert.equal(calls[0].url.split('?job_ids=')[1], review.items.map(i => i.job_id).join(','))
      assert.equal(calls.length, 1, 'selection and ZIP never submit generation')
      view.button('Tiếp tục').props.onClick(); await flush()
      assert.deepEqual(calls[1].body.job_ids, ['j40'], 'only the eligible job reaches the mocked endpoint')
      assert.equal(calls[1].url, `/api/production/input-batches/B/${mode === 'HYBRID' ? 'vids/start' : 'phased/continue-clips'}`)
    } finally { global.fetch = old.fetch; global.document = old.document }
  })
}

test('selection follows in-use images across refresh, never video eligibility', () => {
  const review = fixture('PHASED', 3), view = gallery(review)
  view.tick(0)
  review.items[2].ready_for_video = false
  view.prune()
  assert.equal(view.button('Tải ảnh đã chọn').props.children, 'Tải ảnh đã chọn (3)')
  assert.equal(view.button('Tiếp tục').props.disabled, true)
  review.items[0].selected_asset_id = null
  view.prune()
  assert.deepEqual([...view.values[stateIndex('selected')]], ['j1', 'j2'])
  assert.equal(view.render().filter(n => n.type === 'input' && n.props.type === 'checkbox')[1].props.disabled, true)
  view.resetBatch()
  assert.equal(view.button('Tải ảnh đã chọn').props.disabled, true)
})

for (const mode of ['PHASED', 'HYBRID']) {
  test(`${mode}: all 41 completed jobs remain downloadable and cannot submit video`, async () => {
    const review = fixture(mode)
    Object.assign(review.items[40], { job_status: 'COMPLETED', ready_for_video: false, clips_completed: 2, clip_state: 'READY' })
    const view = gallery(review), old = global.fetch, calls = []
    global.fetch = async (...args) => { calls.push(args); throw new Error('unexpected request') }
    try {
      view.tick(0)
      assert.equal(view.button('Tải ảnh đã chọn').props.children, 'Tải ảnh đã chọn (41)')
      assert.equal(view.button('Tải ảnh đã chọn').props.disabled, false)
      assert.equal(view.button('Tiếp tục').props.disabled, true)
      view.button('Tiếp tục').props.onClick(); await flush()
      assert.deepEqual(calls, [], 'the handler also rejects completed-only selection')
    } finally { global.fetch = old }
  })

  test(`${mode}: mixed jobs count only selected eligible videos and show partial selection`, async () => {
    const review = fixture(mode, 4)
    Object.assign(review.items[1], { job_status: 'DRAFT', ready_for_video: true, clips_completed: 0, clip_state: 'NOT_STARTED' })
    const view = gallery(review)
    view.tick(1); view.tick(2)
    assert.equal(view.button('Tải ảnh đã chọn').props.children, 'Tải ảnh đã chọn (2)')
    assert.equal(view.button('Tiếp tục').props.children, 'Tiếp tục tạo video cho 1 sản phẩm')
    const all = view.render().find(n => n.type === 'input' && n.props.type === 'checkbox'), ref = {}
    all.props.ref(ref)
    assert.equal(all.props.checked, false)
    assert.equal(ref.indeterminate, true)
    view.tick(4)
    assert.equal(view.button('Tải ảnh đã chọn').props.children, 'Tải ảnh đã chọn (3)')
    assert.equal(view.button('Tiếp tục').props.children, 'Tiếp tục tạo video cho 2 sản phẩm')
    view.tick(0)
    assert.equal(view.button('Tải ảnh đã chọn').props.children, 'Tải ảnh đã chọn (4)')
    assert.equal(view.button('Tiếp tục').props.children, 'Tiếp tục tạo video cho 2 sản phẩm')
    const old = global.fetch, calls = []
    global.fetch = async (url, options) => {
      calls.push({ url, method: options?.method || 'GET', body: options?.body && JSON.parse(options.body) })
      return { ok: true, json: async () => url.endsWith('/vids/start') ? { groups: [] } : review }
    }
    try {
      view.button('Tiếp tục').props.onClick(); await flush()
      const posts = calls.filter(c => c.method === 'POST')
      assert.equal(posts.length, 1, 'one mixed selection submits once')
      assert.deepEqual(posts[0].body.job_ids, ['j1', 'j3'], 'completed jobs never enter the payload')
    } finally { global.fetch = old }
    // HYBRID clears selection after success; PHASED retains it until refresh.
    if (!view.render().find(n => n.type === 'input' && n.props.type === 'checkbox').props.checked) view.tick(0)
    view.tick(0)
    assert.equal(view.button('Tải ảnh đã chọn').props.disabled, true)
    assert.equal(view.button('Tiếp tục').props.disabled, true)
  })
}

test('paused video and locked gallery retain their existing brakes', () => {
  const paused = gallery(fixture('PHASED', 1), { videoPaused: true })
  paused.tick(0)
  assert.equal(paused.button('Tải ảnh đã chọn').props.disabled, false)
  assert.equal(paused.button('Tiếp tục').props.disabled, true)
  const locked = gallery(fixture('HYBRID', 1), undefined, { locked: true })
  assert.ok(locked.render().filter(n => n.type === 'input').every(n => n.props.disabled))
  assert.equal(locked.button('Tải ảnh đã chọn').props.disabled, true)
})

test('video guard excludes finished jobs and keeps shown in-use version and regeneration rules', () => {
  const { eligibleForVideo, shownVersion } = require('../src/production/phasedReviewHelpers.ts')
  const item = fixture('HYBRID', 1).items[0]
  assert.equal(shownVersion(item).asset_id, item.selected_asset_id, 'older in-use version wins over newest')
  for (const hybrid of [false, true]) {
    assert.equal(eligibleForVideo(item, hybrid), true)
    for (const patch of [{ job_status: 'COMPLETED' }, { clip_state: 'READY' }, { clips_completed: 2 }]) {
      assert.equal(eligibleForVideo({ ...item, ...patch }, hybrid), false)
    }
  }
  assert.equal(eligibleForVideo({ ...item, versions: [...item.versions, { status: 'GENERATING' }] }, true), false)
  assert.equal(eligibleForVideo({ ...item, ready_for_video: false }, false), false)
})

for (const [mode, accepted] of [['PHASED', false], ['PHASED', true], ['HYBRID', false], ['HYBRID', true]]) {
  test(`unknown ${mode} quick retry: confirmation ${accepted}, duplicate click guarded`, async () => {
    const review = fixture(mode, 1)
    Object.assign(review.items[0], { regenerate_requires_confirmation: true, can_regenerate: true })
    const view = gallery(review), oldFetch = global.fetch, oldWindow = global.window
    const calls = [], confirmations = []
    let release
    global.window = { confirm: message => { confirmations.push(message); return accepted } }
    global.fetch = async (url, options) => {
      calls.push({ url, body: JSON.parse(options.body) })
      await new Promise(resolve => { release = resolve })
      return { ok: true, json: async () => review }
    }
    try {
      const button = view.render().find(n => n.props?.onClick?.toString().includes('quickRegenerate(entry)'))
      assert.ok(button)
      button.props.onClick(); button.props.onClick()
      assert.equal(calls.length, accepted ? 1 : 0)
      assert.match(confirmations[0], /không bảo đảm hủy trên Google/)
      assert.match(confirmations[0], /quota hai lần/)
      if (accepted) {
        assert.equal(confirmations.length, 1)
        assert.equal(calls[0].body.accept_unknown, true)
        release(); await flush()
      }
    } finally { global.fetch = oldFetch; global.window = oldWindow }
  })
}

test('zipImages is a single GET that resolves blob + server filename and surfaces HTTP errors', async () => {
  const calls = []
  const old = global.fetch
  global.fetch = async (url, options) => {
    calls.push({ url, method: options?.method || 'GET' })
    if (url.includes('not-ok')) return { ok: false, status: 503, statusText: 'offline', text: async () => 'boom' }
    return {
      ok: true,
      headers: { get: name => name === 'content-disposition' ? 'attachment; filename="anh-da-chon-x.zip"' : null },
      blob: async () => 'BLOB',
    }
  }
  try {
    const value = await phasedAPI.zipImages('batch-id', ['j1', 'j2', 'j3'])
    assert.equal(calls.length, 1)
    assert.equal(calls[0].method, 'GET', 'GET-only: no quota, no state change')
    assert.equal(calls[0].url, '/api/production/input-batches/batch-id/phased/images/zip?job_ids=j1,j2,j3')
    assert.deepEqual(value, { blob: 'BLOB', filename: 'anh-da-chon-x.zip' })
    await assert.rejects(() => phasedAPI.zipImages('not-ok', ['j1']), /API 503/)
  } finally { global.fetch = old }
})

test('AI ZIP export prefers the UTF-8 filename and falls back to ASCII', async () => {
  const old = global.fetch
  const filename = 'Gói ảnh AI - Lô Đỏ - 1 ảnh - 02-12 14h30.zip'
  const fallback = "Goi anh AI - Lo; filename*=UTF-8''fake.zip"
  let encoded = encodeURIComponent(filename)
  global.fetch = async (url, options) => {
    assert.equal(url, '/api/production/input-batches/B/phased/prompt-json/export')
    assert.equal(options.method, 'POST')
    assert.deepEqual(JSON.parse(options.body), { job_ids: ['j1', 'j2'] })
    return { ok: true, headers: new Headers({
      'Content-Disposition': `attachment; filename="${fallback}"; filename*=UTF-8''${encoded}`,
      'X-Included-Count': '1',
      'X-Skipped-Jobs': 'j2',
    }), blob: async () => 'BLOB' }
  }
  try {
    assert.deepEqual(await phasedAPI.exportAI('B', ['j1', 'j2']), {
      blob: 'BLOB', filename, included: 1, skipped: 'j2',
    })
    encoded = '%ZZ'
    assert.equal((await phasedAPI.exportAI('B', ['j1', 'j2'])).filename, fallback)
  } finally { global.fetch = old }
})
