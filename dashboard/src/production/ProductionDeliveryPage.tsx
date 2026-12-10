import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { deliveryAPI, deliveryErrorCode, deliveryExportUrl, DELIVERY_STATUSES } from './deliveryApi'
import {
  DELIVERY_ERROR_TEXT, DELIVERY_STATUS_TEXT, buildDeliveryUpdate, dateRangeParams,
  deliveryErrorText, draftFromDelivery, formatBytes, formatDuration, formatTimestamp,
  localInputValue, reviewActions, shortSha, validateDeliveryMetadata, validateRejectNote,
} from './deliveryHelpers'
import {
  EXPORT_SCOPES, exportFilters, formatHintText, STORAGE_CROSSLINK_COPY,
} from './deliveryIntakeHelpers'
import type { ExportScope } from './deliveryIntakeHelpers'
import { DeliveryBulkReview } from './DeliveryIntake'
import type {
  Delivery, DeliveryDetail, DeliveryFilters, DeliveryList, DeliveryMetadataDraft,
  DeliveryStatus, DeliverySummary,
} from './types'
import './production.css'

/* Task 12D — Delivery Library UI (docs/production-task12-spec.md §11).
 * Metadata/review surface over existing canonical finals: no media is created,
 * copied, moved, or deleted here, and no external publishing is performed. */

const TAB_STATUSES: { value: DeliveryStatus; label: string }[] = [
  { value: 'IN_REVIEW', label: DELIVERY_STATUS_TEXT.IN_REVIEW },
  { value: 'APPROVED', label: DELIVERY_STATUS_TEXT.APPROVED },
  { value: 'REJECTED', label: DELIVERY_STATUS_TEXT.REJECTED },
  { value: 'PUBLISHED', label: DELIVERY_STATUS_TEXT.PUBLISHED },
  { value: 'ARCHIVED', label: DELIVERY_STATUS_TEXT.ARCHIVED },
]
const PAGE_LIMITS = [10, 25, 50, 100]
const DEFAULT_LIMIT = 50
const ORIENTATIONS = ['HORIZONTAL', 'VERTICAL']

export function DeliveryStatusChip({ status }: { status: DeliveryStatus }) {
  return <span className="delivery-chip" data-status={status}>{DELIVERY_STATUS_TEXT[status] || status}</span>
}

export function DeliverySummaryStrip({ summary }: { summary: DeliverySummary }) {
  return <section className="storage-summary" data-testid="delivery-summary">
    <div><strong>{summary.total}</strong><span>Tất cả mục giao hàng</span></div>
    {TAB_STATUSES.map(({ value, label }) => (
      <div key={value}><strong>{summary.by_status[value]?.count ?? 0}</strong><span>{label}</span></div>
    ))}
    <div><strong>{formatBytes(summary.total_bytes)}</strong><span>Tổng dung lượng final đã giao</span></div>
  </section>
}

function DeliveryRowActions({ item, busy, onQuickAction }: { item: Delivery; busy: string; onQuickAction: (item: Delivery, status: DeliveryStatus) => void }) {
  const actions = reviewActions(item.status)
  const [pending, setPending] = useState<DeliveryStatus | null>(null)
  if (!actions.canApprove && !actions.canPublish) return <span style={{ color: 'var(--muted)' }}>—</span>
  return pending
    ? <span className="production-actions">
        <Button size="sm" disabled={busy === item.id} onClick={() => { setPending(null); onQuickAction(item, pending) }}>Xác nhận {DELIVERY_STATUS_TEXT[pending]}</Button>
        <Button size="sm" variant="outline" onClick={() => setPending(null)}>Huỷ</Button>
      </span>
    : <span className="production-actions">
        {actions.canApprove && <Button size="sm" variant="outline" onClick={() => setPending('APPROVED')}>Duyệt</Button>}
        {actions.canPublish && <Button size="sm" variant="outline" onClick={() => setPending('PUBLISHED')}>Xuất bản</Button>}
      </span>
}

export function DeliveryRow({ item, busy = '', onQuickAction, selected = false, onToggleSelect }: {
  item: Delivery
  busy?: string
  onQuickAction?: (item: Delivery, status: DeliveryStatus) => void
  selected?: boolean
  onToggleSelect?: (id: string) => void
}) {
  return <article className="production-card production-job">
    {onToggleSelect && <label className="production-check"><input type="checkbox" aria-label={`Chọn ${item.title}`} checked={selected} onChange={() => onToggleSelect(item.id)} /> Chọn để duyệt hàng loạt</label>}
    <div className="production-heading">
      <h3 style={{ overflowWrap: 'anywhere' }}><Link to={`/production/deliveries/${item.id}`}>{item.title}</Link></h3>
      <DeliveryStatusChip status={item.status} />
    </div>
    <p style={{ overflowWrap: 'anywhere' }}>
      Job: <Link to={`/production/${item.job_id}`}>{item.job_id}</Link>
      {item.preset_name_at_creation && <> · Preset: {item.preset_name_at_creation}</>}
      {' '}· {item.material} · {item.orientation === 'VERTICAL' ? 'Dọc' : 'Ngang'}
      {' '}· {formatDuration(item.final_duration)} · {formatBytes(item.final_size_bytes)}
      {' '}· {item.final_width}×{item.final_height} · {item.format_hint}
    </p>
    <p style={{ color: 'var(--muted)' }}>
      Tạo: {formatTimestamp(item.created_at)} · Cập nhật: {formatTimestamp(item.updated_at)}
      {item.reviewed_at && <> · Duyệt: {formatTimestamp(item.reviewed_at)}</>}
      {item.published_at && <> · Xuất bản: {formatTimestamp(item.published_at)}</>}
      {item.status === 'ARCHIVED' && item.previous_status && <> · Trạng thái trước lưu trữ: {DELIVERY_STATUS_TEXT[item.previous_status]}</>}
    </p>
    <div className="production-actions">
      <Button asChild size="sm"><Link to={`/production/deliveries/${item.id}`}>Xem</Link></Button>
      {onQuickAction && <DeliveryRowActions item={item} busy={busy} onQuickAction={onQuickAction} />}
    </div>
  </article>
}

