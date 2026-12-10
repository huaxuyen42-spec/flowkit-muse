/* Task 12D focused frontend contracts; native node:test + existing TypeScript compiler. */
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
const { MemoryRouter, Routes, Route } = require('react-router-dom')
const api = require('../src/production/deliveryApi.ts')
const helpers = require('../src/production/deliveryHelpers.ts')
const ui = require('../src/production/ProductionDeliveryPage.tsx')

const e = React.createElement
const html = el => renderToStaticMarkup(React.createElement(MemoryRouter, null, el))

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
const detail = { ...delivery, download_url: `${delivery.file_url}?download=true`, job_url: '/production/job1', batch_url: '/production/batches/b1', suggested_title: 'Video mẫu' }
const summary = { total: 3, total_bytes: 2048, by_status: { IN_REVIEW: { count: 1, bytes: 512 }, APPROVED: { count: 1, bytes: 1024 }, REJECTED: { count: 0, bytes: 0 }, PUBLISHED: { count: 0, bytes: 0 }, ARCHIVED: { count: 1, bytes: 512 } } }
const listPage = { total: 2, limit: 25, offset: 0, items: [delivery, { ...delivery, id: 'd2', status: 'PUBLISHED' }], by_status: { IN_REVIEW: 1, APPROVED: 0, REJECTED: 0, PUBLISHED: 1, ARCHIVED: 0 } }
const noop = () => {}
const baseActions = { draft: helpers.draftFromDelivery(delivery), errors: {}, onChange: noop, onSave: noop, onTransition: noop, onPublish: noop, onArchive: noop, onRestore: noop, onDelete: noop, onReload: noop, busy: false, stale: false, reviewNote: '', onReviewNoteChange: noop, reviewError: '', metadataError: '', publishError: '', lifecycleError: '', sourceUnavailable: false, onSourceError: noop }

test('strict parsers accept the Task 12C contracts and reject malformed responses', () => {
  assert.equal(api.parseDeliverySummary(summary).by_status.APPROVED.count, 1)
  assert.equal(api.parseDelivery(delivery).format_hint, 'SHORT')
  assert.equal(api.parseDeliveryDetail(detail).download_url, '/api/production/assets/asset1/file?download=true')
  assert.equal(api.parseDeliveryList(listPage).items.length, 2)
  assert.throws(() => api.parseDeliverySummary({ ...summary, by_status: {} }), /không hợp lệ/)
  assert.throws(() => api.parseDelivery({ ...delivery, status: 'SHIPPED' }), /không hợp lệ/)
  assert.throws(() => api.parseDelivery({ ...delivery, final_sha256: 42 }), /không hợp lệ/)
  assert.throws(() => api.parseDeliveryDetail({ ...detail, job_url: undefined }), /không hợp lệ/)
  assert.throws(() => api.parseDeliveryList({ ...listPage, total: -1 }), /không hợp lệ/)
})

test('routing registers delivery list and detail before the dynamic job route', () => {
  const app = fs.readFileSync(path.resolve(__dirname, '../src/App.tsx'), 'utf8')
  for (const route of ['/production/deliveries', '/production/deliveries/:id']) assert.ok(app.includes(`path="${route}"`), route)
  assert.ok(app.indexOf('path="/production/deliveries"') < app.indexOf('path="/production/:id"'))
  assert.ok(app.indexOf('path="/production/deliveries/:id"') < app.indexOf('path="/production/:id"'))
  assert.ok(app.includes('to="/production/deliveries"') && app.includes('Thư viện giao hàng'))
  const markup = renderToStaticMarkup(e(MemoryRouter, { initialEntries: ['/production/deliveries'] }, e(Routes, null, e(Route, { path: '/production/deliveries', element: e(ui.ProductionDeliveryListPage) }), e(Route, { path: '/production/:id', element: () => e('div', null, 'JOB PAGE') }))))
  assert.ok(markup.includes('Thư viện giao hàng'))
  assert.ok(markup.includes('Đang tải thư viện giao hàng…'))
  assert.doesNotMatch(markup, /JOB PAGE/)
  const pages = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionPages.tsx'), 'utf8')
  assert.ok(pages.includes('to="/production/deliveries"'))
})

