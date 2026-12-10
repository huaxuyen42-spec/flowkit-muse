/* Native hook/handler check. No browser API, backend or generation. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')
const resolve = Module._resolveFilename
Module._resolveFilename = function (name, ...args) { return resolve.call(this, name.startsWith('@/') ? path.resolve(__dirname, '../src', name.slice(2)) : name, ...args) }
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (m, filename) => m._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText, filename)
require.extensions['.css'] = () => {}
const React = require('react')
const { AutoRetryControls } = require('../src/production/AutoRetryControls.tsx')
const all = node => !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(all)]
const flush = async () => { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)) }

test('retry switch mounts GET-only, persists only its lane; pending and failed saves stay visible', async () => {
  for (const scope of ['image', 'video']) {
    const old = { useState: React.useState, useEffect: React.useEffect, useRef: React.useRef, fetch: global.fetch }
    const states = [], refs = [], effects = [], calls = []
    let mounted = false, release, rejectSave = false
    let saved = { batch_id: 'fixture', image_enabled: false, video_enabled: true, max_attempts: 5, interval_seconds: 120 }
    global.fetch = async (url, options) => {
      calls.push({ method: options?.method || 'GET', body: options?.body && JSON.parse(options.body) })
      if (options?.method === 'PUT') {
        await new Promise(resolve => { release = resolve })
        if (rejectSave) throw new Error('save failed')
        saved = { ...saved, ...JSON.parse(options.body) }
      }
      return { ok: true, json: async () => saved }
    }
    function render() {
      let s = 0, r = 0
      React.useState = value => { const i = s++; if (!(i in states)) states[i] = value; return [states[i], next => { states[i] = typeof next === 'function' ? next(states[i]) : next }] }
      React.useRef = value => refs[r++] ||= { current: value }
      React.useEffect = fn => { if (!mounted) effects.push(fn) }
      try { return AutoRetryControls({ batchId: 'fixture', scope }) }
      finally { React.useState = old.useState; React.useRef = old.useRef; React.useEffect = old.useEffect }
    }
    const toggle = () => all(render()).find(n => n.props?.role === 'switch')
    try {
      render(); mounted = true; effects.forEach(fn => fn()); await flush()
      assert.deepEqual(calls, [{ method: 'GET', body: undefined }])
      assert.equal(toggle().props.checked, scope === 'video')
      render(); assert.equal(calls.length, 1, 'rerender must not save or enable retry')
      const target = scope !== 'video'
      toggle().props.onChange({ target: { checked: target } })
      assert.equal(toggle().props.disabled, true)
      assert.ok(JSON.stringify(render()).includes('Đang lưu…'))
      assert.deepEqual(calls[1], { method: 'PUT', body: { [`${scope}_enabled`]: target } })
      release(); await flush(); assert.equal(toggle().props.checked, target)
      const inputs = all(render()).filter(n => n.type === 'input' && n.props.type === 'number')
      inputs[0].props.onChange({ target: { value: '7' } })
      all(render()).find(n => n.type === 'input' && n.props.max === 3600).props.onChange({ target: { value: '45' } })
      all(render()).find(n => n.props?.children === 'Lưu cấu hình retry').props.onClick()
      assert.deepEqual(calls.at(-1).body, { max_attempts: 7, interval_seconds: 45 })
      release(); await flush()
      rejectSave = true; toggle().props.onChange({ target: { checked: !target } }); release(); await flush()
      assert.equal(toggle().props.checked, target, 'failed save must not invent persisted ON/OFF')
      assert.ok(all(render()).some(n => n.props?.role === 'alert'))
    } finally { global.fetch = old.fetch; Object.assign(React, { useState: old.useState, useEffect: old.useEffect, useRef: old.useRef }) }
  }
})

test('polish keeps image ratios, native selection focus, mixed state and toolbar lane separation', () => {
  const read = name => fs.readFileSync(path.join(__dirname, '../src/production', name), 'utf8')
  const image = read('PhasedImageReview.tsx'), video = read('PhasedVideoReview.tsx'), css = read('phasedReview.css')
  assert.ok(image.includes('node.indeterminate = downloadable.length > 0 && !allSelected'))
  assert.ok(!image.includes('Chọn sản phẩm bên dưới để tiếp tục tạo video'))
  assert.ok(!image.includes('phased-selection-hint'), 'removed hint has no replacement')
  assert.ok(image.includes('sản phẩm có ảnh dùng được.'))
  assert.ok(image.includes('selectionLabel(selectedCount, eligibleIds.length)'))
  assert.ok(image.includes('continueLabel(selectedCount)'))
  assert.ok(css.includes('.phased-check { position: absolute; top: 8px; left: 8px;'))
  assert.ok(!css.includes('padding-top: 34px'), 'no checkbox header above thumbnail')
  assert.ok(css.includes('appearance: none; border: 2px solid #cbd5e1'))
  assert.ok(css.includes('.phased-check input:checked'))
  assert.ok(css.includes('.phased-check input:disabled { opacity: .65; border-style: dashed; }'))
  assert.ok(image.includes('selected.has(entry.job_id) && eligibleForVideo(entry, hybrid)'))
  assert.ok(image.includes('lane="image"') && !image.includes('lane="video"'))
  assert.ok(video.includes('lane="video"') && !video.includes('lane="image"'))
  assert.ok(css.includes('object-fit: contain'))
  assert.ok(css.includes('input:focus-visible'))
  assert.ok(css.includes('.phased-card[data-selected=true] { border-color: #3b82f6; box-shadow: none; }'))
})
