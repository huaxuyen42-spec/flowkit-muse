/* Task 12E focused frontend contracts: intake parsers/helpers, job/batch intake UI,
 * bulk review, export polish, and shared operator copy. Native node:test + the
 * existing TypeScript transpile hook (same harness as delivery.test.cjs). */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')
const resolve = Module._resolveFilename
Module._resolveFilename = function (name, ...args) { return resolve.call(this, name.startsWith('@/') ? path.resolve(__dirname, '../src', name.slice(2)) : name, ...args) }
for (const ext of ['.ts', '.tsx']) require.extensions[ext] = (module, filename) => module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true } }).outputText, filename)
require.extensions['.css'] = () => {}
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
const { MemoryRouter } = require('react-router-dom')
const api = require('../src/production/deliveryApi.ts')
const helpers = require('../src/production/deliveryIntakeHelpers.ts')
const ui = require('../src/production/DeliveryIntake.tsx')
const library = require('../src/production/ProductionDeliveryPage.tsx')

const e = React.createElement
const html = el => renderToStaticMarkup(React.createElement(MemoryRouter, null, el))
const src = name => fs.readFileSync(path.resolve(__dirname, '../src/production', name), 'utf8')
const noop = () => {}
const apiError = (status, code) => new Error(`API ${status}: ${JSON.stringify({ detail: { code, message: 'x' } })}`)

const delivery = {
  id: 'd1', job_id: 'job1', final_asset_id: 'asset1', final_sha256: 'a'.repeat(64),
  final_size_bytes: 1536, final_duration: 12.5, final_width: 1080, final_height: 1920,
  final_fps: 30, audio_present: true, orientation: 'VERTICAL', material: 'realistic',
  flowkit_project_id: '11111111-1111-4111-8111-111111111111', preset_id: 'preset1',
  preset_name_at_creation: 'KOL dọc', clip_count: 3, title: 'Video khai trương',
  description: 'Mô tả', tags: ['khuyenmai'], channel: 'Kênh chính', language: 'vi',
  scheduled_for: null, published_url: null, status: 'IN_REVIEW', review_note: null,
  notes: null, previous_status: null, job_created_at: '2026-09-01T00:00:00Z',
  created_at: '2026-09-02T00:00:00Z', updated_at: '2026-09-02T01:00:00Z',
  reviewed_at: null, published_at: null, archived_at: null,
  format_hint: 'SHORT', file_url: '/api/production/assets/asset1/file',
}
const eligibleState = { job_id: 'job1', eligible: true, reason: null, delivery_id: null, delivery_status: null, delivery: null }
const ineligibleState = { job_id: 'job2', eligible: false, reason: 'FINAL_UNVERIFIED', delivery_id: null, delivery_status: null, delivery: null }
const existingState = { job_id: 'job1', eligible: true, reason: null, delivery_id: 'd1', delivery_status: 'IN_REVIEW', delivery }
const report = {
  created: [delivery],
  existing: [{ ...delivery, id: 'd2', job_id: 'job2', title: 'Video hai', status: 'APPROVED' }],
  skipped: [{ job_id: 'job3', reason: 'NO_FINAL' }],
}

test('parseJobDelivery accepts the helper contract and rejects inconsistent state', () => {
  assert.equal(api.parseJobDelivery(eligibleState).eligible, true)
  assert.equal(api.parseJobDelivery(ineligibleState).reason, 'FINAL_UNVERIFIED')
  assert.equal(api.parseJobDelivery(existingState).delivery.id, 'd1')
  assert.throws(() => api.parseJobDelivery({ ...eligibleState, eligible: 'yes' }), /không hợp lệ/)
  assert.throws(() => api.parseJobDelivery({ ...ineligibleState, reason: 'raw backend text' }), /không hợp lệ/)
  assert.throws(() => api.parseJobDelivery({ ...eligibleState, delivery_id: 'd9' }), /không hợp lệ/)
  assert.throws(() => api.parseJobDelivery({ ...existingState, delivery: { ...delivery, id: 'other' } }), /không hợp lệ/)
  assert.throws(() => api.parseJobDelivery({ ...existingState, delivery_status: 'APPROVED' }), /không hợp lệ/)
  const noDeliveryKey = { ...eligibleState }
  delete noDeliveryKey.delivery
  assert.throws(() => api.parseJobDelivery(noDeliveryKey), /không hợp lệ/)
})

