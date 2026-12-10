/* Phase 3b.2B: FLOWKIT_MODES unified UI config, MUSE-only UI, baseline parity,
 * batch creation navigation and Muse batch cloning. In-process TS/SSR harness;
 * no browser, network, Flow call or generation. */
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
  const output = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText
  module._compile(output, filename)
}
require.extensions['.css'] = () => {}

const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const { MemoryRouter } = require('react-router-dom')
const uiConfig = require('../src/production/uiConfigContext.ts')
const centerHelpers = require('../src/production/batchCenterHelpers.ts')
const { BatchCenterPage } = require('../src/production/BatchCenterPage.tsx')
const { ProductionBulkChooserPage } = require('../src/production/CustomBatchPage.tsx')
const { OwnerLink } = require('../src/production/ProductionStoragePage.tsx')

const source = name => fs.readFileSync(path.resolve(__dirname, '../src', name), 'utf8')
const e = React.createElement

const renderWithConfig = (config, node, initialEntries = ['/production']) =>
  renderToStaticMarkup(
    e(MemoryRouter, { initialEntries },
      e(uiConfig.UiConfigContext.Provider, { value: config }, node))
  )

test('parseUiConfig handles default, MUSE-only, subsets and invalid payloads safely', () => {
  assert.deepEqual(uiConfig.parseUiConfig(null), {
    modes: ['AUTO', 'CUSTOM', 'PHASED', 'HYBRID', 'MUSE'], museOnly: false, loaded: true,
  })
  assert.deepEqual(uiConfig.parseUiConfig({ modes: ['MUSE'], muse_only: true }), {
    modes: ['MUSE'], museOnly: true, loaded: true,
  })
  assert.deepEqual(uiConfig.parseUiConfig({ modes: ['PHASED', 'MUSE', 'BOGUS', 'MUSE'] }), {
    modes: ['PHASED', 'MUSE'], museOnly: false, loaded: true,
  })
  assert.equal(uiConfig.parseUiConfigStrict(null), null)
  assert.equal(uiConfig.parseUiConfigStrict({ modes: [] }), null)
  assert.equal(uiConfig.parseUiConfigStrict({ modes: ['BOGUS'] }), null)
  assert.deepEqual(uiConfig.parseUiConfigStrict({ modes: ['MUSE'], muse_only: true }), {
    modes: ['MUSE'], museOnly: true, loaded: true,
  })
  assert.equal(uiConfig.createBatchHref(['AUTO', 'CUSTOM', 'PHASED', 'HYBRID', 'MUSE']), '/production/bulk')
  assert.equal(uiConfig.createBatchHref(['MUSE']), '/production/bulk/muse')
  assert.equal(uiConfig.createBatchHref(['PHASED', 'MUSE']), '/production/bulk')
})

test('default mode preserves baseline BatchCenterPage and chooser UI unchanged', () => {
  const defaultCfg = { modes: [...uiConfig.ALL_UI_MODES], museOnly: false, loaded: true }
  const center = renderWithConfig(defaultCfg, e(BatchCenterPage))
  assert.match(center, /href="\/production\/bulk"[^>]*>Tạo lô mới</)
  assert.match(center, /Tất cả loại/)
  assert.match(center, /Phased Batch/)
  assert.match(center, /Auto Batch/)
  assert.match(center, /Hybrid Batch \(Flow \+ Google Vids\)/)
  assert.match(center, /Custom Batch/)
  assert.match(center, /Job độc lập \/ legacy/)

  const chooser = renderWithConfig(defaultCfg, e(ProductionBulkChooserPage))
  for (const href of ['/production/bulk/auto', '/production/bulk/custom', '/production/bulk/phased', '/production/bulk/hybrid', '/production/bulk/muse']) {
    assert.ok(chooser.includes(`href="${href}"`), `missing ${href}`)
  }

  const ownerHtml = renderWithConfig(defaultCfg, e(OwnerLink, { item: { owner_type: 'PRODUCTION_INPUT_BATCH', owner_id: 'plan-12345678' } }))
  assert.ok(ownerHtml.includes('/production/bulk/auto?plan=plan-12345678'))
})

