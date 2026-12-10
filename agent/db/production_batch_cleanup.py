"""Atomic removal of an unused input plan and its complete pristine job graph.

Only metadata is deleted. No schema changes, file operations, or execution calls.
"""
import hashlib
import json
import sqlite3

from agent.db import schema, production_input
from agent.db.production import _get_job, _one, _rows
from agent.db.production_management import cleanup_pending


async def _snapshot(db, batch_id, cleanup_run_id=None):
    batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
    if batch is None:
        return None
    items = await _rows(db, 'SELECT * FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position', (batch_id,))
    assets = await _rows(db, 'SELECT * FROM production_input_asset WHERE input_batch_id=? ORDER BY id', (batch_id,))
    state = await production_input._materialization_state(db, batch_id)
    ids = [i['job_id'] for i in items if i['job_id']]
    jobs = [await _get_job(db, jid) for jid in ids]
    reason = None
    if state not in ('NOT_MATERIALIZED', 'MATERIALIZED') or any(j is None for j in jobs):
        reason = 'Trạng thái tạo job nháp chưa nhất quán/UNKNOWN; không thể xóa lô.'
    if await _one(db, 'SELECT 1 FROM production_batch WHERE input_batch_id=?', (batch_id,)):
        reason = 'Lô đã có đợt chạy hoặc ý định thực thi; không thể xóa.'
    asset_ids = {a['id'] for a in assets}
    item_ids = {i['id'] for i in items}
    # Reject corrupt/cross-owner mappings rather than repairing them as cleanup.
    for item in items:
        if item['ref_asset_id'] not in asset_ids or not any(
                a['id'] == item['ref_asset_id'] and a['item_id'] == item['id'] and a['role'] == 'REF_A' for a in assets):
            reason = 'Liên kết ảnh đầu vào không đầy đủ hoặc khác chủ sở hữu; không thể xóa.'
    for asset in assets:
        if asset['role'] == 'REF_A' and asset['item_id'] not in item_ids:
            reason = 'Ảnh đầu vào có liên kết không nhất quán; không thể xóa.'
        if await _one(db, 'SELECT 1 FROM production_input_batch_item WHERE ref_asset_id=? AND input_batch_id<>?', (asset['id'], batch_id)):
            reason = 'Ảnh đầu vào còn được lô khác tham chiếu; không thể xóa.'
    for job in jobs:
        if job is None:
            continue
        jid = job['id']
        if await cleanup_pending(db, jid, cleanup_run_id):
            reason = 'Job có phiên Xóa & Dọn dẹp chưa hoàn tất.'
        if await _one(db, 'SELECT 1 FROM production_batch_item WHERE job_id=?', (jid,)):
            reason = 'Một job đã thuộc đợt chạy hoặc đang chờ xử lý; không thể xóa lô.'
        if await _one(db, 'SELECT 1 FROM production_input_batch_item WHERE job_id=? AND input_batch_id<>?', (jid, batch_id)):
            reason = 'Một job còn được lô khác tham chiếu; không thể xóa.'
        if (job['status'] != 'DRAFT' or job['current_stage'] != 'DRAFT' or job['attempts']
                or any(job.get(k) for k in ('archived_at', 'boundary_state', 'error', 'flowkit_video_id', 'generated_image_asset_id', 'final_video_asset_id'))
                or any(c['status'] != 'PENDING' or any(c.get(k) for k in ('effective_prompt', 'flowkit_scene_id', 'current_request_id', 'output_asset_id', 'error')) for c in job['clips'])
                or any(a['kind'] != 'REFERENCE' or a['status'] != 'PENDING' or a['flow_media_id'] or a['remote_url'] for a in job['assets'])):
            reason = 'Lô có job đã thực thi, attempt hoặc media; chỉ xóa lô gồm toàn bản nháp nguyên trạng.'
        if await _one(db, 'SELECT 1 FROM production_delivery WHERE job_id=?', (jid,)):
            reason = 'Job còn được Delivery tham chiếu; không thể xóa lô.'
        if any(a['metadata'].get('input_asset_id') and a['metadata']['input_asset_id'] not in asset_ids for a in job['assets']):
            reason = 'Job có ảnh thuộc lô khác; không thể xóa.'
    # Preserve metadata receipts/inventories whose ownership is not enforced by FK.
    for owner_type, owner_id in [('PRODUCTION_INPUT_BATCH', batch_id), *[('PRODUCTION_JOB', j) for j in ids]]:
        if await _one(db, 'SELECT 1 FROM production_cleanup_item WHERE owner_type=? AND owner_id=? AND (? IS NULL OR run_id<>?)', (owner_type, owner_id,cleanup_run_id,cleanup_run_id)):
            reason = 'Lô hoặc job còn được kiểm kê lưu trữ tham chiếu; không thể xóa.'
        if await _one(db, "SELECT 1 FROM production_bulk_receipt r,json_tree(r.result) j WHERE j.type='text' AND j.value=? LIMIT 1", (owner_id,)):
            reason = 'Lô hoặc job còn được biên lai khác tham chiếu; không thể xóa.'
    counts = dict(input_batches=1, input_items=len(items), input_assets=len(assets), jobs=len(ids),
                  clips=sum(len(j['clips']) for j in jobs if j), references=sum(len(j['references']) for j in jobs if j))
    revision = hashlib.sha256(json.dumps([batch, items, assets, jobs, state, reason], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return dict(batch_id=batch_id, name=batch['name'], state=state, can_delete=reason is None,
                reason=reason, counts=counts, revision=revision), ids


def _check_not_busy():
    # Materialization holds this lock throughout copying and committing. Never
    # wait behind an in-process materialization and silently delete its result.
    if schema._db_lock.locked():
        raise production_input.InputValidationError('Agent đang xử lý dữ liệu; đợi hoàn tất rồi kiểm tra lại lô.', 409)


async def inspect(batch_id):
    _check_not_busy()
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('BEGIN')
        try:
            result = await _snapshot(db, batch_id)
            return result[0] if result else None
        finally:
            await db.rollback()


async def delete(batch_id, expected_revision):
    _check_not_busy()
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('BEGIN IMMEDIATE')
        try:
            result = await _snapshot(db, batch_id)
            if result is None:
                await db.rollback(); return None
            snapshot, ids = result
            if not snapshot['can_delete']:
                raise production_input.InputValidationError(snapshot['reason'], 409)
            if expected_revision != snapshot['revision']:
                raise production_input.InputValidationError('Lô đã thay đổi. Đóng xác nhận và kiểm tra lại trước khi xóa.', 409)
            # Break only the owned circular input-asset links, then remove the
            # complete graph in this transaction. No partial graph is committed.
            await db.execute('UPDATE production_input_batch_item SET ref_asset_id=NULL,job_id=NULL WHERE input_batch_id=?', (batch_id,))
            await db.execute('DELETE FROM production_input_asset WHERE input_batch_id=?', (batch_id,))
            await db.execute('DELETE FROM production_input_batch_item WHERE input_batch_id=?', (batch_id,))
            for jid in ids:
                await db.execute('DELETE FROM production_job WHERE id=?', (jid,))
            await db.execute('DELETE FROM production_input_batch WHERE id=?', (batch_id,))
            await db.commit()
            return True
        except sqlite3.IntegrityError as exc:
            await db.rollback()
            raise production_input.InputValidationError('Lô còn liên kết được bảo vệ; không có dữ liệu nào bị xóa.', 409) from exc
        except BaseException:
            await db.rollback()
            raise