test('parseBulkReport keeps reason codes and rejects raw text or malformed rows', () => {
  const parsed = api.parseBulkReport(report)
  assert.equal(parsed.created.length, 1)
  assert.equal(parsed.existing[0].status, 'APPROVED')
  assert.deepEqual(parsed.skipped, [{ job_id: 'job3', reason: 'NO_FINAL' }])
  assert.throws(() => api.parseBulkReport({ ...report, skipped: [{ job_id: 'job3', reason: 'disk broke' }] }), /không hợp lệ/)
  assert.throws(() => api.parseBulkReport({ ...report, created: [{ ...delivery, status: 'SHIPPED' }] }), /không hợp lệ/)
  assert.throws(() => api.parseBulkReport({ created: [], existing: [] }), /không hợp lệ/)
})

test('intake reason vocabulary covers every backend code and never leaks internals', () => {
  for (const code of ['NOT_COMPLETED', 'NO_FINAL', 'FINAL_UNVERIFIED', 'ARCHIVED_JOB', 'NOT_FOUND', 'JOB_NOT_FOUND']) {
    assert.ok(helpers.INTAKE_REASON_TEXT[code], code)
    assert.ok(helpers.intakeReasonText(code).length > 10, code)
  }
  assert.ok(helpers.intakeReasonText('SOMETHING_NEW').includes('SOMETHING_NEW'))
  assert.equal(helpers.intakeErrorText(apiError(409, 'IDEMPOTENCY_CONFLICT')), helpers.INTAKE_REASON_TEXT.IDEMPOTENCY_CONFLICT)
  assert.ok(helpers.intakeErrorText(apiError(422, 'IDEMPOTENCY_KEY_REQUIRED')).includes('khoá chống trùng'))
  assert.ok(helpers.intakeErrorText(apiError(500, 'UNEXPECTED')).includes('UNEXPECTED'))
  const network = helpers.intakeErrorText(new Error('TypeError: fetch failed'))
  assert.ok(!network.includes('fetch failed'))
  assert.ok(network.includes('agent'))
})

test('chunking, derived keys and helper batches are deterministic and deduplicating', () => {
  assert.deepEqual(helpers.chunkJobIds(['a', 'b', 'a', ' ', 'c']), [['a', 'b', 'c']])
  const ids = Array.from({ length: 120 }, (_, index) => `job-${index}`)
  assert.deepEqual(helpers.chunkJobIds(ids).map(chunk => chunk.length), [50, 50, 20])
  assert.equal(helpers.BULK_INTAKE_CHUNK, 50)
  assert.equal(helpers.bulkIntakeKey('base', 0), 'base.0')
  assert.equal(helpers.bulkIntakeKey('base', 2), 'base.2')
  assert.deepEqual(helpers.helperJobBatches(Array.from({ length: 12 }, (_, i) => `j${i}`)).map(chunk => chunk.length), [5, 5, 2])
})