test('FLOWKIT_MODES=MUSE hides non-Muse modes, filters and legacy copy while keeping core navigation', () => {
  const museCfg = { modes: ['MUSE'], museOnly: true, loaded: true }
  const center = renderWithConfig(museCfg, e(BatchCenterPage))
  assert.match(center, /href="\/production\/bulk\/muse"[^>]*>Tạo lô mới</)
  assert.doesNotMatch(center, /href="\/production\/bulk"/)
  assert.match(center, /href="\/production\/completed"[^>]*>Video hoàn thành</)
  assert.doesNotMatch(center, /Tất cả loại|Phased Batch|Auto Batch|Google Vids|Custom Batch|Job độc lập/)

  const chooser = renderWithConfig(museCfg, e(ProductionBulkChooserPage))
  assert.ok(chooser.includes('href="/production/bulk/muse"'))
  assert.ok(chooser.includes('Flow x Muse'))
  for (const hidden of ['/production/bulk/auto', '/production/bulk/custom', '/production/bulk/phased', '/production/bulk/hybrid', 'Google Vids']) {
    assert.ok(!chooser.includes(hidden), `should hide ${hidden}`)
  }

  const ownerHtml = renderWithConfig(museCfg, e(OwnerLink, { item: { owner_type: 'PRODUCTION_INPUT_BATCH', owner_id: 'plan-12345678' } }))
  assert.ok(ownerHtml.includes('/production/bulk/muse?plan=plan-12345678'))
})

test('Muse batch links, clone href, kind label and cloneBatchDraft route straight to /production/bulk/muse', () => {
  const museSummary = {
    id: 'muse-1', kind: 'HYBRID', video_engine: 'MUSE', name: 'Lô Muse 01',
    created_at: '2026-12-09T00:00:00Z', updated_at: '2026-12-09T00:00:00Z',
    status: 'READY', next_tab: 'images', jobs_total: 2, jobs_saved: 2,
    images_completed: 1, clips_completed: 0, clips_total: 4, finals_completed: 0,
    needs_verification: false, note: '', can_clone: true,
  }
  const vidsSummary = { ...museSummary, id: 'vids-1', video_engine: 'GOOGLE_VIDS', name: 'Lô Vids' }
  assert.equal(centerHelpers.batchKindKey(museSummary), 'MUSE')
  assert.equal(centerHelpers.batchKindLabel(museSummary), 'Flow x Muse')
  assert.equal(centerHelpers.batchHref(museSummary), '/production/bulk/muse?plan=muse-1&tab=images')
  assert.equal(centerHelpers.cloneHref(museSummary), '/production/bulk/muse?clone=muse-1')

  assert.equal(centerHelpers.batchKindKey(vidsSummary), 'HYBRID')
  assert.equal(centerHelpers.batchKindLabel(vidsSummary), 'Hybrid Batch (Flow + Google Vids)')
  assert.equal(centerHelpers.batchHref(vidsSummary), '/production/bulk/hybrid?plan=vids-1&tab=images')
  assert.equal(centerHelpers.cloneHref(vidsSummary), '/production/bulk/hybrid?clone=vids-1')

  // BatchCenterPage renders Muse card with Flow x Muse label, open link and clone link to /production/bulk/muse.
  const states = ['cards', { items: [museSummary], total: 1 }, '', false, 0, new Set(), null]
  function Harness() {
    const old = { useState: React.useState, useEffect: React.useEffect }
    let i = 0
    React.useState = () => { const idx = i++; return [states[idx], () => {}] }
    React.useEffect = () => {}
    try { return BatchCenterPage() } finally { Object.assign(React, old) }
  }
  const html = renderWithConfig({ modes: ['MUSE'], museOnly: true, loaded: true }, e(Harness))
  assert.match(html, /Flow x Muse/)
  assert.ok(html.includes('href="/production/bulk/muse?plan=muse-1&amp;tab=images"'))
  assert.ok(html.includes('href="/production/bulk/muse?clone=muse-1"'))
  assert.ok(html.includes('Tạo lô từ cấu hình này'))
  assert.match(html, /href="\/production\/bulk\/muse"[^>]*>Tạo lô mới</)
  assert.doesNotMatch(html, /\/production\/bulk\/hybrid/)
})

test('App wires UiConfigProvider, hides legacy NAV in MUSE-only mode and keeps all routes intact', () => {
  const app = source('App.tsx')
  assert.ok(app.includes('<UiConfigProvider>'))
  assert.ok(app.includes('{!museOnly && NAV.map('))
  assert.ok(app.includes('path="/" element={museOnly ? <Navigate to="/production" replace /> : <DashboardPage />}'))
  // Sidebar keeps the 4 Flow x Muse production sections.
  for (const nav of ['to="/production"', 'to="/production/completed"', 'to="/production/storage"', 'to="/production/deliveries"']) {
    assert.ok(app.includes(nav), nav)
  }
  // Other mode routes are preserved, never deleted.
  for (const route of ['/production/bulk/auto', '/production/bulk/custom', '/production/bulk/phased', '/production/bulk/hybrid', '/production/bulk/muse']) {
    assert.ok(app.includes(`path="${route}"`), route)
  }
  // AutoBatchPage mode="MUSE" keeps FlowProjectSelect and MuseConfigSection.
  const autoPage = source('production/AutoBatchPage.tsx')
  assert.ok(autoPage.includes('<FlowProjectSelect'))
  assert.ok(autoPage.includes('{muse && <MuseConfigSection'))
})

