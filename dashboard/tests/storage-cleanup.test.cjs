/* Task 11C focused frontend contracts; native node:test + existing TypeScript compiler. */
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
const api = require('../src/production/storageApi.ts')
const ui = require('../src/production/ProductionStoragePage.tsx')
const labels = require('../src/production/storageLabels.ts')

const policy = { policy_id: 'production-safe-retention-v1', name: 'Conservative', description: 'Fail closed', enabled_candidate_classes: ['OWNER_CONFINED_ORPHAN_REFERENCE'], minimum_ages: { OWNER_CONFINED_ORPHAN_REFERENCE: 30 } }
const totals = { total_count: 3, total_bytes: 2048, by_decision: { PROTECTED: { count: 1, bytes: 1024 }, CANDIDATE: { count: 1, bytes: 1024 }, UNKNOWN: { count: 1, bytes: 0 } } }
const item = { id: 'i1', run_id: 'r1', position: 1, owner_type: 'PRODUCTION_JOB', owner_id: 'owner-1', record_type: null, record_id: null, relative_path: 'owner-1/references/a.png', expected_root: 'production', reason_code: 'OWNER_CONFINED_ORPHAN_UNREACHABLE', decision: 'CANDIDATE', observed_size: 1024, observed_sha256: 'a'.repeat(64), observed_mtime_ns: 123, source_updated_at: null, source_evidence: { orphan: true } }
const run = { id: 'r1', lifecycle: 'READY', policy_snapshot: policy, scan_started_at: '2026-01-01T00:00:00Z', scan_completed_at: '2026-01-01T00:00:01Z', candidate_fingerprint: 'f'.repeat(64), candidate_count: 1, protected_count: 1, unknown_count: 1, candidate_bytes: 1024, protected_bytes: 1024, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:01Z', items: [item], totals }

test('strict parsers accept authoritative contracts and reject malformed responses instead of empty-safe rendering', () => {
  assert.equal(api.parseStorageSummary({ policy, ...totals }).by_decision.UNKNOWN.count, 1)
  assert.equal(api.parseInventory({ policy, total: 1, limit: 25, offset: 0, items: [item] }).items[0].decision, 'CANDIDATE')
  assert.equal(api.parseDryRun(run).candidate_fingerprint.length, 64)
  assert.throws(() => api.parseStorageSummary({ policy, total_count: 0, total_bytes: 0, by_decision: {} }), /không hợp lệ/)
  assert.throws(() => api.parseInventory({ policy, total: 0, limit: 25, offset: 0, items: [{ decision: 'SAFE' }] }), /không hợp lệ/)
  assert.throws(() => api.parseDryRun({ ...run, items: undefined }), /không hợp lệ/)
})

test('summary renders exact internal enums, Vietnamese explanations, counts and bytes', () => {
  const html = renderToStaticMarkup(React.createElement(ui.CleanupInventorySummary, { summary: { policy, ...totals } }))
  for (const value of ['PROTECTED', 'CANDIDATE', 'UNKNOWN', 'Được bảo vệ', 'Ứng viên', 'Chưa xác định']) assert.match(html, new RegExp(value))
  assert.match(html, /3/)
  assert.match(html, /2.*kB|2.*KB/i)
})

test('retention form exposes only approved candidate classes and validation-safe numeric controls', () => {
  const html = renderToStaticMarkup(React.createElement(ui.RetentionPolicyForm, { summary: { policy, ...totals }, value: { enabled_candidate_classes: ['OWNER_CONFINED_ORPHAN_REFERENCE'], minimum_ages: { OWNER_CONFINED_ORPHAN_REFERENCE: 30 } }, onChange() {}, errors: {} }))
  assert.match(html, /OWNER_CONFINED_ORPHAN_REFERENCE/)
  assert.match(html, /REPLACED_PRESET_KOL/)
  assert.match(html, /min="0"/)
  assert.match(html, /max="36500"/)
  assert.doesNotMatch(html, /path|đường dẫn tùy ý/i)
})

test('persisted dry-run detail renders fingerprint, ordered evidence, exclusions and changed-evidence warning without destructive controls', () => {
  const html = renderToStaticMarkup(React.createElement(MemoryRouter, null, React.createElement(ui.CleanupDryRunDetail, { run })))
  assert.match(html, /Dry run đã lưu/)
  assert.match(html, new RegExp('f'.repeat(64)))
  assert.match(html, /production\/owner-1\/references\/a.png/)
  assert.match(html, /OWNER_CONFINED_ORPHAN_UNREACHABLE/)
  assert.match(html, /xác thực lại/)
  assert.match(html, /KHÔNG XÓA DỮ LIỆU/)
  assert.doesNotMatch(html, /<button[^>]*>[^<]*(Xóa|Thực thi|Execute|Retry)/i)
})

const receipt = { action: 'execute', executed_at: '2026-01-01T00:00:02Z', deleted_count: 1, deleted_bytes: 1024, already_absent_count: 0, skipped_protected_count: 0, skipped_changed_count: 0, failed_retryable_count: 0, failed_terminal_count: 0, pending_count: 0, items: [{ id: 'i1', position: 1, owner_type: 'PRODUCTION_JOB', owner_id: 'owner-1', record_type: null, record_id: null, expected_root: 'production', relative_path: 'owner-1/references/a.png', expected_size: 1024, expected_sha256: 'a'.repeat(64), result_status: 'DELETED', actual_reclaimed_bytes: 1024, attempts: 1, error_code: null, error: null }] }

test('execution confirmation is bound to the persisted fingerprint and requires an explicit opt-in', () => {
  const html = renderToStaticMarkup(React.createElement(ui.CleanupConfirmation, { run, confirmed: false, busy: false, onConfirm() {}, onExecute() {}, onRetry() {} }))
  assert.match(html, new RegExp('f'.repeat(64)))
  assert.match(html, /Tôi xác nhận thực thi đúng dry run này/)
  assert.match(html, /Thực thi cleanup đã xác nhận/)
  assert.match(html, /disabled/)
  // Task11E: confirmation must show authoritative facts and never promise deletion.
  assert.match(html, /Đây là thực thi thật, không phải dry run/)
  assert.match(html, /xác thực lại/)
  assert.match(html, /Được bảo vệ/)
  assert.match(html, /Chưa xác định/)
  assert.match(html, /Chính sách/)
  assert.match(html, /Conservative/)
  assert.doesNotMatch(html, /đường dẫn tùy ý|local_path/i)
  const completed = { ...run, lifecycle: 'COMPLETED', receipt }
  assert.equal(renderToStaticMarkup(React.createElement(ui.CleanupConfirmation, { run: completed, confirmed: false, busy: false, onConfirm() {}, onExecute() {}, onRetry() {} })), '')
  const failed = { ...run, lifecycle: 'COMPLETED_WITH_ERRORS', receipt: { ...receipt, deleted_count: 0, failed_retryable_count: 1, items: [{ ...receipt.items[0], result_status: 'FAILED_RETRYABLE', actual_reclaimed_bytes: 0, error_code: 'IO_FAILURE' }] } }
  const retry = renderToStaticMarkup(React.createElement(ui.CleanupConfirmation, { run: failed, confirmed: false, busy: false, onConfirm() {}, onExecute() {}, onRetry() {} }))
  assert.match(retry, /Thử lại mục lỗi có thể thử lại/)
  assert.match(retry, /không bao giờ bị động vào/)
  assert.doesNotMatch(retry, /Tôi xác nhận thực thi đúng dry run này/)
})

test('retry controls appear only for backend-reported retryable failures', () => {
  const render = (value) => renderToStaticMarkup(React.createElement(ui.CleanupConfirmation, { run: value, confirmed: false, busy: false, onConfirm() {}, onExecute() {}, onRetry() {} }))
  const terminal = { ...run, lifecycle: 'COMPLETED_WITH_ERRORS', receipt: { ...receipt, deleted_count: 0, failed_terminal_count: 2, items: [{ ...receipt.items[0], result_status: 'FAILED_TERMINAL', actual_reclaimed_bytes: 0, error_code: 'CONFINEMENT_VIOLATION' }] } }
  assert.doesNotMatch(render(terminal), /Thử lại mục lỗi có thể thử lại/)
  assert.match(render(terminal), /không còn mục nào có thể thử lại/)
  const protectedOnly = { ...run, lifecycle: 'COMPLETED_WITH_ERRORS', receipt: { ...receipt, deleted_count: 0, skipped_protected_count: 2, skipped_changed_count: 1, items: [{ ...receipt.items[0], result_status: 'SKIPPED_PROTECTED', actual_reclaimed_bytes: 0, error_code: 'LIVE_REFERENCE' }] } }
  assert.doesNotMatch(render(protectedOnly), /Thử lại mục lỗi có thể thử lại/)
  assert.match(render(protectedOnly), /tạo dry run mới/)
})

test('receipt renders exact reclaimed bytes, per-item outcomes and Vietnamese result labels', () => {
  const html = renderToStaticMarkup(React.createElement(ui.CleanupReceiptView, { receipt }))
  assert.match(html, /Biên lai thực thi cleanup/)
  assert.match(html, /Đã xóa/)
  assert.match(html, /production\/owner-1\/references\/a.png/)
  assert.equal(api.parseDryRun({ ...run, receipt }).receipt.deleted_bytes, 1024)
  assert.throws(() => api.parseDryRun({ ...run, receipt: { ...receipt, deleted_bytes: -1 } }), /không hợp lệ/)
  assert.match(html, /Byte thu hồi/)
  const mixed = { ...receipt, deleted_count: 1, already_absent_count: 1, skipped_protected_count: 1, skipped_changed_count: 1, failed_retryable_count: 1, failed_terminal_count: 1, items: [
    receipt.items[0],
    { ...receipt.items[0], id: 'i2', result_status: 'ALREADY_ABSENT', actual_reclaimed_bytes: 0 },
    { ...receipt.items[0], id: 'i3', result_status: 'SKIPPED_PROTECTED', actual_reclaimed_bytes: 0, error_code: 'LIVE_REFERENCE' },
    { ...receipt.items[0], id: 'i4', result_status: 'SKIPPED_CHANGED', actual_reclaimed_bytes: 0, error_code: 'EVIDENCE_CHANGED' },
    { ...receipt.items[0], id: 'i5', result_status: 'FAILED_RETRYABLE', actual_reclaimed_bytes: 0, error_code: 'IO_FAILURE', attempts: 2 },
    { ...receipt.items[0], id: 'i6', result_status: 'FAILED_TERMINAL', actual_reclaimed_bytes: 0, error_code: 'CONFINEMENT_VIOLATION' },
  ] }
  const mixedHtml = renderToStaticMarkup(React.createElement(ui.CleanupReceiptView, { receipt: mixed }))
  for (const label of ['Tệp đã không còn', 'Bỏ qua — được bảo vệ', 'Bỏ qua — bằng chứng đã đổi', 'Lỗi — có thể thử lại', 'Lỗi vĩnh viễn — không xóa']) assert.match(mixedHtml, new RegExp(label))
  assert.equal(api.parseDryRun({ ...run, receipt: mixed }).receipt.items.length, 6)
})

test('inventory review exposes lifecycle labels, owner links and candidate classes', () => {
  const jobItem = { ...item, decision: 'PROTECTED', candidate_class: null, age_days: 12.5, source_evidence: { owner_lifecycle: { job_status: 'COMPLETED', job_archived: true } } }
  const planItem = { ...item, id: 'i2', owner_type: 'PRODUCTION_INPUT_BATCH', owner_id: 'plan-1', candidate_class: 'MATERIALIZED_INPUT_ASSET', age_days: 2, source_evidence: { owner_lifecycle: { plan_lifecycle: 'JOBS_CREATED', job_count: 2 } } }
  const presetItem = { ...item, id: 'i3', owner_type: 'PRODUCTION_PRESET', owner_id: 'preset-1', decision: 'CANDIDATE', candidate_class: 'REPLACED_PRESET_KOL', source_evidence: { owner_lifecycle: { preset_exists: true, preset_archived: true, kol_enabled: true } } }
  assert.match(labels.ownerLifecycleLabel(jobItem), /Job sản xuất · COMPLETED · đã lưu trữ/)
  assert.match(labels.ownerLifecycleLabel(planItem), /Kế hoạch Auto Batch · Đã tạo job nháp/)
  assert.match(labels.ownerLifecycleLabel(presetItem), /Preset · đã lưu trữ/)
  assert.equal(labels.candidateClassLabel(jobItem), '—')
  assert.match(labels.candidateClassLabel(presetItem), /KOL preset đã được thay thế/)
  const table = renderToStaticMarkup(React.createElement(MemoryRouter, null, React.createElement(ui.CleanupDryRunTable, { items: [jobItem, planItem, presetItem], showResult: true })))
  assert.match(table, /REPLACED_PRESET_KOL/)
  assert.match(table, /MATERIALIZED_INPUT_ASSET/)
  assert.match(table, /tuổi: 12 ngày/)
  assert.match(table, /href="\/production\/owner-1"/)
  assert.match(table, /href="\/production\/presets\/preset-1"/)
  assert.match(table, /href="\/production\/bulk\/auto\?plan=plan-1"/)
  assert.match(table, /Nhóm ứng viên/)
})

test('dry run detail is presented as an immutable historical snapshot', () => {
  const html = renderToStaticMarkup(React.createElement(MemoryRouter, null, React.createElement(ui.CleanupDryRunDetail, { run: { ...run, items: [{ ...item, age_days: 40 }] } })))
  assert.match(html, /Dry run đã lưu/)
  assert.match(html, /bằng chứng lịch sử/)
  assert.match(html, /đồng nghĩa hiện tại vẫn an toàn/)
  assert.match(html, /Tuổi snapshot/)
  assert.match(html, /40 ngày/)
  assert.match(html, /Chưa thực thi/)
  assert.match(html, /Snapshot chính sách/)
  assert.doesNotMatch(html, /<button[^>]*>[^<]*(Xóa|Thực thi|Execute|Retry)/i)
})

test('route and navigation are wired; execution client is fingerprint-bound with no arbitrary paths or DELETE', () => {
  const app = fs.readFileSync(path.resolve(__dirname, '../src/App.tsx'), 'utf8')
  assert.match(app, /to="\/production\/storage"/)
  assert.ok(app.indexOf('path="/production/storage"') < app.indexOf('path="/production/:id"'))
  const client = fs.readFileSync(path.resolve(__dirname, '../src/production/storageApi.ts'), 'utf8')
  assert.match(client, /\/execute/)
  assert.match(client, /\/retry/)
  assert.match(client, /candidate_fingerprint/)
  assert.doesNotMatch(client, /method:\s*['"]DELETE/)
  assert.doesNotMatch(client, /local_path|relative_path.*body/i)
  assert.match(client, /Idempotency-Key/)
  assert.match(client, /candidate_class/)
  assert.match(client, /by_owner_type/)
})

test('storage page keeps filters, pagination and the open run in the URL for refresh recovery', () => {
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionStoragePage.tsx'), 'utf8')
  assert.match(page, /useSearchParams/)
  for (const key of ["'decision'", "'owner'", "'class'", "'reason'", "'offset'", "'run'"]) assert.match(page, new RegExp(`params\\.(get|set|delete)\\(${key.replace(/'/g, "'")}`))
  assert.match(page, /setParams\(next, \{ replace: true \}\)/)
  assert.match(page, /DRY RUN ≠ THỰC THI/)
  assert.match(page, /Không có dọn dẹp tự động/)
  assert.match(page, /Đang tải kiểm kê và lịch sử đã lưu/)
  assert.match(page, /Không có mục phù hợp bộ lọc/)
  assert.match(page, /Chưa có dry run đã lưu/)
  assert.match(page, /Bộ lọc và trang hiện tại được lưu trong URL/)
  assert.doesNotMatch(page, /method:\s*['"]DELETE/)
  const html = renderToStaticMarkup(React.createElement(MemoryRouter, { initialEntries: ['/production/storage'] }, React.createElement(ui.ProductionStoragePage)))
  assert.match(html, /Đang tải kiểm kê và lịch sử đã lưu/)
  assert.match(html, /Tạo dry run đã lưu \(không xóa\)|DRY RUN/)
})

test('frontend reason labels cover every backend cleanup reason code', () => {
  const page = fs.readFileSync(path.resolve(__dirname, '../src/production/ProductionStoragePage.tsx'), 'utf8')
  const backend = fs.readFileSync(path.resolve(__dirname, '../../agent/db/production_cleanup.py'), 'utf8')
  const catalog = backend.match(/REASON_CODES = \(([\s\S]*?)\)\r?\n/)
  assert.ok(catalog, 'backend REASON_CODES catalog must exist')
  const codes = [...catalog[1].matchAll(/"([A-Z_]+)"/g)].map(match => match[1])
  assert.ok(codes.length >= 20)
  for (const code of codes) assert.ok(page.includes(`${code}:`), `missing Vietnamese label for ${code}`)
  const client = fs.readFileSync(path.resolve(__dirname, '../src/production/storageApi.ts'), 'utf8')
  for (const value of ['DELETED', 'ALREADY_ABSENT', 'SKIPPED_PROTECTED', 'SKIPPED_CHANGED', 'FAILED_RETRYABLE', 'FAILED_TERMINAL', 'PENDING']) assert.ok(client.includes(value), `client must validate ${value}`)
})
