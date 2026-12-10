"""Read-only management snapshot and transaction-protected metadata deletion.

No media services, filesystem operations, execution, or schema changes.
"""
import hashlib
import json
import sqlite3

from agent.db import schema
from agent.db.production import ProductionValidationError, _get_job, _one


async def _snapshot(db, job_id):
    job = await _get_job(db, job_id)
    if job is None:
        return None
    batch_linked = bool(
        await _one(db, "SELECT 1 FROM production_input_batch_item WHERE job_id=?", (job_id,))
        or await _one(db, "SELECT 1 FROM production_batch_item WHERE job_id=?", (job_id,))
        or any(a["metadata"].get("input_asset_id") for a in job["assets"]))
    delivery = bool(await _one(db, "SELECT 1 FROM production_delivery WHERE job_id=?", (job_id,)))
    # JSON receipts and cleanup inventories also retain durable ownership even
    # though their identifiers are not represented by foreign keys.
    receipt = bool(await _one(db, """SELECT 1 FROM production_bulk_receipt r,
        json_tree(r.result) j WHERE j.type='text' AND j.value=? LIMIT 1""", (job_id,)))
    cleanup = bool(await _one(db, """SELECT 1 FROM production_cleanup_item
        WHERE owner_type='PRODUCTION_JOB' AND owner_id=? LIMIT 1""", (job_id,)))
    reason = None
    if await cleanup_pending(db, job_id):
        reason = 'Job có phiên Xóa & Dọn dẹp chưa hoàn tất; cần đọc biên lai.'
    elif batch_linked:
        reason = "Job thuộc Auto Batch hoặc đợt chạy; không thể xóa riêng vì cần giữ liên kết của lô."
    elif delivery or receipt or cleanup:
        reason = "Job còn được Delivery, biên lai tạo job hoặc kiểm kê lưu trữ tham chiếu; không thể xóa."
    elif (job['status'] != 'DRAFT' or job['current_stage'] != 'DRAFT'
          or any(job.get(k) for k in ('archived_at', 'boundary_state', 'error', 'flowkit_video_id',
                                     'generated_image_asset_id', 'final_video_asset_id'))):
        reason = "Chỉ xóa được bản nháp độc lập chưa từng bắt đầu sản xuất."
    elif job['attempts']:
        reason = "Job đã có lịch sử thực thi; không thể xóa kể cả khi nhãn trạng thái còn là Nháp."
    elif any(c['status'] != 'PENDING' or any(c.get(k) for k in
             ('effective_prompt', 'flowkit_scene_id', 'current_request_id', 'output_asset_id', 'error'))
             for c in job['clips']):
        reason = "Clip có dấu vết thực thi hoặc kết quả; không thể xóa job."
    elif any(a['kind'] != 'REFERENCE' or a['status'] != 'PENDING'
             or a['flow_media_id'] or a['remote_url'] for a in job['assets']):
        reason = "Job có media hoặc ảnh mẫu đã gửi lên Flow; không thể xóa."
    revision = hashlib.sha256(json.dumps(
        [job, batch_linked, delivery, receipt, cleanup], sort_keys=True, ensure_ascii=False
    ).encode()).hexdigest()
    terminal = job['status'] in ('COMPLETED', 'FAILED')
    return dict(job_id=job_id, name=job['name'], status=job['status'],
                archived=bool(job['archived_at']), batch_linked=batch_linked,
                can_delete=reason is None, delete_reason=reason,
                can_archive=terminal and not job['archived_at'],
                can_restore=terminal and bool(job['archived_at']), revision=revision)


async def inspect(job_id):
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('BEGIN')
        try:
            return await _snapshot(db, job_id)
        finally:
            await db.rollback()  # Finish read snapshot, never persist anything.


async def delete(job_id, expected_revision=None):
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('BEGIN IMMEDIATE')
        try:
            current = await _snapshot(db, job_id)
            if current is None:
                await db.rollback()
                return None
            if not current['can_delete']:
                raise ProductionValidationError(current['delete_reason'])
            if expected_revision is not None and expected_revision != current['revision']:
                raise ProductionValidationError('Job đã thay đổi. Đóng xác nhận và kiểm tra lại trước khi xóa.')
            # FK cascades remove only pristine clips and local-reference metadata.
            # Files remain on disk. Any unanticipated restrictive FK fails closed.
            await db.execute('DELETE FROM production_job WHERE id=?', (job_id,))
            await db.commit()
            return True
        except sqlite3.IntegrityError as exc:
            await db.rollback()
            raise ProductionValidationError('Job còn liên kết được bảo vệ; không thể xóa.') from exc
        except BaseException:
            await db.rollback()
            raise


async def cleanup_pending(db, job_id, ignore_run=None):
    """Durable unified-delete claim; an expired lease is NOT permission to run again."""
    from agent.services.production_lifecycle import fenced
    if await fenced(db,'JOB',job_id,ignore_run): return True
    return bool(await _one(db, """SELECT 1 FROM production_cleanup_run r,
        json_each(r.policy_snapshot,'$.preview.scope.job_ids') j
        WHERE ((json_extract(r.policy_snapshot,'$.policy_id') IN ('unified-job-cleanup-v1','unified-job-cleanup-v2')
        AND r.lifecycle IN ('EXECUTING','COMPLETED_WITH_ERRORS')) OR
        (json_extract(r.policy_snapshot,'$.policy_id')='phased-video-reset-v1' AND r.lifecycle IN ('READY','EXECUTING')))
        AND j.value=?
        AND (? IS NULL OR r.id<>?) LIMIT 1""", (job_id,ignore_run,ignore_run)))


async def assert_not_cleaning(db, job_id):
    if await cleanup_pending(db,job_id):
        raise ProductionValidationError('Job đang có phiên Xóa & Dọn dẹp chưa kết thúc. Đọc biên lai trước khi thay đổi hoặc chạy job.')
