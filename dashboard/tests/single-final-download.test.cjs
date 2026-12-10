const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const ts = require('typescript')

require.extensions['.ts'] = (m, f) => m._compile(ts.transpileModule(fs.readFileSync(f, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2023 },
}).outputText, f)
const { saveFinalDownload, downloadErrorText } = require('../src/production/saveFinalDownload.ts')
const item = { url: '/api/production/assets/a/file?download=true', label: 'Den 3 - 25', name: 'a.mp4' }

function mockDownload(t, { failAt, existing, afterFailure, initialSize = 0 } = {}) {
  const original = new DOMException('Chi tiết kiểm thử', 'NotAllowedError')
  const files = new Map(existing ? [[item.name, { size: 0, lastModified: 1 }]] : [])
  const removed = [], requested = [], logs = []
  let created, writes = 0, aborted = 0
  const fail = step => {
    if (step !== failAt) return
    afterFailure?.(files, created)
    throw original
  }
  const folder = {
    async getFileHandle(name, options) {
      if (options?.create) {
        fail('Tạo file')
        created = name
        if (!files.has(name)) files.set(name, { size: initialSize, lastModified: 2 })
      }
      const entry = files.get(name)
      if (!entry) throw new DOMException('missing', 'NotFoundError')
      return {
        entry,
        async getFile() { return { ...entry } },
        async isSameEntry(other) { return other.entry === entry },
        async createWritable() {
          fail('Mở luồng ghi')
          let staged = 0
          return {
            async write(bytes) { fail('Ghi file'); writes++; staged += bytes.byteLength },
            async close() { fail('Đóng file'); entry.size = staged },
            async abort() { aborted++ },
          }
        },
      }
    },
    async removeEntry(name) { removed.push(name); files.delete(name) },
  }
  t.mock.method(console, 'error', (...args) => logs.push(args))
  t.mock.method(global, 'fetch', async (url, options) => {
    requested.push([url, options.method])
    let sent = false
    return { ok: true, body: { getReader: () => ({
      async read() {
        fail('Đọc dữ liệu')
        if (sent) return { done: true }
        sent = true
        return { done: false, value: new Uint8Array([65]) }
      },
      async cancel() {},
      releaseLock() {},
    }) } }
  })
  return { folder, files, removed, requested, logs, original, get writes() { return writes }, get aborted() { return aborted } }
}

test('streams with GET and leaves an existing empty namesake alone', async t => {
  const fixture = mockDownload(t, { existing: true })
  await saveFinalDownload(item, fixture.folder)
  assert.deepEqual(fixture.requested, [[item.url, 'GET']])
  assert.equal(fixture.files.get('a.mp4').size, 0)
  assert.equal(fixture.files.get('a (1).mp4').size, 1)
  assert.equal(fixture.writes, 1)
  assert.deepEqual(fixture.removed, [])
})

for (const step of ['Tạo file', 'Mở luồng ghi', 'Đọc dữ liệu', 'Ghi file', 'Đóng file']) {
  test(`${step}: retains exception and removes only an empty file created by this attempt`, async t => {
    const fixture = mockDownload(t, { failAt: step, existing: true })
    await assert.rejects(saveFinalDownload(item, fixture.folder), error => {
      assert.equal(error.step, step)
      assert.equal(error.name, 'NotAllowedError')
      assert.equal(error.message, 'Chi tiết kiểm thử')
      assert.equal(error.cause, fixture.original)
      assert.equal(downloadErrorText(error), `${step} — NotAllowedError: Chi tiết kiểm thử`)
      return true
    })
    assert.deepEqual(fixture.removed, step === 'Tạo file' ? [] : ['a (1).mp4'])
    assert.deepEqual([...fixture.files.keys()], ['a.mp4'])
    assert.equal(fixture.aborted, ['Đọc dữ liệu', 'Ghi file', 'Đóng file'].includes(step) ? 1 : 0)
    assert.equal(fixture.logs.length, 1)
    assert.deepEqual(fixture.logs[0][1], { video: item.label, filename: item.name, step,
      name: 'NotAllowedError', message: 'Chi tiết kiểm thử', cause: fixture.original })
  })
}

test('HTTP error reports status and never creates a destination', async t => {
  const fixture = mockDownload(t)
  t.mock.method(global, 'fetch', async () => ({ ok: false, status: 404, statusText: 'Not Found' }))
  await assert.rejects(saveFinalDownload(item, fixture.folder), /HTTP 404 Not Found/)
  assert.equal(fixture.files.size, 0)
})

for (const [label, change] of [
  ['a file with bytes', (files, name) => { files.get(name).size = 12 }],
  ['a replacement entry', (files, name) => { files.set(name, { size: 0, lastModified: 2 }) }],
  ['an updated empty entry', (files, name) => { files.get(name).lastModified++ }],
]) {
  test(`cleanup leaves ${label} untouched`, async t => {
    const fixture = mockDownload(t, { failAt: 'Ghi file', afterFailure: change })
    await assert.rejects(saveFinalDownload(item, fixture.folder), /Chi tiết kiểm thử/)
    assert.equal(fixture.files.size, 1)
    assert.deepEqual(fixture.removed, [])
  })
}

test('a file found nonempty when creating the handle is neither overwritten nor removed', async t => {
  const fixture = mockDownload(t, { initialSize: 12 })
  await assert.rejects(saveFinalDownload(item, fixture.folder), /không ghi đè/)
  assert.equal(fixture.files.get(item.name).size, 12)
  assert.equal(fixture.writes, 0)
  assert.deepEqual(fixture.removed, [])
})

test('all requested surfaces share the download handler and do not open the picker there', () => {
  const read = f => fs.readFileSync(path.join(__dirname, '../src/production', f), 'utf8')
  for (const file of ['phasedWorkspace.tsx', 'CompletedVideosPage.tsx', 'ProductionPages.tsx']) {
    assert.match(read(file), /FinalDownloadButton job=/)
  }
  const single = read('FinalDownloadButton.tsx')
  assert.match(single, /writableFolder\(await folderStore\(\)\)/)
  assert.match(single, /lock.current/)
  assert.doesNotMatch(single, /showDirectoryPicker\(|method:|target=/)
  assert.match(read('BulkFinalDownload.tsx'), /saveFinalDownload\(item, folder\)/)
})
