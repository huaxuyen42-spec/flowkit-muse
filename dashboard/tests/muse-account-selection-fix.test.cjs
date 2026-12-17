/* Regressions for MUSE_ACCOUNT_SELECTION_FIX (70–100 account pools):
 * - Select All picks every eligible account including newly imported ones (no 50-item truncation).
 * - Rapid consecutive checkbox ticks update optimistically and coalesce into ONE PUT.
 * - Select All / Clear All send ONE immediate PUT.
 * - Clicks made while a PUT is in flight are never dropped or overwritten by stale responses.
 * - Error rollback restores server state cleanly.
 * - Tab 3 polling never overwrites dirty in-flight user selections.
 */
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
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText
  module._compile(output, filename)
}
require.extensions['.css'] = () => {}

const muse = require('../src/production/museApi.ts')
const source = name => fs.readFileSync(path.resolve(__dirname, '../src', name), 'utf8')

const wait = ms => new Promise(r => setTimeout(r, ms))

test('large pool (100 accounts): usableAccountIds & toggleAllAccounts select every eligible account including newly imported ones', () => {
  const pool = []
  for (let i = 1; i <= 50; i++) pool.push({ id: `old-${i}`, enabled: true, ok: true, essential_ok: true })
  for (let i = 1; i <= 30; i++) pool.push({ id: `imp-${i}`, enabled: true, ok: true, essential_ok: true })
  for (let i = 1; i <= 5; i++) pool.push({ id: `lim-${i}`, enabled: true, ok: true, essential_ok: true, video_limit_kind: 'WEEKLY_VIDEO_LIMIT' })
  for (let i = 1; i <= 5; i++) pool.push({ id: `dis-${i}`, enabled: false, ok: true, essential_ok: true })
  for (let i = 1; i <= 5; i++) pool.push({ id: `err-${i}`, enabled: true, ok: false, essential_ok: true })
  for (let i = 1; i <= 5; i++) pool.push({ id: `ess-${i}`, enabled: true, ok: true, essential_ok: false })

  assert.equal(pool.length, 100)
  const usable = muse.usableAccountIds(pool)
  assert.equal(usable.length, 85)
  assert.ok(usable.includes('imp-30'), 'newly imported accounts included')
  assert.ok(usable.includes('lim-5'), 'cooldown/limit accounts remain selectable for scheduler')
  assert.ok(!usable.some(id => id.startsWith('dis-') || id.startsWith('err-') || id.startsWith('ess-')))

  // Selecting from partial 46 accounts picks ALL 85 in one shot
  const firstClick = muse.toggleAllAccounts(usable.slice(0, 46), pool)
  assert.equal(firstClick.length, 85)
  // Second click clears to empty
  assert.deepEqual(muse.toggleAllAccounts(firstClick, pool), [])
})

test('rapid consecutive checkbox ticks update optimistically and coalesce into ONE PUT', async () => {
  const calls = []
  const drafts = []
  let savedResult = null
  const sync = muse.createAccountSelectionSync({
    debounceMs: 25,
    save: async ids => { calls.push(ids); return { accounts: ids.map(id => ({ id })) } },
    onDraft: (ids, saving) => drafts.push({ ids, saving }),
    onSaved: res => { savedResult = res },
    onError: err => { throw err },
  })

  const ids = []
  for (let i = 1; i <= 10; i++) {
    ids.push(`acc-${i}`)
    sync.schedule([...ids], { immediate: false })
  }
  assert.equal(calls.length, 0, 'no PUT fired before debounce settles')
  assert.equal(drafts.length, 10, 'UI updated instantaneously on every click')
  assert.equal(drafts[9].ids.length, 10)
  assert.equal(sync.isDirty(), true)

  await wait(60)
  assert.equal(calls.length, 1, 'all 10 rapid clicks coalesced into ONE PUT')
  assert.equal(calls[0].length, 10)
  assert.equal(savedResult.accounts.length, 10)
  assert.equal(sync.isDirty(), false)
  sync.dispose()
})

test('Select All sends ONE immediate PUT and newer clicks during in-flight PUT are never lost', async () => {
  let resolveFirst
  const calls = []
  const savedHistory = []
  let latestDraft = null

  const sync = muse.createAccountSelectionSync({
    debounceMs: 20,
    save: ids => {
      calls.push(ids)
      if (calls.length === 1) return new Promise(r => { resolveFirst = () => r({ accounts: ids.map(id => ({ id })) }) })
      return Promise.resolve({ accounts: ids.map(id => ({ id })) })
    },
    onDraft: ids => { latestDraft = ids },
    onSaved: res => { savedHistory.push(res.accounts.map(a => a.id)) },
    onError: err => { throw err },
  })

  const all75 = Array.from({ length: 75 }, (_, i) => `acc-${i + 1}`)
  sync.schedule(all75, { immediate: true })
  assert.equal(calls.length, 1, 'Select All fires ONE immediate PUT')
  assert.equal(calls[0].length, 75)

  // User unchecks 2 accounts WHILE the first PUT is still in flight
  const minus2 = all75.slice(0, 73)
  sync.schedule(minus2, { immediate: false })
  assert.equal(latestDraft.length, 73, 'UI reflects uncheck immediately')

  // First PUT resolves with stale 75 — must NOT overwrite draft or clear dirty!
  resolveFirst()
  await wait(50)

  assert.equal(calls.length, 2, 'follow-up PUT automatically flushed latest 73 selection')
  assert.equal(calls[1].length, 73)
  assert.deepEqual(savedHistory, [minus2], 'stale 75 response never emitted as final state')
  assert.equal(latestDraft, null)
  assert.equal(sync.isDirty(), false)
  sync.dispose()
})