test('list renders Vietnamese status vocabulary, authoritative summary counts, and rows', () => {
  const strip = html(e(ui.DeliverySummaryStrip, { summary }))
  for (const text of ['Cần duyệt', 'Đã duyệt', 'Từ chối', 'Đã xuất bản', 'Đã lưu trữ', 'Tất cả']) assert.ok(strip.includes(text), text)
  assert.ok(strip.includes('>3<'))
  const rows = html(e('div', null, listPage.items.map(item => e(ui.DeliveryRow, { item }))))
  for (const text of ['Video khai trương', 'KOL dọc', '12.5 giây', '1.5 kB', '1080×1920', 'SHORT', 'job1', '/production/deliveries/d1', '/production/job1']) assert.ok(rows.includes(text), text)
  assert.ok(html(e(ui.DeliveryRow, { item: { ...delivery, status: 'REJECTED' } })).includes('Từ chối'))
})

test('list keeps tabs, filters, and pagination as URL state with distinct empty states', () => {
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  assert.match(page, /useSearchParams/)
  for (const key of ["'status'", "'q'", "'preset'", "'material'", "'orientation'", "'from'", "'to'", "'limit'", "'offset'"]) assert.match(page, new RegExp(`params\\.get\\(${key}`))
  assert.match(page, /setParams\(next, \{ replace: true \}\)/)
  assert.match(page, /Bộ lọc và trang hiện tại được lưu trong URL/)
  assert.match(page, /Đang tải thư viện giao hàng/)
  assert.match(page, /Không có mục phù hợp bộ lọc/)
  assert.match(page, /Chưa có giao hàng nào/)
  assert.match(page, /Xoá bộ lọc/)
  assert.match(page, /Trang trước/)
  assert.match(page, /Trang sau/)
  assert.ok(html(e(ui.DeliveryEmptyState, { filtered: false })).includes('Chưa có giao hàng nào'))
  assert.ok(html(e(ui.DeliveryEmptyState, { filtered: true, onClearFilters: noop })).includes('Không có mục phù hợp bộ lọc'))
})

test('invalid URL date filters are flagged instead of silently broadening the query', () => {
  assert.equal(helpers.dateRangeParams('2026-01-01', '2026-01-31').invalid, false)
  assert.ok(typeof helpers.dateRangeParams('2026-01-01', '2026-01-31').date_to === 'string')
  assert.equal(helpers.dateRangeParams('not-a-date', '').invalid, true)
  assert.equal(helpers.dateRangeParams('', '2026-13-99').invalid, true)
  assert.equal(helpers.dateRangeParams('', '').date_from, undefined)
})

test('export URLs preserve the current filter set and use the Task 12C export API', () => {
  const filters = { status: 'IN_REVIEW', material: 'realistic', orientation: 'VERTICAL', search: 'video', date_from: '2026-01-01T00:00:00.000Z' }
  assert.equal(api.deliveryExportUrl(filters, 'json'), '/api/production/deliveries/export?status=IN_REVIEW&material=realistic&orientation=VERTICAL&search=video&from=2026-01-01T00%3A00%3A00.000Z&format=json')
  assert.equal(api.deliveryExportUrl({}, 'csv'), '/api/production/deliveries/export?format=csv')
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  // Task 12E: anchors export the scope-selected filter set (current tab/filters by default).
  assert.match(page, /deliveryExportUrl\(exportFilters\(filters, exportScope\), 'json'\)/)
  assert.match(page, /deliveryExportUrl\(exportFilters\(filters, exportScope\), 'csv'\)/)
  assert.match(page, /Xuất JSON/)
  assert.match(page, /Xuất CSV/)
})