export function DeliveryEmptyState({ filtered, onClearFilters }: { filtered: boolean; onClearFilters?: () => void }) {
  return filtered
    ? <section className="production-card" data-testid="delivery-empty-filtered">
        <h2>Không có mục phù hợp bộ lọc</h2>
        <p>Thử nới bộ lọc hoặc xoá bộ lọc để xem lại toàn bộ thư viện.</p>
        {onClearFilters && <Button variant="outline" onClick={onClearFilters}>Xoá bộ lọc</Button>}
      </section>
    : <section className="production-card" data-testid="delivery-empty-library">
        <h2>Chưa có giao hàng nào</h2>
        <p>Thư viện lưu trạng thái duyệt và giao hàng của video cuối đã hoàn tất (không xoá và không tạo media). Hãy gửi các final từ trang job hoặc batch vào thư viện.</p>
      </section>
}

/** URL-persisted list view (same technique as /production/storage): every
 * filter, the active tab, and pagination survive refresh and navigation. */
export function ProductionDeliveryListPage() {
  const [params, setParams] = useSearchParams()
  const [summary, setSummary] = useState<DeliverySummary | null>(null)
  const [page, setPage] = useState<DeliveryList | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [actionBusy, setActionBusy] = useState('')
  const [actionError, setActionError] = useState('')
  const [exportScope, setExportScope] = useState<ExportScope>('current')
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const toggleSelected = (id: string) => setSelected(value => {
    const next = new Set(value)
    if (next.has(id)) next.delete(id); else next.add(id)
    return next
  })

  const status = DELIVERY_STATUSES.includes(params.get('status') as DeliveryStatus) ? params.get('status') || '' : ''
  const search = params.get('q') || ''
  const preset = params.get('preset') || ''
  const material = params.get('material') || ''
  const orientation = ORIENTATIONS.includes(params.get('orientation') || '') ? params.get('orientation') || '' : ''
  const from = params.get('from') || ''
  const to = params.get('to') || ''
  const rawLimit = Number.parseInt(params.get('limit') || '', 10)
  const limit = PAGE_LIMITS.includes(rawLimit) ? rawLimit : DEFAULT_LIMIT
  const offset = Math.max(0, Number.parseInt(params.get('offset') || '0', 10) || 0)
  const dates = dateRangeParams(from, to)

  const filters: DeliveryFilters = {
    status: status || undefined, preset_id: preset || undefined, material: material || undefined,
    orientation: orientation || undefined, search: search || undefined,
    date_from: dates.date_from, date_to: dates.date_to,
  }

  const setParam = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value)
    else next.delete(key)
    if (key !== 'offset') next.delete('offset')
    setParams(next, { replace: true })
  }
  const setOffset = (value: number) => {
    const next = new URLSearchParams(params)
    if (value > 0) next.set('offset', String(value))
    else next.delete('offset')
    setParams(next, { replace: true })
  }
  const clearFilters = () => {
    const next = new URLSearchParams()
    if (status) next.set('status', status)
    setParams(next, { replace: true })
  }

  const loadAll = useCallback(async (initial: boolean) => {
    if (initial) setLoading(true)
    else setRefreshing(true)
    try {
      const [nextSummary, nextPage] = await Promise.all([
        deliveryAPI.summary(),
        deliveryAPI.list(filters, limit, offset),
      ])
      setSummary(nextSummary)
      setPage(nextPage)
      setError('')
    } catch (loadError) {
      setError(deliveryErrorText(loadError))
      if (initial) { setSummary(null); setPage(null) }
    } finally {
      setLoading(false)
      setRefreshing(false)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [JSON.stringify(filters), limit, offset])

  useEffect(() => { void loadAll(!page) }, [loadAll]) // eslint-disable-line react-hooks/exhaustive-deps

  const quickAction = async (item: Delivery, target: DeliveryStatus) => {
    setActionBusy(item.id)
    setActionError('')
    try {
      await deliveryAPI.update(item.id, { expected_updated_at: item.updated_at, status: target })
      await loadAll(false)
    } catch (mutationError) {
      const code = deliveryErrorCode(mutationError).code
      setActionError(DELIVERY_ERROR_TEXT[code] || deliveryErrorText(mutationError))
    } finally {
      setActionBusy('')
    }
  }

  const filterInvalid = dates.invalid
  const hasFilters = Boolean(search || preset || material || orientation || from || to)
  const filteredEmpty = Boolean(page) && page!.total === 0 && (hasFilters || status !== '')
  const libraryEmpty = Boolean(summary) && summary!.total === 0 && !hasFilters && status === ''

  return <div className="production">
    <div className="production-heading">
      <div>
        <h1>Thư viện giao hàng</h1>
        <p>Lưu trạng thái duyệt và chuẩn bị xuất bản cho các video cuối đã hoàn tất — không xoá và không tạo media.</p>
      </div>
      <div className="production-actions">
        <Button asChild variant="outline"><Link to="/production">Sản xuất</Link></Button>
        <Button asChild variant="outline"><Link to="/production/storage">Storage &amp; Cleanup</Link></Button>
        <Button variant="outline" onClick={() => void loadAll(false)} disabled={loading}>{refreshing ? 'Đang làm mới…' : 'Làm mới'}</Button>
      </div>
    </div>
    <div className="production-notice"><strong>Thư viện chỉ lưu bản ghi theo dõi.</strong> Video cuối vẫn thuộc job sản xuất và được bảo vệ như media chuẩn; xoá mục giao hàng không xoá video. {STORAGE_CROSSLINK_COPY} <Link to="/production/storage">Storage &amp; Cleanup</Link></div>

    <nav className="production-filters" aria-label="Trạng thái giao hàng">
      <Button asChild size="sm" variant={status === '' ? 'default' : 'outline'}><Link to={tabUrl(params, '')}>Tất cả{summary ? ` (${summary.total})` : ''}</Link></Button>
      {TAB_STATUSES.map(({ value, label }) => (
        <Button asChild key={value} size="sm" variant={status === value ? 'default' : 'outline'}>
          <Link to={tabUrl(params, value)}>{label}{summary ? ` (${summary.by_status[value]?.count ?? 0})` : ''}</Link>
        </Button>
      ))}
    </nav>

    {loading && <div role="status" className="production-notice">Đang tải thư viện giao hàng…</div>}
    {error && <div role="alert" className="production-notice production-error">{error} <Button variant="outline" onClick={() => void loadAll(false)}>Thử lại</Button></div>}
    {filterInvalid && !loading && <div role="alert" className="production-notice production-error">Khoảng ngày tạo không hợp lệ; hãy dùng định dạng ngày (YYYY-MM-DD).</div>}
    {!filterInvalid && !loading && !error && <>
      {summary && <DeliverySummaryStrip summary={summary} />}
      <section className="production-card">
        <h2>Bộ lọc</h2>
        <div className="production-grid">
          <label>Tìm kiếm (tiêu đề / thẻ)
            <input value={search} onChange={event => setParam('q', event.target.value)} placeholder="Ví dụ: video khai trương" />
          </label>
          <label>Preset ID khi tạo
            <input value={preset} onChange={event => setParam('preset', event.target.value)} placeholder="UUID preset (tùy chọn)" />
          </label>
          <label>Material
            <input value={material} onChange={event => setParam('material', event.target.value)} placeholder="Ví dụ: realistic" />
          </label>
          <label>Hướng khung hình
            <select value={orientation} onChange={event => setParam('orientation', event.target.value)}>
              <option value="">Tất cả</option>
              <option value="VERTICAL">Dọc (VERTICAL)</option>
              <option value="HORIZONTAL">Ngang (HORIZONTAL)</option>
            </select>
          </label>
          <label>Từ ngày
            <input type="date" value={from} onChange={event => setParam('from', event.target.value)} />
          </label>
          <label>Đến ngày
            <input type="date" value={to} onChange={event => setParam('to', event.target.value)} />
          </label>
          <label>Số dòng mỗi trang
            <select value={String(limit)} onChange={event => setParam('limit', event.target.value)}>
              {PAGE_LIMITS.map(value => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
        </div>
        <div className="production-actions">
          {hasFilters && <Button variant="outline" onClick={clearFilters}>Xoá bộ lọc</Button>}
          <span style={{ color: 'var(--muted)' }}>Bộ lọc và trang hiện tại được lưu trong URL.</span>
        </div>
      </section>
      <div className="production-actions">
        <label>Phạm vi xuất
          <select value={exportScope} onChange={event => setExportScope(event.target.value as ExportScope)}>
            {EXPORT_SCOPES.map(scope => <option key={scope.id} value={scope.id}>{scope.label}</option>)}
          </select>
        </label>
        <a className="production-primary" href={deliveryExportUrl(exportFilters(filters, exportScope), 'json')} download="delivery-manifest.json">Xuất JSON</a>
        <a className="production-primary" href={deliveryExportUrl(exportFilters(filters, exportScope), 'csv')} download="delivery-manifest.csv">Xuất CSV</a>
        <span style={{ color: 'var(--muted)' }}>{EXPORT_SCOPES.find(scope => scope.id === exportScope)?.note} Manifest chỉ gồm dữ liệu bản ghi, không kèm tệp media.</span>
      </div>
      {selected.size > 0 && <DeliveryBulkReview
        items={(page?.items || []).filter(item => selected.has(item.id))}
        onDone={() => { setSelected(new Set()); void loadAll(false) }}
        onClear={() => setSelected(new Set())}
      />}
      {actionError && <div role="alert" className="production-notice production-error">{actionError}</div>}
      {libraryEmpty && <DeliveryEmptyState filtered={false} />}
      {filteredEmpty && <DeliveryEmptyState filtered={true} onClearFilters={clearFilters} />}
      {page && page.total > 0 && <>
        <div className="production-list">{page.items.map(item => <DeliveryRow key={item.id} item={item} busy={actionBusy} onQuickAction={quickAction} selected={selected.has(item.id)} onToggleSelect={toggleSelected} />)}</div>
        <div className="production-actions">
          <Button variant="outline" size="sm" disabled={offset <= 0} onClick={() => setOffset(Math.max(0, offset - limit))}>Trang trước</Button>
          <span>Dòng {page.offset + 1}–{Math.min(page.offset + page.limit, page.total)} trên {page.total}</span>
          <Button variant="outline" size="sm" disabled={page.offset + page.limit >= page.total} onClick={() => setOffset(page.offset + page.limit)}>Trang sau</Button>
        </div>
      </>}
    </>}
  </div>
}

function tabUrl(params: URLSearchParams, status: string): string {
  const next = new URLSearchParams(params)
  if (status) next.set('status', status)
  else next.delete('status')
  next.delete('offset')
  const query = next.toString()
  return query ? `/production/deliveries?${query}` : '/production/deliveries'
}

export function DeliveryIdentityFacts({ delivery }: { delivery: Delivery }) {
  return <dl className="storage-facts">
    <div><dt>Asset video cuối</dt><dd style={{ overflowWrap: 'anywhere' }}>{delivery.final_asset_id}</dd></div>
    <div><dt>sha256 (rút gọn)</dt><dd style={{ overflowWrap: 'anywhere' }} title={delivery.final_sha256}>{shortSha(delivery.final_sha256)}</dd></div>
    <div><dt>Dung lượng</dt><dd>{formatBytes(delivery.final_size_bytes)}</dd></div>
    <div><dt>Thời lượng</dt><dd>{formatDuration(delivery.final_duration)}</dd></div>
    <div><dt>Kích thước</dt><dd>{delivery.final_width}×{delivery.final_height} ({delivery.orientation === 'VERTICAL' ? 'dọc' : 'ngang'})</dd></div>
    <div><dt>FPS</dt><dd>{delivery.final_fps}</dd></div>
    <div><dt>Âm thanh</dt><dd>{delivery.audio_present ? 'Có' : 'Không'}</dd></div>
    <div><dt>Gợi ý định dạng</dt><dd>{formatHintText(delivery)}</dd></div>
    <div><dt>Preset lúc tạo</dt><dd>{delivery.preset_name_at_creation || '—'}</dd></div>
    <div><dt>Material</dt><dd>{delivery.material}</dd></div>
    <div><dt>FlowKit project</dt><dd style={{ overflowWrap: 'anywhere' }}>{delivery.flowkit_project_id}</dd></div>
    <div><dt>Số clip</dt><dd>{delivery.clip_count}</dd></div>
    <div><dt>Job tạo lúc</dt><dd>{formatTimestamp(delivery.job_created_at)}</dd></div>
    <div><dt>Nhập thư viện lúc</dt><dd>{formatTimestamp(delivery.created_at)}</dd></div>
  </dl>
}

export function DeliveryTechnicalEvidence({ delivery }: { delivery: DeliveryDetail }) {
  return <details className="storage-legend">
    <summary>Bằng chứng kỹ thuật &amp; lịch sử trạng thái</summary>
    <dl className="storage-facts">
      <div><dt>ID giao hàng</dt><dd style={{ overflowWrap: 'anywhere' }}>{delivery.id}</dd></div>
      <div><dt>Job ID</dt><dd style={{ overflowWrap: 'anywhere' }}>{delivery.job_id}</dd></div>
      <div><dt>sha256 đầy đủ</dt><dd style={{ overflowWrap: 'anywhere' }}>{delivery.final_sha256}</dd></div>
      <div><dt>Preset ID</dt><dd style={{ overflowWrap: 'anywhere' }}>{delivery.preset_id || '—'}</dd></div>
      <div><dt>Trạng thái trước lưu trữ</dt><dd>{delivery.previous_status ? DELIVERY_STATUS_TEXT[delivery.previous_status] : '—'}</dd></div>
      <div><dt>Tạo</dt><dd>{formatTimestamp(delivery.created_at)}</dd></div>
      <div><dt>Cập nhật</dt><dd>{formatTimestamp(delivery.updated_at)}</dd></div>
      <div><dt>Duyệt</dt><dd>{formatTimestamp(delivery.reviewed_at)}</dd></div>
      <div><dt>Xuất bản</dt><dd>{formatTimestamp(delivery.published_at)}</dd></div>
      <div><dt>Lưu trữ</dt><dd>{formatTimestamp(delivery.archived_at)}</dd></div>
   </dl>
  </details>
}

export function DeliveryReviewCard({ delivery, note, onNoteChange, onTransition, busy, error, disabled }: {
  delivery: Delivery
  note: string
  onNoteChange: (value: string) => void
  onTransition: (target: DeliveryStatus, reviewNote?: string) => void
  busy: boolean
  error: string
  disabled: boolean
}) {
  const actions = reviewActions(delivery.status)
  const [pending, setPending] = useState<DeliveryStatus | null>(null)
  const [noteError, setNoteError] = useState('')
  const confirm = (target: DeliveryStatus) => {
    if (target === 'REJECTED') {
      const noteProblem = validateRejectNote(note)
      if (noteProblem) { setNoteError(noteProblem); return }
    }
    setNoteError('')
    setPending(null)
    onTransition(target, target === 'REJECTED' ? note.trim() : undefined)
  }
  return <section className="production-card" data-testid="delivery-review">
    <h2>Duyệt giao hàng</h2>
    {delivery.status === 'PUBLISHED' && <p>Đã xuất bản là trạng thái kết thúc của quy trình duyệt; không còn chuyển đổi duyệt nào.</p>}
    {delivery.status === 'REJECTED' && delivery.review_note && <p><strong>Lý do từ chối:</strong> {delivery.review_note}</p>}
    {error && <div role="alert" className="production-notice production-error">{error}</div>}
    {!pending && <div className="production-actions">
      {actions.canApprove && <Button disabled={busy || disabled} onClick={() => setPending('APPROVED')}>Duyệt</Button>}
      {actions.canReject && <Button disabled={busy || disabled} onClick={() => setPending('REJECTED')}>Từ chối</Button>}
      {actions.canReopen && <Button variant="outline" disabled={busy || disabled} onClick={() => setPending('IN_REVIEW')}>Đưa về cần duyệt</Button>}
      {!actions.canApprove && !actions.canReject && !actions.canReopen && <span style={{ color: 'var(--muted)' }}>Không có hành động duyệt khả dụng ở trạng thái này.</span>}
    </div>}
    {pending && <div>
      <p>Bạn chắc chắn chuyển sang <strong>{DELIVERY_STATUS_TEXT[pending]}</strong>? Hành động được ghi lại kèm dấu thời gian.</p>
      {pending === 'REJECTED' && <label>Ghi chú duyệt (bắt buộc khi từ chối)
        <textarea value={note} onChange={event => onNoteChange(event.target.value)} placeholder="Nêu rõ lý do từ chối" />
      </label>}
      {noteError && <p role="alert" style={{ color: '#d9534f' }}>{noteError}</p>}
      <div className="production-actions">
        <Button disabled={busy} onClick={() => confirm(pending)}>Xác nhận {DELIVERY_STATUS_TEXT[pending]}</Button>
        <Button variant="outline" onClick={() => { setPending(null); setNoteError('') }}>Huỷ</Button>
      </div>
    </div>}
  </section>
}

const DRAFT_FIELDS: { key: keyof DeliveryMetadataDraft; label: string; type?: string; textarea?: boolean }[] = [
  { key: 'title', label: 'Tiêu đề xuất bản (bắt buộc, ≤120 ký tự)' },
  { key: 'description', label: 'Mô tả / caption (≤5000 ký tự)', textarea: true },
  { key: 'tagsText', label: 'Thẻ (phân tách bằng dấu phẩy hoặc khoảng trắng, ≤30 thẻ × ≤50 ký tự)' },
  { key: 'channel', label: 'Kênh / đích xuất bản (≤120 ký tự)' },
  { key: 'language', label: 'Ngôn ngữ (mã ngắn hoặc để trống, ví dụ: vi)' },
  { key: 'scheduled_for', label: 'Thời gian xuất bản dự kiến', type: 'datetime-local' },
  { key: 'published_url', label: 'URL xuất bản (http/https)' },
  { key: 'notes', label: 'Ghi chú nội bộ (≤2000 ký tự)', textarea: true },
]

export function DeliveryMetadataForm({ draft, errors, onChange, onSave, busy, error, stale, onReload, disabled }: {
  draft: DeliveryMetadataDraft
  errors: Record<string, string>
  onChange: (draft: DeliveryMetadataDraft) => void
  onSave: () => void
  busy: boolean
  error: string
  stale: boolean
  onReload: () => void
  disabled: boolean
}) {
  return <section className="production-card" data-testid="delivery-metadata">
    <h2>Chuẩn bị xuất bản</h2>
    <p style={{ color: 'var(--muted)' }}>Đây chỉ là metadata lưu trong FlowKit. FlowKit <strong>không tự đăng tải</strong> lên YouTube hay nền tảng khác.</p>
    {stale && <div role="alert" className="production-notice production-error">
      Mục giao hàng đã thay đổi từ lúc bạn mở; nội dung chưa lưu vẫn còn trong biểu mẫu. Hãy tải lại dữ liệu mới rồi kiểm tra lại trước khi lưu.
      <div className="production-actions"><Button variant="outline" onClick={onReload}>Tải lại dữ liệu mới</Button></div>
    </div>}
    {error && !stale && <div role="alert" className="production-notice production-error">{error}</div>}
    {DRAFT_FIELDS.map(({ key, label, type, textarea }) => <label key={key}>{label}
      {textarea
        ? <textarea value={draft[key]} disabled={disabled} onChange={event => onChange({ ...draft, [key]: event.target.value })} />
        : <input type={type || 'text'} value={draft[key]} disabled={disabled} onChange={event => onChange({ ...draft, [key]: event.target.value })} />}
      {errors[key] && <small role="alert" style={{ color: '#d9534f' }}>{errors[key]}</small>}
    </label>)}
    <div className="production-actions">
      <Button disabled={busy || disabled} onClick={onSave}>{busy ? 'Đang lưu…' : 'Lưu metadata'}</Button>
      <span style={{ color: 'var(--muted)' }}>Các trường bằng chứng (sha256, dung lượng, provenance…) do backend sở hữu và không thể sửa.</span>
    </div>
  </section>
}

export function DeliveryPublishCard({ delivery, onPublish, busy, error, disabled }: {
  delivery: Delivery
  onPublish: (evidence: { published_url?: string; scheduled_for?: string; channel?: string }) => void
  busy: boolean
  error: string
  disabled: boolean
}) {
  const actions = reviewActions(delivery.status)
  const [confirmed, setConfirmed] = useState(false)
  const [evidence, setEvidence] = useState({ published_url: delivery.published_url || '', scheduled_for: localInputValue(delivery.scheduled_for), channel: delivery.channel || '' })
  if (!actions.canPublish) return null
  return <section className="production-card" data-testid="delivery-publish">
    <h2>Đánh dấu đã xuất bản</h2>
    <p><strong>Ghi nhận bằng chứng xuất bản.</strong> Hành động này chỉ ghi lại trạng thái và bằng chứng (URL, thời điểm) trong FlowKit — FlowKit <strong>không thực hiện upload</strong> lên YouTube hay nền tảng nào.</p>
    {error && <div role="alert" className="production-notice production-error">{error}</div>}
    <label>URL bài đăng (tùy chọn, http/https)
      <input value={evidence.published_url} onChange={event => setEvidence({ ...evidence, published_url: event.target.value })} />
    </label>
    <label>Thời điểm xuất bản (tùy chọn)
      <input type="datetime-local" value={evidence.scheduled_for} onChange={event => setEvidence({ ...evidence, scheduled_for: event.target.value })} />
    </label>
    <label>Kênh (tùy chọn)
      <input value={evidence.channel} onChange={event => setEvidence({ ...evidence, channel: event.target.value })} />
    </label>
    {!confirmed
      ? <Button disabled={busy || disabled} onClick={() => setConfirmed(true)}>Đánh dấu đã xuất bản</Button>
      : <div>
          <p>Bạn chắc chắn ghi nhận mục này là <strong>Đã xuất bản</strong>? Trạng thái này là kết thúc của quy trình duyệt.</p>
          <div className="production-actions">
            <Button disabled={busy} onClick={() => {
              setConfirmed(false)
              onPublish({
                published_url: evidence.published_url.trim() || undefined,
                scheduled_for: evidence.scheduled_for ? inputToIsoSafe(evidence.scheduled_for) || undefined : undefined,
                channel: evidence.channel.trim() || undefined,
              })
            }}>Xác nhận đã xuất bản</Button>
            <Button variant="outline" onClick={() => setConfirmed(false)}>Huỷ</Button>
          </div>
        </div>}
  </section>
}

function inputToIsoSafe(value: string): string | null {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}

export function DeliveryLifecycleCard({ delivery, onArchive, onRestore, onDelete, busy, error, disabled }: {
  delivery: Delivery
  onArchive: () => void
  onRestore: () => void
  onDelete: () => void
  busy: boolean
  error: string
  disabled: boolean
}) {
  const actions = reviewActions(delivery.status)
  const [confirming, setConfirming] = useState<'' | 'archive' | 'delete'>('')
  return <section className="production-card" data-testid="delivery-lifecycle">
    <h2>Lưu trữ &amp; xoá bản ghi</h2>
    <p style={{ color: 'var(--muted)' }}>Lưu trữ chỉ ẩn bản ghi khỏi danh sách hiện tại và giữ nguyên video; khôi phục trả về trạng thái trước đó.</p>
    {error && <div role="alert" className="production-notice production-error">{error}</div>}
    {!confirming && <div className="production-actions">
      {actions.canArchive && <Button variant="outline" disabled={busy || disabled} onClick={() => setConfirming('archive')}>Lưu trữ</Button>}
      {actions.canRestore && <Button variant="outline" disabled={busy} onClick={onRestore}>Bỏ lưu trữ</Button>}
      <Button variant="outline" disabled={busy} onClick={() => setConfirming('delete')}>Xoá bản ghi giao hàng</Button>
    </div>}
    {confirming === 'archive' && <div>
      <p>Lưu trữ mục này? Chỉ trạng thái hiển thị thay đổi — không có media nào bị xoá hay dọn dẹp nào được chạy.</p>
      <div className="production-actions">
        <Button disabled={busy} onClick={() => { setConfirming(''); onArchive() }}>Xác nhận lưu trữ</Button>
        <Button variant="outline" onClick={() => setConfirming('')}>Huỷ</Button>
      </div>
    </div>}
    {confirming === 'delete' && <div>
      <p><strong>Xoá mục giao hàng chỉ xoá bản ghi theo dõi, không xoá video.</strong> Video cuối vẫn nằm với job sản xuất và tiếp tục được bảo vệ như media chuẩn.</p>
      <div className="production-actions">
        <Button disabled={busy} onClick={() => { setConfirming(''); onDelete() }}>Xác nhận xoá bản ghi (giữ nguyên video)</Button>
        <Button variant="outline" onClick={() => setConfirming('')}>Huỷ</Button>
      </div>
    </div>}
  </section>
}

export interface DeliveryDetailActions {
  draft: DeliveryMetadataDraft
  errors: Record<string, string>
  onChange: (draft: DeliveryMetadataDraft) => void
  onSave: () => void
  onTransition: (target: DeliveryStatus, reviewNote?: string) => void
  onPublish: (evidence: { published_url?: string; scheduled_for?: string; channel?: string }) => void
  onArchive: () => void
  onRestore: () => void
  onDelete: () => void
  onReload: () => void
  busy: boolean
  stale: boolean
  reviewNote: string
  onReviewNoteChange: (value: string) => void
  reviewError: string
  metadataError: string
  publishError: string
  lifecycleError: string
  sourceUnavailable: boolean
  onSourceError: () => void
}

export function DeliveryDetailView({ delivery, actions }: { delivery: DeliveryDetail; actions: DeliveryDetailActions }) {
  const archived = delivery.status === 'ARCHIVED'
  const reviewDisabled = actions.busy || archived || actions.sourceUnavailable
  return <div className="production">
    <div className="production-heading">
      <div>
        <h1 style={{ overflowWrap: 'anywhere' }}>{delivery.title}</h1>
        <p><DeliveryStatusChip status={delivery.status} />
          {archived && delivery.previous_status && <> · Trạng thái trước lưu trữ: {DELIVERY_STATUS_TEXT[delivery.previous_status]}</>}
        </p>
      </div>
      <div className="production-actions">
        <Button asChild variant="outline"><Link to="/production/deliveries">Thư viện giao hàng</Link></Button>
        <Button asChild variant="outline"><Link to={delivery.job_url}>Xem job</Link></Button>
        {delivery.batch_url && <Button asChild variant="outline"><Link to={delivery.batch_url}>Xem batch</Link></Button>}
      </div>
    </div>
    {archived && <div className="production-notice production-warning"><strong>Mục đã lưu trữ.</strong> Bản ghi vẫn được giữ nguyên để tra cứu; bỏ lưu trữ để chỉnh sửa hoặc duyệt lại. Không có media nào bị xoá.</div>}
    {actions.sourceUnavailable && <div role="alert" className="production-notice production-error">
      <strong>DELIVERY_SOURCE_UNAVAILABLE:</strong> không truy cập được nguồn video cuối qua đường dẫn media chuẩn. Các hành động duyệt/xuất bản đang tắt cho đến khi nguồn truy cập được lại.
    </div>}
    {actions.stale && <div role="alert" className="production-notice production-error">
      <strong>Dữ liệu đã thay đổi (STALE_UPDATE):</strong> {DELIVERY_ERROR_TEXT.STALE_UPDATE}
      <div className="production-actions"><Button variant="outline" onClick={actions.onReload}>Tải lại dữ liệu mới</Button></div>
    </div>}

    <section className="production-card" data-testid="delivery-playback">
      <h2>Video cuối</h2>
      {!actions.sourceUnavailable
        ? <video controls preload="metadata" src={delivery.file_url} onError={actions.onSourceError} />
        : <p style={{ color: 'var(--muted)' }}>Không thể phát video vì nguồn không truy cập được.</p>}
      <p><a className="production-primary" href={delivery.download_url}>Tải video cuối</a></p>
    </section>

    <DeliveryReviewCard delivery={delivery} note={actions.reviewNote} onNoteChange={actions.onReviewNoteChange}
      onTransition={actions.onTransition} busy={actions.busy} error={actions.reviewError} disabled={reviewDisabled} />

    <DeliveryMetadataForm draft={actions.draft} errors={actions.errors} onChange={actions.onChange} onSave={actions.onSave}
      busy={actions.busy} error={actions.metadataError} stale={actions.stale} onReload={actions.onReload} disabled={archived || actions.busy} />

    <DeliveryPublishCard delivery={delivery} onPublish={actions.onPublish} busy={actions.busy} error={actions.publishError} disabled={reviewDisabled} />

    <section className="production-card" data-testid="delivery-provenance">
      <h2>Danh tính &amp; provenance</h2>
      <p style={{ color: 'var(--muted)' }}>Các trường dưới đây là bằng chứng bất biến do backend chụp tại thời điểm nhập thư viện.</p>
      <DeliveryIdentityFacts delivery={delivery} />
      <DeliveryTechnicalEvidence delivery={delivery} />
    </section>

    <DeliveryLifecycleCard delivery={delivery} onArchive={actions.onArchive} onRestore={actions.onRestore} onDelete={actions.onDelete}
      busy={actions.busy} error={actions.lifecycleError} disabled={actions.busy} />

    <p style={{ color: 'var(--muted)' }}>{STORAGE_CROSSLINK_COPY} <Link to="/production/storage">Storage &amp; Cleanup</Link></p>
  </div>
}

export function ProductionDeliveryDetailPage() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const [delivery, setDelivery] = useState<DeliveryDetail | null>(null)
  const [draft, setDraft] = useState<DeliveryMetadataDraft | null>(null)
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [reviewNote, setReviewNote] = useState('')
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [notFound, setNotFound] = useState(false)
  const [busy, setBusy] = useState(false)
  const [stale, setStale] = useState(false)
  const [reviewError, setReviewError] = useState('')
  const [metadataError, setMetadataError] = useState('')
  const [publishError, setPublishError] = useState('')
  const [lifecycleError, setLifecycleError] = useState('')
  const [sourceUnavailable, setSourceUnavailable] = useState(false)

  const load = useCallback(async (deliveryId: string) => {
    setLoading(true)
    setLoadError('')
    setNotFound(false)
    try {
      const record = await deliveryAPI.detail(deliveryId)
      setDelivery(record)
      setDraft(draftFromDelivery(record))
      setSourceUnavailable(false)
      setStale(false)
    } catch (loadFailure) {
      if (deliveryErrorCode(loadFailure).code === 'DELIVERY_NOT_FOUND') setNotFound(true)
      else setLoadError(deliveryErrorText(loadFailure))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { if (id) void load(id) }, [id, load])
  useEffect(() => { setReviewNote('') }, [id])

  const mapMutationError = (failure: unknown): string => {
    const { code, message } = deliveryErrorCode(failure)
    if (code === 'STALE_UPDATE') setStale(true)
    return DELIVERY_ERROR_TEXT[code] || (message ? message : deliveryErrorText(failure))
  }

  /** Mutations return the bare delivery row; refetch the detail payload so
   * job/batch links and suggested title stay authoritative. */
  const reloadDetail = async (): Promise<void> => {
    if (!id) return
    const fresh = await deliveryAPI.detail(id)
    setDelivery(fresh)
    setDraft(draftFromDelivery(fresh))
  }

  /** Stale-write recovery: refresh the authoritative record but keep the
   * operator's unsaved text so they can review and re-save consciously. */
  const reloadKeepDraft = async (): Promise<void> => {
    if (!id || !draft) return
    const fresh = await deliveryAPI.detail(id)
    setDelivery(fresh)
    setStale(false)
    setErrors(validateDeliveryMetadata(draft))
  }

  const save = async () => {
    if (!delivery || !draft) return
    const validation = validateDeliveryMetadata(draft)
    setErrors(validation)
    if (Object.keys(validation).length) return
    setBusy(true)
    setMetadataError('')
    try {
      await deliveryAPI.update(delivery.id, buildDeliveryUpdate(delivery, draft))
      await reloadDetail()
      setStale(false)
    } catch (saveFailure) {
      setMetadataError(mapMutationError(saveFailure))
    } finally {
      setBusy(false)
    }
  }

  const transition = async (target: DeliveryStatus, note?: string) => {
    if (!delivery) return
    setBusy(true)
    setReviewError('')
    try {
      const body: Record<string, unknown> = { expected_updated_at: delivery.updated_at, status: target }
      if (target === 'REJECTED') body.review_note = note || ''
      await deliveryAPI.update(delivery.id, body)
      await reloadDetail()
      setStale(false)
    } catch (transitionFailure) {
      setReviewError(mapMutationError(transitionFailure))
    } finally {
      setBusy(false)
    }
  }

  const publish = async (evidence: { published_url?: string; scheduled_for?: string; channel?: string }) => {
    if (!delivery) return
    setBusy(true)
    setPublishError('')
    try {
      await deliveryAPI.publish(delivery.id, { expected_updated_at: delivery.updated_at, ...evidence })
      await reloadDetail()
      setStale(false)
    } catch (publishFailure) {
      setPublishError(mapMutationError(publishFailure))
    } finally {
      setBusy(false)
    }
  }

  const archive = async () => {
    if (!delivery) return
    setBusy(true)
    setLifecycleError('')
    try {
      await deliveryAPI.archive(delivery.id, delivery.updated_at)
      await reloadDetail()
    } catch (archiveFailure) {
      setLifecycleError(mapMutationError(archiveFailure))
    } finally {
      setBusy(false)
    }
  }

  const restore = async () => {
    if (!delivery) return
    setBusy(true)
    setLifecycleError('')
    try {
      await deliveryAPI.restore(delivery.id, delivery.updated_at)
      await reloadDetail()
    } catch (restoreFailure) {
      setLifecycleError(mapMutationError(restoreFailure))
    } finally {
      setBusy(false)
    }
  }

  const remove = async () => {
    if (!delivery) return
    setBusy(true)
    setLifecycleError('')
    try {
      await deliveryAPI.remove(delivery.id)
      navigate('/production/deliveries')
    } catch (deleteFailure) {
      setLifecycleError(mapMutationError(deleteFailure))
      setBusy(false)
    }
  }

  if (loading) return <div className="production"><div role="status" className="production-notice">Đang tải chi tiết giao hàng…</div></div>
  if (notFound) return <div className="production">
    <div role="alert" className="production-notice production-error">{DELIVERY_ERROR_TEXT.DELIVERY_NOT_FOUND}</div>
    <Button asChild variant="outline"><Link to="/production/deliveries">Về thư viện giao hàng</Link></Button>
  </div>
  if (loadError || !delivery || !draft) return <div className="production">
    <div role="alert" className="production-notice production-error">{loadError || 'Không thể tải chi tiết giao hàng.'} <Button variant="outline" onClick={() => id && void load(id)}>Thử lại</Button></div>
    <Button asChild variant="outline"><Link to="/production/deliveries">Về thư viện giao hàng</Link></Button>
  </div>

  return <DeliveryDetailView delivery={delivery} actions={{
    draft, errors,
    onChange: next => { setDraft(next); setErrors(validateDeliveryMetadata(next)) },
    onSave: () => void save(),
    onTransition: (target, note) => void transition(target, note),
    onPublish: evidence => void publish(evidence),
    onArchive: () => void archive(),
    onRestore: () => void restore(),
    onDelete: () => void remove(),
    onReload: () => { if (id) void reloadKeepDraft() },
    busy, stale,
    reviewNote, onReviewNoteChange: setReviewNote,
    reviewError, metadataError, publishError, lifecycleError,
    sourceUnavailable, onSourceError: () => setSourceUnavailable(true),
  }} />
}