test('error rolls back optimistic draft and surfaces error cleanly', async () => {
  let errorSeen = null
  let lastDraft = 'unset'
  const sync = muse.createAccountSelectionSync({
    debounceMs: 10,
    save: async () => { throw new Error('gateway down') },
    onDraft: ids => { lastDraft = ids },
    onSaved: () => { throw new Error('must not succeed') },
    onError: err => { errorSeen = err },
  })
  sync.schedule(['a', 'b'], { immediate: true })
  await wait(25)
  assert.equal(lastDraft, null, 'rolled back to server state')
  assert.ok(errorSeen instanceof Error && errorSeen.message === 'gateway down')
  assert.equal(sync.isDirty(), false)
  sync.dispose()
})

test('start clicked inside 200ms debounce window flushes latest selection before starting; save failure blocks start', async () => {
  const order = []
  let savedIds = null
  const syncOk = muse.createAccountSelectionSync({
    debounceMs: 200,
    save: async ids => {
      order.push(`PUT:${ids.length}`)
      await wait(15)
      return { accounts: ids.map(id => ({ id })), slots: ids.length, warnings: [] }
    },
    onDraft: () => {},
    onSaved: res => { savedIds = res.accounts.map(a => a.id) },
    onError: err => { throw err },
  })

  // Tick 3 checkboxes rapidly, then immediately invoke Start within 200ms debounce
  syncOk.schedule(['acc-1'], { immediate: false })
  syncOk.schedule(['acc-1', 'acc-2'], { immediate: false })
  syncOk.schedule(['acc-1', 'acc-2', 'acc-3'], { immediate: false })
  assert.equal(order.length, 0, 'debounce has not fired yet')

  const flushed = await syncOk.flush()
  assert.equal(flushed.ok, true)
  assert.equal(flushed.state.slots, 3)
  order.push('START')
  assert.deepEqual(order, ['PUT:3', 'START'], 'PUT completes with latest 3 accounts strictly before START')
  assert.deepEqual(savedIds, ['acc-1', 'acc-2', 'acc-3'])
  syncOk.dispose()

  // Failure path: tick inside 200ms window, Start flushes, PUT fails -> error shown & START never runs
  let errorMsg = null
  let startCalled = false
  let rolledBack = false
  const syncFail = muse.createAccountSelectionSync({
    debounceMs: 200,
    save: async () => { throw new Error('PUT failed') },
    onDraft: ids => { if (ids === null) rolledBack = true },
    onSaved: () => { throw new Error('must not succeed') },
    onError: err => { errorMsg = err.message },
  })
  syncFail.schedule(['acc-1', 'acc-2'], { immediate: false })
  const failedFlush = await syncFail.flush()
  if (failedFlush.ok) startCalled = true
  assert.equal(failedFlush.ok, false)
  assert.equal(startCalled, false, 'Start must NOT execute when flush fails')
  assert.equal(rolledBack, true, 'Optimistic draft rolled back on failure')
  assert.equal(errorMsg, 'PUT failed')
  syncFail.dispose()
})

test('Tab 3 wiring: checkboxes never freeze during save, polling protects dirty selection, Select All refreshes pool, max_workers stays <= 50, Start flushes pending saves', () => {
  const review = source('production/MuseVideoReview.tsx')
  assert.ok(review.includes('<fieldset className="muse-accounts" disabled={busy || !!state?.running}>'),
    'fieldset does not disable checkboxes while savingAccounts is true')
  assert.ok(review.includes('epoch === stateEpoch.current && !accountSync.current?.isDirty()'),
    'polling never overwrites dirty/newer account selection')
  assert.ok(review.includes('const latestPool = (await loadPool()) ?? pool'),
    'Select All refreshes pool before selecting all eligible accounts')
  assert.ok(review.includes('Math.min(50,') && review.includes('max={50}'),
    'max_workers UI limit stays at existing 50 cap')
  assert.ok(review.includes('tối đa 50 task đồng thời/lô') && review.includes('tối đa ${state.slots} đồng thời'),
    'Dashboard displays default 50 concurrent task cap when usable accounts exceed slots')
  assert.ok(review.includes('const flushed = await accountSync.current.flush()') && review.includes('if (!flushed.ok) return'),
    'Start flushes pending account selection and aborts if save fails')
})
