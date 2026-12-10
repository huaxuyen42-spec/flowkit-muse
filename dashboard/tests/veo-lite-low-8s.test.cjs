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

const render = props => renderToStaticMarkup(React.createElement(VideoModelSelect, { onChange() {}, ...props }))

test('PHASED adds a selectable Veo 3.1 Lite Low 8s option; the guessed 8s stays disabled', () => {
  assert.equal(api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL, 'veo_3_1_r2v_lite_low_priority')
  const html = render({ ingredients: true, value: api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL })
  assert.match(html, /value="veo_3_1_r2v_lite_low_priority" selected=""/)
  assert.match(html, /Veo 3\.1 Lite Low — 8s · 720p · dọc/)
  assert.match(html, /value="macaron_cookie_r2v_10s"/)
  assert.match(html, /value="macaron_cookie_r2v_8s" disabled=""/)
  assert.doesNotMatch(html, /value="veo_3_1_r2v_lite_low_priority" disabled/)
})

test('8s Ingredients is never offered outside PHASED and round-trips as a real key', () => {
  assert.doesNotMatch(render({}), /veo_3_1_r2v_lite_low_priority/)
  assert.equal(api.pickVideoModel(api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL), api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL)
  assert.equal(api.videoModelName(api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL), 'Veo 3.1 Lite Low — 8s · 720p · dọc')
  assert.deepEqual(api.modelChange(null, api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL),
    { video_model_key: api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL })
  // A stored 8s record is shown as itself, not as an "unknown" extra entry.
  assert.doesNotMatch(render({ ingredients: true, persisted: api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL }), /không rõ/)
})

test('choosing 8s outside PHASED is ignored by the selector', () => {
  const picked = []
  const find = node => {
    if (!node || typeof node !== 'object') return null
    if (node.type === 'select') return node
    const kids = [].concat(node.props?.children ?? [])
    for (const kid of kids) { const hit = find(kid); if (hit) return hit }
    return null
  }
  const choose = (ingredients, value) => {
    const select = find(VideoModelSelect({ onChange: v => picked.push(v), value: null, ingredients }))
    assert.ok(select, 'select element')
    select.props.onChange({ target: { value } })
  }
  choose(false, api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL)
  assert.deepEqual(picked, [])
  choose(true, api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL)
  assert.deepEqual(picked, [api.INGREDIENTS_VEO_LITE_LOW_8S_MODEL])
})