test('bulk report totals/rows preserve backend order, reasons and per-item links', () => {
  assert.deepEqual(helpers.bulkIntakeTotals(report), { requested: 3, created: 1, existing: 1, skipped: 1 })
  const rows = helpers.bulkIntakeRows(report, { job3: 'Video ba' })
  assert.equal(rows.length, 3)
  assert.equal(rows[0].kind, 'created')
  assert.equal(rows[2].name, 'Video ba')
  assert.equal(rows[2].reasonText, helpers.INTAKE_REASON_TEXT.NO_FINAL)
  const merged = helpers.mergeBulkReports([report, { created: [], existing: [delivery], skipped: [] }])
  assert.equal(merged.existing.length, 2)
  const markup = html(e(ui.BulkIntakeReport, { report, names: { job3: 'Video ba' } }))
  for (const text of ['Kết quả gửi hàng loạt', 'Yêu cầu', 'Bản ghi mới tạo', 'Đã có từ trước', 'Bỏ qua', 'Video ba', 'mã: NO_FINAL', '/production/job3', '/production/deliveries/d1', '/production/deliveries/d2']) assert.ok(markup.includes(text), text)
  assert.ok(markup.indexOf('Bản ghi mới tạo') < markup.indexOf('Đã có từ trước'))
  assert.ok(markup.indexOf('Đã có từ trước') < markup.indexOf('Bỏ qua'))
  assert.ok(html(e(ui.BulkIntakeReport, { report: { created: [], existing: [], skipped: [] } })).includes('không trả về mục nào'))
})

test('job delivery panel gates on completion and replays one idempotency key', () => {
  const draft = html(e(ui.JobDeliveryPanel, { job: { id: 'job1', status: 'DRAFT' } }))
  assert.ok(draft.includes('Gửi vào Thư viện giao hàng mở sau khi video hoàn tất'))
  assert.ok(draft.includes('/production/deliveries'))
  assert.ok(!draft.includes('Đang kiểm tra'))
  const done = html(e(ui.JobDeliveryPanel, { job: { id: 'job1', status: 'COMPLETED' } }))
  assert.ok(done.includes('Đang kiểm tra trạng thái giao hàng'))
  assert.ok(done.includes('không thực hiện upload lên YouTube'))
  const source = src('DeliveryIntake.tsx')
  assert.match(source, /if \(busy\) return/)
  assert.match(source, /if \(!keyRef\.current\) keyRef\.current = newIntakeKey\(\)/)
  assert.match(source, /deliveryAPI\.create\(job\.id, keyRef\.current\)/)
  assert.match(source, /deliveryAPI\.jobDelivery\(job\.id\)/)
  assert.ok(source.includes('Gửi vào Thư viện giao hàng'))
  assert.ok(source.includes('disabled={busy}'))
  assert.ok(source.includes('Chưa thể gửi vào Thư viện giao hàng'))
  assert.ok(source.includes('Mở chi tiết giao hàng'))
})