test('client builds authoritative URLs and bodies; DELETE handles the 204 contract', async () => {
  const calls = []
  const nativeFetch = global.fetch
  global.fetch = async (input, init) => {
    calls.push({ input: String(input), init: init || {} })
    const url = String(input)
    const body = url.includes('limit=25') || url.includes('/export') ? listPage : delivery
    return { ok: true, status: 200, json: async () => body, text: async () => '' }
  }
  try {
    await api.deliveryAPI.list({ status: 'APPROVED', search: 'abc' }, 25, 50)
    await api.deliveryAPI.update('d1', { expected_updated_at: 't1', status: 'APPROVED' })
    await api.deliveryAPI.publish('d1', { expected_updated_at: 't1' })
    await api.deliveryAPI.archive('d1', 't1')
    await api.deliveryAPI.restore('d1', 't1')
    await api.deliveryAPI.remove('d1')
  } finally {
    global.fetch = nativeFetch
  }
  assert.ok(calls[0].input.startsWith('/api/production/deliveries?'))
  assert.ok(calls[0].input.includes('status=APPROVED') && calls[0].input.includes('search=abc') && calls[0].input.includes('limit=25') && calls[0].input.includes('offset=50'))
  assert.equal(calls[1].input, '/api/production/deliveries/d1')
  assert.equal(calls[1].init.method, 'PATCH')
  assert.ok(calls[1].init.body.includes('expected_updated_at'))
  assert.equal(calls[2].input, '/api/production/deliveries/d1/publish')
  assert.equal(calls[3].input, '/api/production/deliveries/d1/archive')
  assert.equal(calls[4].input, '/api/production/deliveries/d1/archive?expected_updated_at=t1')
  assert.equal(calls[4].init.method, 'DELETE')
  assert.equal(calls[5].init.method, 'DELETE')
})

