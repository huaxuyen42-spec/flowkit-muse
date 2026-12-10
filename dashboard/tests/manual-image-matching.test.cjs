// Bước 1: bulk manual upload matching — one file must resolve to exactly one product.
const test = require('node:test')
const assert = require('node:assert')
const fs = require('node:fs')
const path = require('node:path')
const { manualImageAspectWarning, matchManualImages, pairManualImagesByOrder, validateManualImages } = require('../src/production/manualImageMatching.ts')

const item = (position, name, file, extra = {}) => ({
  job_id: `j${position}`, position, name, original_filename: file,
  can_upload_manual: true, manual_upload_block_reason: null, ...extra,
})
const file = name => ({ name })

test('matches by #NN prefix, bare number, and exact filename stem', () => {
  const items = [item(1, 'P 01', 'product-red.png'), item(2, 'P 02', 'product-green.png')]
  const rows = matchManualImages([file('#01 alt.png'), file('2.png')], items)
  assert.deepStrictEqual(rows.map(r => r.item?.job_id), ['j1', 'j2'])
  assert.deepStrictEqual(rows.map(r => r.error), ['', ''])
  const byName = matchManualImages([file('product-green.png')], items)
  assert.equal(byName[0].item?.job_id, 'j2')
})

test('a file matching nothing or several products is reported, never guessed', () => {
  const items = [item(1, 'P 01', 'same.png'), item(2, 'P 02', 'same.png')]
  const rows = matchManualImages([file('unknown.png'), file('same.png'), file('#3.png')], items)
  assert.deepStrictEqual(rows.map(r => r.item ?? null), [null, null, null])
  assert.ok(rows.every(r => r.error))
})

test('two files resolving to the same product are both refused', () => {
  const items = [item(1, 'P 01', 'a.png')]
  const rows = matchManualImages([file('1.png'), file('#01.png')], items)
  assert.deepStrictEqual(rows.map(r => r.item?.job_id), ['j1', 'j1'])
  assert.ok(rows.every(r => /nhiều ảnh cùng khớp/.test(r.error)))
})

test('a positional filename conflicting with a different product name is refused', () => {
  const items = [item(1, 'P 01', 'one.png'), item(2, 'P 02', '#01.png')]
  const [row] = matchManualImages([file('#01.png')], items)
  assert.equal(row.item, undefined)
  assert.ok(row.error)
})

test('Flow x Muse Tab 1 defaults to Flow, gates Muse on backend capability, and keeps style for other modes', () => {
  const page = fs.readFileSync(path.join(__dirname, '../src/production/AutoBatchPage.tsx'), 'utf8')
  assert.match(page, /muse \? <label>Model tạo ảnh[\s\S]*value=\{draft\.image_engine \?\? 'FLOW'\}[\s\S]*<option value="FLOW">Flow<\/option><option value="MUSE" disabled=\{!museImagesEnabled\}>[\s\S]*?: <label>Phong cách/)
})

test('bulk upload shows matching preview before any write and skips error rows', () => {
  const page = fs.readFileSync(path.join(__dirname, '../src/production/PhasedImageReview.tsx'), 'utf8')
  assert.match(page, /multiple onChange=\{e => \{ void previewFiles/)
  assert.match(page, /Xem trước ghép ảnh tay/)
  assert.match(page, /onClick=\{\(\) => void confirmBatchFiles\(\)\}>Xác nhận tải ảnh/)
  assert.match(page, /validateManualImages\(uploadRows, review.items\)\.filter\(row => row.item && !row.error\)/)
  assert.match(page, /<select .*aria-label=\{`Chọn sản phẩm cho/)
  assert.match(page, /Ghép theo thứ tự/)
  assert.match(page, /aspectWarning \? 'Lệch 9:16'/)
})

test('arbitrary names are paired by sorted filename and can then be reassigned or skipped', () => {
  const items = [item(3, 'P 03', 'c.png'), item(1, 'P 01', 'a.png'), item(2, 'P 02', 'b.png')]
  const files = ['Chân dung cô gái tóc bob dịu dàng-10.webp', 'Chân dung cô gái tóc bob dịu dàng-5.webp'].map(file)
  const initial = matchManualImages(files, items)
  assert.ok(initial.every(row => !row.item && /bỏ qua/.test(row.error)))
  const rows = pairManualImagesByOrder(initial, items)
  assert.deepStrictEqual(rows.map(row => [row.file.name, row.item.job_id]), [[files[1].name, 'j1'], [files[0].name, 'j2']])
  rows[0].item = items[0]
  rows[1].item = undefined
  assert.deepStrictEqual(validateManualImages(rows, items).filter(row => !row.error).map(row => row.item.job_id), ['j3'])
})

test('manual and positional pairing cannot upload duplicates, jobs with clips, or stale versions', () => {
  const first = item(1, 'P 01', 'a.png', { current_asset_id: 'old' })
  const blocked = item(2, 'P 02', 'b.png', { clips_started: true })
  const rows = pairManualImagesByOrder(['b.webp', 'a.webp', 'c.webp'].map(name => ({ file: file(name) })), [first, blocked])
  const checked = validateManualImages(rows, [{ ...first, current_asset_id: 'new' }, blocked])
  assert.match(checked[0].error, /đã đổi/)
  assert.match(checked[1].error, /Không thể tải/)
  assert.match(checked[2].error, /bỏ qua/)
  rows[2].item = first
  assert.equal(validateManualImages(rows, [first, blocked]).filter(row => !row.error).length, 0)
})

test('aspect preview measures oriented pixels and leaves unknown formats to server', async t => {
  const saved = globalThis.createImageBitmap
  t.after(() => { globalThis.createImageBitmap = saved })
  let closed = 0
  globalThis.createImageBitmap = async (file, options) => {
    assert.equal(options.imageOrientation, 'from-image')
    if (file.name === 'unknown') throw Error('decode unavailable')
    return { width: file.name === 'wide' ? 160 : 90, height: 160, close: () => { closed += 1 } }
  }
  assert.equal(await manualImageAspectWarning(file('wide')), true)
  assert.equal(await manualImageAspectWarning(file('portrait')), false)
  assert.equal(await manualImageAspectWarning(file('unknown')), null)
  assert.equal(closed, 2)
})

test('a blocked product surfaces its server reason', () => {
  const items = [item(1, 'P 01', 'a.png', { can_upload_manual: false, manual_upload_block_reason: 'Job đã lưu trữ.' })]
  const rows = matchManualImages([file('#01.png')], items)
  assert.equal(rows[0].error, 'Job đã lưu trữ.')
})

test('single-card upload takes the pinned product, no filename rules', () => {
  const items = [item(1, 'P 01', 'a.png'), item(2, 'P 02', 'b.png')]
  const rows = matchManualImages([file('whatever.png')], items, items[1])
  assert.equal(rows[0].item, items[1])
  assert.equal(rows[0].error, '')
})
