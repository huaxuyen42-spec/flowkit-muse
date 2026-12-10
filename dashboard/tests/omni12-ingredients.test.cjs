/* Offline SSR of the real selector; no application server or Flow requests. */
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
  module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
  } }).outputText, filename)
}
require.extensions['.css'] = () => {}
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const { VideoModelSelect } = require('../src/production/ProductionPages.tsx')
const api = require('../src/production/api.ts')

test('PHASED offers captured 10s and disabled 8s; legacy selector/default unchanged', () => {
  const render = props => renderToStaticMarkup(React.createElement(VideoModelSelect, { onChange() {}, ...props }))
  const html = render({ ingredients: true, value: api.INGREDIENTS_10S_MODEL })
  assert.match(html, /value="macaron_cookie_r2v_10s" selected=""/)
  assert.match(html, /value="macaron_cookie_r2v_8s" disabled=""/)
  assert.match(html, /10s · 720p · dọc/)
  assert.doesNotMatch(render({}), /macaron_cookie_r2v_/)
  assert.match(render({}), /value="veo_3_1_i2v_lite" selected=""/)
  assert.equal(api.pickVideoModel(api.INGREDIENTS_8S_MODEL), null)
  assert.equal(api.pickVideoModel(api.INGREDIENTS_10S_MODEL), api.INGREDIENTS_10S_MODEL)
  assert.deepEqual(api.modelChange(api.INGREDIENTS_10S_MODEL, api.INGREDIENTS_10S_MODEL), {})
  assert.match(render({ ingredients: true, persisted: null }), /value="" selected=""/)
  assert.match(render({ ingredients: true, persisted: 'unknown_legacy' }), /unknown_legacy/)
})