test('batch intake covers only completed jobs and reruns converge server-side', () => {
  const job = (id, status) => ({ id, name: `Video ${id}`, status })
  const batch = { id: 'b1', items: [
    { job_id: 'j1', job: job('j1', 'COMPLETED') },
    { job_id: 'j2', job: job('j2', 'FAILED') },
    { job_id: 'j1', job: job('j1', 'COMPLETED') },
  ] }
  assert.deepEqual(helpers.batchIntakeCandidates(batch), [{ id: 'j1', name: 'Video j1' }])
  const empty = html(e(ui.BatchDeliveryIntake, { batch: { id: 'b2', items: [{ job_id: 'j2', job: job('j2', 'FAILED') }] } }))
  assert.ok(empty.includes('chưa có video nào hoàn tất'))
  const markup = html(e(ui.BatchDeliveryIntake, { batch }))
  for (const text of ['Giao hàng', 'Gửi các final đã hoàn tất', 'Mở Thư viện giao hàng']) assert.ok(markup.includes(text), text)
  assert.ok(markup.includes(helpers.INTAKE_MEDIA_COPY))
  assert.ok(markup.includes('Storage &amp; Cleanup'))
  assert.ok(markup.includes('không thực hiện upload lên YouTube'))
  const source = src('DeliveryIntake.tsx')
  assert.match(source, /deliveryAPI\.bulkCreate\(chunks\[index\], bulkIntakeKey\(baseKeyRef\.current, index\)\)/)
  assert.match(source, /helperJobBatches\(candidates\.map/)
  assert.match(source, /deliveryAPI\.jobDelivery\(id\)/)
  assert.ok(source.includes('Gửi lại (không tạo trùng)'))
  assert.ok(source.includes('Xác nhận gửi'))
  assert.ok(source.includes('mergeBulkReports'))
})

test('bulk review mirrors the single-record state machine with per-item concurrency keys', async () => {
  assert.ok(helpers.bulkReviewBlockedReason('ARCHIVED', 'APPROVED').includes('lưu trữ'))
  assert.equal(helpers.bulkReviewBlockedReason('IN_REVIEW', 'APPROVED'), '')
  assert.ok(helpers.bulkReviewBlockedReason('IN_REVIEW', 'PUBLISHED').includes('Không hợp lệ'))
  assert.equal(helpers.bulkReviewBlockedReason('APPROVED', 'PUBLISHED'), '')
  assert.ok(helpers.bulkReviewBlockedReason('PUBLISHED', 'IN_REVIEW').includes('Không hợp lệ'))
  const payload = helpers.bulkReviewPayload(delivery, 'REJECTED', '  thiếu nhạc  ')
  assert.equal(payload.expected_updated_at, delivery.updated_at)
  assert.equal(payload.status, 'REJECTED')
  assert.equal(payload.review_note, 'thiếu nhạc')

  const updates = []
  const ok = await helpers.executeBulkReview([delivery, { ...delivery, id: 'd2' }], 'APPROVED', '', async (id, body) => { updates.push([id, body]); return { ...delivery, id, status: 'APPROVED' } })
  assert.equal(ok.totals.updated, 2)
  assert.deepEqual(updates.map(([id]) => id), ['d1', 'd2'])
  assert.equal(updates[0][1].expected_updated_at, delivery.updated_at)

  const blankNote = await helpers.executeBulkReview([delivery], 'REJECTED', '   ', async () => { throw new Error('must not call') })
  assert.equal(blankNote.totals.skipped, 1)
  assert.equal(blankNote.rows[0].outcome, 'skipped')

  const archived = await helpers.executeBulkReview([{ ...delivery, status: 'ARCHIVED' }], 'APPROVED', '', async () => { throw new Error('must not call') })
  assert.equal(archived.rows[0].outcome, 'skipped')
  assert.ok(archived.rows[0].detail.includes('lưu trữ'))

  const stale = await helpers.executeBulkReview([delivery], 'APPROVED', '', async () => { throw apiError(409, 'STALE_UPDATE') })
  assert.equal(stale.rows[0].outcome, 'stale')
  assert.equal(stale.totals.failed, 1)
  const missing = await helpers.executeBulkReview([delivery], 'APPROVED', '', async () => { throw apiError(404, 'DELIVERY_NOT_FOUND') })
  assert.equal(missing.rows[0].outcome, 'missing')
  const refused = await helpers.executeBulkReview([delivery], 'APPROVED', '', async () => { throw apiError(409, 'INVALID_TRANSITION') })
  assert.equal(refused.rows[0].outcome, 'failed')
})

test('bulk review panel renders actions, confirmation and a per-item report', () => {
  const panel = html(e(ui.DeliveryBulkReview, { items: [delivery], onDone: noop, onClear: noop }))
  assert.ok(panel.includes('Duyệt hàng loạt (1 mục đã chọn)'))
  for (const text of ['Duyệt', 'Từ chối', 'Đưa về cần duyệt', 'Ghi nhận đã xuất bản', 'Bỏ chọn']) assert.ok(panel.includes(text), text)
  assert.ok(!panel.includes('Ghi chú từ chối (bắt buộc)'))
  assert.equal(html(e(ui.DeliveryBulkReview, { items: [] })), '')
  const reportView = html(e(ui.BulkReviewReportView, { report: {
    action: 'APPROVED',
    rows: [
      { id: 'd1', title: 'Video khai trương', from: 'IN_REVIEW', outcome: 'updated', detail: 'Đã chuyển sang Đã duyệt.' },
      { id: 'd2', title: 'Video hai', from: 'APPROVED', outcome: 'stale', detail: 'x' },
      { id: 'd3', title: 'Video ba', from: 'ARCHIVED', outcome: 'skipped', detail: 'y' },
    ],
    totals: { requested: 3, updated: 1, skipped: 1, failed: 1 },
  } }))
  for (const text of ['Kết quả duyệt hàng loạt', 'Đã cập nhật', 'STALE_UPDATE', 'Bỏ qua', '/production/deliveries/d3', 'khoá chống ghi đè']) assert.ok(reportView.includes(text), text)
})

test('export scopes stay backend-served and keep non-status filters', () => {
  assert.deepEqual(helpers.exportFilters({ status: 'REJECTED', material: 'realistic' }, 'current'), { status: 'REJECTED', material: 'realistic' })
  assert.deepEqual(helpers.exportFilters({ status: 'REJECTED', material: 'realistic' }, 'APPROVED'), { status: 'APPROVED', material: 'realistic' })
  assert.deepEqual(helpers.exportFilters({}, 'PUBLISHED'), { status: 'PUBLISHED' })
  assert.equal(helpers.EXPORT_SCOPES.length, 3)
  assert.ok(helpers.formatHintText({ format_hint: 'SHORT', orientation: 'VERTICAL' }).includes('SHORT'))
  assert.ok(helpers.formatHintText({ format_hint: 'LONG', orientation: 'HORIZONTAL' }).includes('LONG'))
  const facts = html(e(library.DeliveryIdentityFacts, { delivery }))
  assert.ok(facts.includes('gợi ý video ngắn'))
  const page = src('ProductionDeliveryPage.tsx')
  assert.ok(page.includes('Phạm vi xuất'))
  assert.match(page, /deliveryExportUrl\(exportFilters\(filters, exportScope\), 'json'\)/)
  assert.match(page, /deliveryExportUrl\(exportFilters\(filters, exportScope\), 'csv'\)/)
  assert.ok(page.includes('EXPORT_SCOPES'))
})

test('job, batch and library pages mount the Task 12E integration points', () => {
  const pages = src('ProductionPages.tsx')
  assert.match(pages, /<JobDeliveryPanel job=\{job\} \/>/)
  assert.match(pages, /<BatchDeliveryIntake batch=\{data\} \/>/)
  const listPage = src('ProductionDeliveryPage.tsx')
  assert.match(listPage, /<DeliveryBulkReview/)
  assert.match(listPage, /onToggleSelect=\{toggleSelected\}/)
  assert.ok(listPage.includes('Chọn để duyệt hàng loạt'))
  const crossLinks = listPage.match(/STORAGE_CROSSLINK_COPY/g) || []
  assert.ok(crossLinks.length >= 2)
  assert.ok(listPage.includes('to="/production/storage"'))
})

test('shared copy preserves media-ownership and publish-preparation wording', () => {
  assert.equal(helpers.STORAGE_CROSSLINK_COPY, 'Final đã giao vẫn được bảo vệ như media chuẩn; xem Storage & Cleanup để kiểm kê.')
  assert.ok(helpers.MEDIA_PRESERVATION_COPY.includes('không xoá video'))
  assert.ok(helpers.ARCHIVE_MEANING_COPY.includes('không có media nào bị xoá'))
  assert.ok(helpers.PUBLISH_PREPARATION_COPY.includes('không thực hiện upload lên YouTube'))
  assert.ok(helpers.INTAKE_MEDIA_COPY.includes('không sao chép'))
  assert.ok(helpers.INTAKE_MEDIA_COPY.includes('không xoá media'))
})

test('intake and review code never touches media, cleanup, or external publishing', () => {
  for (const file of ['DeliveryIntake.tsx', 'deliveryIntakeHelpers.ts']) {
    const text = src(file)
    assert.doesNotMatch(text, /youtube\.com\/upload|googleapis|oauth/i)
    assert.doesNotMatch(text, /cleanup.*execute|method:\s*'DELETE'/)
  }
  const calls = [...new Set([...src('DeliveryIntake.tsx').matchAll(/deliveryAPI\.(\w+)/g)].map(match => match[1]))].sort()
  assert.deepEqual(calls, ['bulkCreate', 'create', 'jobDelivery', 'update'])
})
