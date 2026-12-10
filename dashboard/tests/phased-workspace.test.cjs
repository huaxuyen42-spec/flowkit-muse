const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')
const Module = require('node:module')
const resolve = Module._resolveFilename
Module._resolveFilename = function(name, ...args) { return resolve.call(this, name.startsWith('@/') ? path.join(__dirname, '../src', name.slice(2)) : name, ...args) }
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (m, filename) => m._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {compilerOptions: {module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX}}).outputText, filename)
require.extensions['.css'] = () => {}
const { workspaceTab, workspaceTabs, finalJobs } = require('../src/production/phasedWorkspace.tsx')
const read = name => fs.readFileSync(path.join(__dirname,'../src/production',name), 'utf8')
test('four URL tabs and invalid-query safe fallback', () => {
  assert.equal(workspaceTabs.length, 4)
  for (const key of ['config','images','videos','finals']) assert.equal(workspaceTab(key), key)
  for (const key of [null,'','oops','FINAL']) assert.equal(workspaceTab(key), 'config')
})
test('final library uses only existing verified batch outputs', () => {
  const complete = {id:'a',final_video:{status:'COMPLETED',download_status:'COMPLETED',file_url:'/api/production/assets/a/file'}}
  assert.deepEqual(finalJobs([complete,{id:'b',final_video:null},{id:'c',final_video:{status:'PROCESSING'}}]),[complete])
  assert.ok(read('phasedWorkspace.tsx').includes('Chưa có video đã ghép'))
  assert.doesNotMatch(read('phasedWorkspace.tsx'), /fetchAPI|finalize|method:/)
})
test('panels stay mounted, URL preserves plan, config locked after start, explicit transitions only', () => {
  const page = read('AutoBatchPage.tsx'), image = read('PhasedImageReview.tsx')
  assert.ok(page.includes("query.set('plan', plan.id)"))
  for (const name of ['images','videos','finals']) assert.ok(page.includes(`hidden={tab !== '${name}'}`))
  assert.ok(page.includes('disabled={phasedStarted}'))
  assert.ok(page.includes("review.target === 'IMAGE') changeTab('images')"))
  assert.ok(page.includes("onContinued={() => changeTab('videos')}"))
  assert.ok(image.includes('if (ok) onContinued?.()'))
  assert.ok(!page.includes('showConfig'))
})
test('continuous clip grid keeps nested order and stable clip IDs with product labels', () => {
  const video = read('PhasedVideoReview.tsx'), css = read('phasedWorkspace.css')
  assert.ok(video.includes('review.groups.flatMap(g => g.clips.map'))
  assert.ok(video.includes('key={c.clip_id}'))
  assert.ok(video.includes("String(g.position).padStart(2, '0')"))
  assert.ok(css.includes('repeat(6, minmax(0, 1fr))'))
  assert.ok(css.includes('repeat(5, minmax(0, 1fr))'))
})

test('explicit finalization is guarded and moves to final tab with fresh server state', () => {
  const video = read('PhasedVideoReview.tsx'), page = read('AutoBatchPage.tsx')
  assert.ok(video.includes('disabled={busy || !review.eligible_count || pause.videoPaused}'))
  assert.ok(video.includes('if (pending.current) return'))
  assert.ok(video.includes('`${base}/finalize`, { method: \'POST\' }'))
  assert.ok(page.includes("changeTab('finals'); void refresh(plan.id)"))
  assert.ok(read('phasedWorkspace.tsx').includes('ready.length}/{jobs.length'))
})