test('BatchCenterPage in MUSE-only mode requests kind=MUSE from backend catalog', async () => {
  const client = require('../src/api/client.ts')
  const original = client.fetchAPI
  const urls = []
  const states = ['cards', null, '', true, 0, new Set(), null]
  let effect
  const interval = global.setInterval, clear = global.clearInterval, doc = global.document
  client.fetchAPI = async url => { urls.push(url); return { items: [], total: 0 } }
  global.document = { hidden: false }
  global.setInterval = () => 1
  global.clearInterval = () => {}
  function Harness() {
    const old = { useState: React.useState, useEffect: React.useEffect }
    let i = 0
    React.useState = () => { const idx = i++; return [states[idx], v => { states[idx] = typeof v === 'function' ? v(states[idx]) : v }] }
    React.useEffect = (fn, deps) => { if (deps?.length === 6) effect = fn }
    try { return BatchCenterPage() } finally { Object.assign(React, old) }
  }
  try {
    renderWithConfig({ modes: ['MUSE'], museOnly: true, loaded: true }, e(Harness))
    const cleanup = effect()
    await new Promise(resolve => setImmediate(resolve))
    cleanup?.()
    assert.equal(urls.length, 1)
    assert.match(urls[0], /\/api\/production\/batch-center\?.*kind=MUSE/)
  } finally {
    client.fetchAPI = original
    global.setInterval = interval
    global.clearInterval = clear
    if (doc === undefined) delete global.document; else global.document = doc
  }
})

test('UiConfigProvider blocks children while loading and fails closed on API error without falling back to 5 modes', async () => {
  const { UiConfigProvider } = require('../src/production/UiConfigProvider.tsx')
  const client = require('../src/api/client.ts')
  const original = client.fetchAPI
  const states = [{ status: 'loading' }, 0]
  let effect
  const child = e('div', null, 'APP_SHELL_FIVE_MODES')
  function Harness() {
    const old = { useState: React.useState, useEffect: React.useEffect }
    let i = 0
    React.useState = () => { const idx = i++; return [states[idx], v => { states[idx] = typeof v === 'function' ? v(states[idx]) : v }] }
    React.useEffect = fn => { effect = fn }
    try { return UiConfigProvider({ children: child }) } finally { Object.assign(React, old) }
  }
  const render = () => renderToStaticMarkup(e(Harness))
  try {
    // 1. Loading: blocks children, shows loading notice, never flashes 5 modes.
    const loadingHtml = render()
    assert.match(loadingHtml, /Đang tải cấu hình giao diện/)
    assert.ok(!loadingHtml.includes('APP_SHELL_FIVE_MODES'))

    // 2. Network/HTTP error: fails closed with alert + retry button, never falls back to 5 modes.
    client.fetchAPI = async () => { throw new Error('API 500: fail') }
    effect()
    await new Promise(resolve => setImmediate(resolve))
    const errorHtml = render()
    assert.match(errorHtml, /Không mở được giao diện/)
    assert.match(errorHtml, /Thử lại/)
    assert.ok(!errorHtml.includes('APP_SHELL_FIVE_MODES'))

    // 3. Invalid/empty payload: also fails closed.
    client.fetchAPI = async () => ({ modes: [] })
    effect()
    await new Promise(resolve => setImmediate(resolve))
    const badHtml = render()
    assert.match(badHtml, /không hợp lệ/)
    assert.ok(!badHtml.includes('APP_SHELL_FIVE_MODES'))

    // 4. Valid MUSE-only response: mounts children with MUSE config.
    client.fetchAPI = async () => ({ modes: ['MUSE'], muse_only: true })
    effect()
    await new Promise(resolve => setImmediate(resolve))
    const readyHtml = render()
    assert.ok(readyHtml.includes('APP_SHELL_FIVE_MODES'))
    assert.deepEqual(states[0], { status: 'ready', config: { modes: ['MUSE'], museOnly: true, loaded: true } })
  } finally {
    client.fetchAPI = original
  }
})