test('detail renders identity, provenance, safe confined media, and job/batch links without host paths', () => {
  const markup = html(e(ui.DeliveryDetailView, { delivery: detail, actions: baseActions }))
  for (const text of ['Video khai trương', 'Tải video cuối', 'asset1', '1.5 kB', '12.5 giây', '1080×1920', 'KOL dọc', 'realistic', '/production/job1', '/production/batches/b1', '/api/production/assets/asset1/file?download=true', 'Xem job', 'Xem batch', 'Thư viện giao hàng']) assert.ok(markup.includes(text), text)
  assert.ok(markup.includes(`src="${detail.file_url}"`))
  assert.doesNotMatch(markup, /[A-Za-z]:\\\\/)
  assert.doesNotMatch(markup, /\/output\//)
  assert.doesNotMatch(markup, /file:\/\//)
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  assert.ok(page.includes('DELIVERY_SOURCE_UNAVAILABLE'))
  assert.ok(page.includes('onError={actions.onSourceError}'))
})

test('review workflow mirrors the backend state machine exactly', () => {
  const backend = fs.readFileSync(path.resolve(__dirname, '../../agent/db/production_delivery.py'), 'utf8')
  const catalog = backend.match(/ALLOWED_TRANSITIONS = \{[\s\S]*?\n\}/)
  assert.ok(catalog, 'backend ALLOWED_TRANSITIONS must exist')
  for (const [status, targets] of Object.entries(helpers.REVIEW_TRANSITIONS)) {
    if (status === 'ARCHIVED') continue
    const inner = catalog[0].match(new RegExp(`"${status}": frozenset\\(\\{([^}]*)\\}`))
    const backendTargets = inner ? [...inner[1].matchAll(/"([A-Z_]+)"/g)].map(match => match[1]).sort() : []
    assert.deepEqual([...targets].sort(), backendTargets, status)
  }
  assert.ok(helpers.reviewActions('IN_REVIEW').canApprove && helpers.reviewActions('IN_REVIEW').canReject)
  assert.ok(helpers.reviewActions('APPROVED').canPublish && helpers.reviewActions('APPROVED').canReopen)
  assert.ok(helpers.reviewActions('REJECTED').canReopen && !helpers.reviewActions('REJECTED').canPublish)
  assert.ok(!helpers.reviewActions('PUBLISHED').canApprove && !helpers.reviewActions('PUBLISHED').canReopen)
  assert.ok(helpers.reviewActions('ARCHIVED').canRestore && !helpers.reviewActions('ARCHIVED').canApprove)
})

test('review card confirms transitions, requires a rejection note, and treats PUBLISHED as terminal', () => {
  const inReview = html(e(ui.DeliveryReviewCard, { delivery, note: '', onNoteChange: noop, onTransition: noop, busy: false, error: '', disabled: false }))
  for (const text of ['Duyệt', 'Từ chối']) assert.ok(inReview.includes(text), text)
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  assert.match(page, /Đưa về cần duyệt/)
  assert.match(page, /validateRejectNote/)
  assert.match(page, /review_note/)
  assert.match(page, /Bạn chắc chắn chuyển sang/)
  assert.match(page, /Ghi chú duyệt \(bắt buộc khi từ chối\)/)
  const helpersSource = fs.readFileSync(path.resolve(__dirname, '../src/production/deliveryHelpers.ts'), 'utf8')
  assert.ok(helpersSource.includes('Từ chối cần ghi chú duyệt nêu rõ lý do.'))
  assert.match(page, /Xác nhận \{DELIVERY_STATUS_TEXT\[pending\]\}/)
  const published = html(e(ui.DeliveryReviewCard, { delivery: { ...detail, status: 'PUBLISHED' }, note: '', onNoteChange: noop, onTransition: noop, busy: false, error: '', disabled: false }))
  assert.ok(published.includes('trạng thái kết thúc'))
  const rejected = html(e(ui.DeliveryReviewCard, { delivery: { ...detail, status: 'REJECTED', review_note: 'Thiếu chữ trong video' }, note: '', onNoteChange: noop, onTransition: noop, busy: false, error: '', disabled: false }))
  assert.ok(rejected.includes('Lý do từ chối'))
})

test('metadata editor edits only approved fields; identity and provenance stay immutable', () => {
  const payload = helpers.buildDeliveryUpdate(detail, { ...helpers.draftFromDelivery(detail), title: 'Tiêu đề mới', tagsText: 'a, b', description: '', channel: '', language: '', published_url: 'https://example.com/v', notes: 'ghi chú' })
  assert.equal(payload.expected_updated_at, detail.updated_at)
  assert.equal(payload.title, 'Tiêu đề mới')
  assert.deepEqual(payload.tags, ['a', 'b'])
  assert.equal(payload.description, null)
  assert.equal(payload.published_url, 'https://example.com/v')
  for (const forbidden of ['job_id', 'final_asset_id', 'final_sha256', 'final_size_bytes', 'final_duration', 'final_width', 'final_height', 'final_fps', 'audio_present', 'status', 'preset_id', 'clip_count', 'created_at', 'reviewed_at', 'published_at']) assert.ok(!(forbidden in payload), forbidden)
  assert.deepEqual(Object.keys(helpers.buildDeliveryUpdate(detail, helpers.draftFromDelivery(detail))), ['expected_updated_at'])
  const errors = helpers.validateDeliveryMetadata({ ...helpers.draftFromDelivery(detail), title: '   ', language: 'v', published_url: 'ftp://x', tagsText: 'x'.repeat(51) })
  assert.ok(errors.title && errors.language && errors.published_url && errors.tags)
  assert.deepEqual(helpers.validateDeliveryMetadata(helpers.draftFromDelivery(detail)), {})
  assert.ok(helpers.validateRejectNote('').length > 0 && helpers.validateRejectNote('x'.repeat(2001)).length > 0 && helpers.validateRejectNote('Thiếu chữ') === '')
  const form = html(e(ui.DeliveryMetadataForm, { draft: helpers.draftFromDelivery(detail), errors: { title: 'Tiêu đề là bắt buộc.' }, onChange: noop, onSave: noop, busy: false, error: '', stale: false, onReload: noop, disabled: false }))
  for (const text of ['Tiêu đề xuất bản', 'Mô tả / caption', 'Thẻ', 'Kênh', 'Ngôn ngữ', 'Thời gian xuất bản dự kiến', 'URL xuất bản', 'Ghi chú nội bộ', 'Lưu metadata', 'Tiêu đề là bắt buộc.']) assert.ok(form.includes(text), text)
  assert.ok(form.includes('không tự đăng tải'))
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  for (const immutable of ['final_sha256', 'final_size_bytes', 'final_duration', 'final_fps', 'audio_present']) {
    assert.ok(!page.includes(`key: '${immutable}'`), immutable)
  }
})

test('mark-published is approved-only and framed as recording evidence, not external upload', () => {
  const approved = html(e(ui.DeliveryPublishCard, { delivery: { ...detail, status: 'APPROVED' }, onPublish: noop, busy: false, error: '', disabled: false }))
  assert.ok(approved.includes('Đánh dấu đã xuất bản'))
  assert.ok(approved.includes('Ghi nhận bằng chứng xuất bản'))
  assert.ok(approved.includes('không thực hiện upload'))
  assert.equal(html(e(ui.DeliveryPublishCard, { delivery, onPublish: noop, busy: false, error: '', disabled: false })), '')
  assert.equal(html(e(ui.DeliveryPublishCard, { delivery: { ...detail, status: 'PUBLISHED' }, onPublish: noop, busy: false, error: '', disabled: false })), '')
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  assert.match(page, /Xác nhận đã xuất bản/)
  assert.doesNotMatch(page, /youtube\.com\/upload|oauth|googleapis/i)
})

test('archive, restore, and metadata-only delete use confirmations that preserve media', () => {
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  assert.match(page, /Xác nhận lưu trữ/)
  assert.match(page, /Bỏ lưu trữ/)
  assert.match(page, /khôi phục trả về trạng thái trước đó/)
  assert.match(page, /Xoá mục giao hàng chỉ xoá bản ghi theo dõi, không xoá video/)
  assert.match(page, /Xác nhận xoá bản ghi \(giữ nguyên video\)/)
  assert.match(page, /không có media nào bị xoá hay dọn dẹp nào được chạy/)
  assert.match(page, /xoá mục giao hàng không xoá video/)
  const archived = html(e(ui.DeliveryLifecycleCard, { delivery: { ...detail, status: 'ARCHIVED' }, onArchive: noop, onRestore: noop, onDelete: noop, busy: false, error: '', disabled: false }))
  assert.ok(archived.includes('Bỏ lưu trữ'))
  assert.ok(archived.includes('Xoá bản ghi giao hàng'))
  assert.ok(!archived.includes('>Lưu trữ<'))
  const detailView = html(e(ui.DeliveryDetailView, { delivery: { ...detail, status: 'ARCHIVED', previous_status: 'APPROVED' }, actions: baseActions }))
  assert.ok(detailView.includes('Mục đã lưu trữ'))
  assert.ok(detailView.includes('Trạng thái trước lưu trữ'))
})

test('stale updates are a first-class UX state with a safe reload that preserves unsaved text', () => {
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  assert.match(page, /STALE_UPDATE/)
  assert.match(page, /nội dung chưa lưu vẫn còn trong biểu mẫu/)
  assert.match(page, /Tải lại dữ liệu mới/)
  assert.match(page, /if \(code === 'STALE_UPDATE'\) setStale\(true\)/)
  assert.match(page, /onReload: \(\) => \{ if \(id\) void reloadKeepDraft\(\) \}/)
  assert.match(page, /operator's unsaved text/)
  assert.match(page, /reloadKeepDraft/)
  const stale = html(e(ui.DeliveryMetadataForm, { draft: helpers.draftFromDelivery(detail), errors: {}, onChange: noop, onSave: noop, busy: false, error: '', stale: true, onReload: noop, disabled: false }))
  assert.ok(stale.includes('đã thay đổi từ lúc bạn mở'))
  const view = html(e(ui.DeliveryDetailView, { delivery: detail, actions: { ...baseActions, stale: true } }))
  assert.ok(view.includes('STALE_UPDATE'))
})

test('backend error codes surface as specific operator messages, never a generic wall', () => {
  const stale = new Error('API 409: ' + JSON.stringify({ detail: { code: 'STALE_UPDATE', message: 'This delivery changed elsewhere; reload and retry.' } }))
  assert.equal(api.deliveryErrorCode(stale).code, 'STALE_UPDATE')
  assert.equal(api.deliveryErrorCode(stale).status, 409)
  assert.equal(api.deliveryErrorCode(new Error('API 404: ' + JSON.stringify({ detail: { code: 'DELIVERY_NOT_FOUND', message: 'x' } }))).code, 'DELIVERY_NOT_FOUND')
  assert.equal(api.deliveryErrorCode(new Error('API 409: ' + JSON.stringify({ detail: { code: 'DELIVERY_NOT_APPROVED', message: 'x' } }))).code, 'DELIVERY_NOT_APPROVED')
  assert.equal(api.deliveryErrorCode(new Error('API 422: ' + JSON.stringify({ detail: [{ msg: 'bad' }] }))).code, 'VALIDATION_ERROR')
  assert.equal(api.deliveryErrorCode(new Error('API 500: not json')).code, '')
  assert.ok(helpers.deliveryErrorText(stale).includes('đã thay đổi từ lúc bạn mở'))
  assert.ok(helpers.deliveryErrorText(new Error('API 409: ' + JSON.stringify({ detail: { code: 'DELIVERY_ARCHIVED', message: 'x' } }))).includes('bỏ lưu trữ'))
  assert.ok(helpers.deliveryErrorText(new Error('API 409: ' + JSON.stringify({ detail: { code: 'INVALID_TRANSITION', message: 'x' } }))).includes('không hợp lệ'))
  assert.ok(helpers.deliveryErrorText(new Error('API 422: ' + JSON.stringify({ detail: { code: 'REVIEW_NOTE_REQUIRED', message: 'x' } }))).includes('ghi chú duyệt'))
  assert.ok(helpers.deliveryErrorText(new Error('mạng lỗi')).includes('mạng lỗi'))
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  for (const code of ['DELIVERY_NOT_FOUND', 'STALE_UPDATE', 'DELIVERY_ARCHIVED', 'DELIVERY_NOT_APPROVED', 'INVALID_TRANSITION', 'REVIEW_NOTE_REQUIRED']) assert.ok(fs.readFileSync(path.resolve(__dirname, '../src/production/deliveryHelpers.ts'), 'utf8').includes(`${code}:`), code)
  const detailView = html(e(ui.DeliveryDetailView, { delivery: detail, actions: { ...baseActions, reviewError: helpers.deliveryErrorText(new Error('API 409: ' + JSON.stringify({ detail: { code: 'INVALID_TRANSITION', message: 'x' } }))) } }))
  assert.ok(detailView.includes('không hợp lệ theo quy trình duyệt'))
})

test('detail container handles 404 as not-found with a safe return path', () => {
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionDeliveryPage.tsx'), 'utf8')
  assert.match(page, /DELIVERY_NOT_FOUND'\) setNotFound\(true\)/)
  assert.match(page, /Về thư viện giao hàng/)
  assert.match(page, /Đang tải chi tiết giao hàng/)
})
