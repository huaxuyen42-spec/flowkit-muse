const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')
const resolve = Module._resolveFilename
Module._resolveFilename = function (name, ...args) {
  return resolve.call(this, name.startsWith('@/') ? path.join(__dirname, '../src', name.slice(2)) : name, ...args)
}
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (m, filename) =>
  m._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText, filename)
require.extensions['.css'] = () => {}
const React = require('react')
const { phasedAPI } = require('../src/production/api.ts')
const { usePhasedPauseState, PhasedPauseButton } = require('../src/production/PhasedPauseControls.tsx')
const read = file => fs.readFileSync(path.join(__dirname, '../src/production', file), 'utf8')
const flush = async () => { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)) }
const state = (id, image = false, video = false) => ({ batch_id: id, image_paused: image, video_paused: video, updated_at: '2026-11-04T00:00:00Z' })

function harness(component, props) {
  const states = [], effects = [], cleanups = []
  let mounted = false, notifications = 0
  function render() {
    const old = { useReducer: React.useReducer, useState: React.useState, useEffect: React.useEffect }
    let index = 0
    React.useReducer = (fn, initial) => { const i = index++; if (!(i in states)) states[i] = initial; return [states[i], () => { states[i] = fn(states[i]); notifications++ }] }
    React.useState = initial => { const i = index++; if (!(i in states)) states[i] = initial; return [states[i], value => { states[i] = typeof value === 'function' ? value(states[i]) : value }] }
    React.useEffect = fn => { if (!mounted) effects.push(fn) }
    try { return component(props) } finally { Object.assign(React, old) }
  }
  return { render, mount() { render(); mounted = true; for (const fn of effects) cleanups.push(fn()) }, unmount() { for (const fn of cleanups) fn?.() }, get notifications() { return notifications } }
}
async function environment(fn) {
  const old = global.window, timers = new Map(), focus = new Set(), calls = [], server = new Map(), original = { ...phasedAPI }
  let nextTimer = 0
  global.window = { setInterval(fn) { timers.set(++nextTimer, fn); return nextTimer }, clearInterval(id) { timers.delete(id) }, addEventListener(_, fn) { focus.add(fn) }, removeEventListener(_, fn) { focus.delete(fn) } }
  phasedAPI.pauseState = async id => { calls.push(['GET', id]); return server.get(id) || state(id) }
  phasedAPI.setPause = async (id, patch) => { calls.push(['PUT', id, patch]); const next = { ...(server.get(id) || state(id)), ...patch }; server.set(id, next); return next }
  try { await fn({ timers, focus, calls, server }) } finally { Object.assign(phasedAPI, original); global.window = old }
}
const click = h => h.render().props.children[0].props.onClick()

test('confirmed PUT syncs all consumers; fast equal-timestamp Resume works; one poll per batch', async () => {
  await environment(async ({ timers, focus, calls }) => {
    const id = 'sync', a = harness(() => usePhasedPauseState(id)), b = harness(() => usePhasedPauseState(id))
    const image = harness(PhasedPauseButton, { batchId: id, lane: 'image' }), video = harness(PhasedPauseButton, { batchId: id, lane: 'video' })
    const all = [a, b, image, video]; all.forEach(h => h.mount()); await flush()
    assert.equal(timers.size, 1); assert.equal(focus.size, 1); assert.equal(calls.length, 1)
    click(image); await flush()
    assert.equal(a.render().imagePaused, true); assert.equal(b.render().imagePaused, true)
    assert.equal(a.render().videoPaused, false)
    click(video); await flush(); assert.equal(a.render().videoPaused, true)
    click(image); await flush(); assert.equal(a.render().imagePaused, false); assert.equal(a.render().videoPaused, true)
    assert.ok(a.notifications > 2 && b.notifications > 2)
    assert.deepEqual(calls.filter(c => c[0] === 'PUT').map(c => c[2]), [{ image_paused: true }, { video_paused: true }, { image_paused: false }])
    all.forEach(h => h.unmount()); assert.equal(timers.size, 0); assert.equal(focus.size, 0)
  })
})

test('pre-PUT stale GET cannot overwrite confirmed state; batches remain isolated', async () => {
  await environment(async () => {
    const a = harness(() => usePhasedPauseState('stale')), b = harness(() => usePhasedPauseState('other'))
    const button = harness(PhasedPauseButton, { batchId: 'stale', lane: 'image' })
    ;[a, b, button].forEach(h => h.mount()); await flush()
    let release
    phasedAPI.pauseState = id => id === 'stale' ? new Promise(resolve => { release = resolve }) : Promise.resolve(state(id))
    const pending = a.render().load()
    click(button); await flush(); assert.equal(a.render().imagePaused, true)
    release(state('stale')); await pending
    assert.equal(a.render().imagePaused, true); assert.equal(b.render().imagePaused, false); assert.equal(b.render().state.batch_id, 'other')
    ;[a, b, button].forEach(h => h.unmount())
  })
})

test('failed or uncertain PUT refetches GET; never invents success', async () => {
  await environment(async ({ calls, server }) => {
    const id = 'failure', a = harness(() => usePhasedPauseState(id)), button = harness(PhasedPauseButton, { batchId: id, lane: 'image' })
    ;[a, button].forEach(h => h.mount()); await flush()
    phasedAPI.setPause = async () => { throw new Error('network') }
    click(button); await flush(); assert.equal(a.render().imagePaused, false)
    assert.equal(calls.filter(c => c[0] === 'GET').length, 2)
    server.set(id, state(id, true)); click(button); await flush()
    assert.equal(a.render().imagePaused, true) // Only confirmed GET reveals a lost acknowledgement.
    assert.match(JSON.stringify(button.render()), /Chưa xác định được kết quả/)
    ;[a, button].forEach(h => h.unmount())
  })
})

test('image toolbar in all modes; video toolbar unchanged, compact wording, no large pause panel', () => {
  const page = read('AutoBatchPage.tsx'), image = read('PhasedImageReview.tsx'), video = read('PhasedVideoReview.tsx'), control = read('PhasedPauseControls.tsx')
  assert.ok(page.includes('phased && plan?.materialized_at'))
  assert.ok(page.includes('phasedPending > 0 && !pauseState.imagePaused'))
  assert.ok(page.includes('executionLocked || !phasedPending || pauseState.imagePaused'))
  assert.ok(image.includes('lane="image" />'))
  assert.ok(image.includes('selectedCount === 0 || pause.videoPaused'))
  assert.ok(video.includes('lane="video" disabled={busy}'))
  assert.ok(video.includes('disabled={pause.videoPaused}'))
  for (const label of ['Tạm dừng tạo ảnh', 'Tiếp tục tạo ảnh', 'Tạm dừng tạo video', 'Tiếp tục tạo video', 'Đang tạm dừng']) assert.ok(control.includes(label))
  assert.ok(!control.includes('Tạm ngưng')); assert.ok(!control.includes('phased-pause-lane'))
})

test('manual image recovery remains available while new Flow dispatch is paused', () => {
  const gallery = read('PhasedImageReview.tsx')
  assert.ok(gallery.includes('disabled={disabled || !entry.can_upload_manual}'))
  assert.ok(gallery.includes('disabled={disabled || !review.items.some(entry => entry.can_upload_manual)}'))
  assert.ok(gallery.includes('if (!files.length || disabled || submitting.current) return'))
  assert.ok(gallery.includes('if (!review || disabled || submitting.current) return'))
  assert.ok(gallery.includes('disabled={disabled || !validRows.length'))
})
