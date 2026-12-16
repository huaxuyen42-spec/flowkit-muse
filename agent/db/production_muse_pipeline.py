"""Flow x Muse: one clip through the Muse lane (Tab 3).

One clip generation creates the durable production_attempt + CLIP asset,
submits through the Muse adapter on ONE chosen account, polls by the stored
gateway task id and, on verified completion, finalizes the MP4 into the job's
media area as a READY clip version. The Flow video lane stays fenced: no Flow
request rows and no Flow media UUIDs (the job stays DRAFT at IMAGE_READY,
exactly like the Google Vids Hybrid lane).

Safety rules:
- One unresolved Muse task fences the clip: no second submission until the
  previous one is terminal (COMPLETED or FAILED).
- UNKNOWN is never resubmitted by this module; it keeps the clip fenced.
- The canonical clip selection is only written while empty; a late result of
  another attempt can never overwrite a valid selection.
"""
import hashlib
import json
import shutil
from pathlib import Path
from uuid import uuid4

from agent.db import production_muse, schema
from agent.db.production import _get_job, _one, _rows
from agent.db.production_muse import MuseTaskError
from agent.db.production_workflow import transaction
from agent.services import muse_adapter
from agent.services import production_assets as assets_service
from agent.services.muse_client import MuseGatewayError

_POLLING_BATCHES: set[str] = set()
_STAMP = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"


async def _muse_batch(db, batch_id):
    batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
    if not batch:
        raise MuseTaskError('Không tìm thấy lô.', 'MUSE_BATCH_UNKNOWN', 404)
    if batch['review_mode'] != 'HYBRID' or batch['video_engine'] != 'MUSE' or not batch['materialized_at']:
        raise MuseTaskError('Lô không phải Flow x Muse đã tạo Job.', 'MUSE_BATCH_NOT_MUSE')
    return batch


async def _batch_and_job(db, batch_id, job_id, clip_id):
    batch = await _muse_batch(db, batch_id)
    job = await _get_job(db, job_id)
    if not job or job.get('review_mode') != 'HYBRID' or job.get('video_engine') != 'MUSE':
        raise MuseTaskError('Job không thuộc lane Muse.', 'MUSE_JOB_NOT_MUSE')
    if job.get('archived_at'):
        raise MuseTaskError('Job đã lưu trữ.', 'MUSE_JOB_ARCHIVED')
    linked = await _one(db, 'SELECT 1 FROM production_input_batch_item WHERE input_batch_id=? AND job_id=?',
                        (batch_id, job_id))
    if not linked:
        raise MuseTaskError('Job không thuộc lô này.', 'MUSE_JOB_NOT_IN_BATCH', 404)
    clip = next((c for c in job['clips'] if c['id'] == clip_id), None)
    if not clip:
        raise MuseTaskError('Clip không thuộc job này.', 'MUSE_CLIP_UNKNOWN', 404)
    return batch, job, clip


async def _latest_muse_task(db, job_id, clip_id):
    return await _one(db, """SELECT t.* FROM production_attempt a
        JOIN production_muse_task t ON t.attempt_id=a.id
        WHERE a.job_id=? AND a.clip_id=? AND a.stage='GENERATING_CLIPS'
        ORDER BY a.attempt_number DESC LIMIT 1""", (job_id, clip_id))


async def _resolve_account(account_id, client=None):
    """Read-only gateway check of the chosen account before any attempt exists."""
    try:
        accounts = await (client or muse_adapter.gateway_client()).accounts()
    except MuseGatewayError as exc:
        raise MuseTaskError(f'Không đọc được danh sách tài khoản Muse: {exc}', 'MUSE_GATEWAY_UNAVAILABLE') from None
    account = next((a for a in accounts if a.get('id') == account_id), None)
    if not account:
        raise MuseTaskError('Tài khoản Muse đã chọn không có trong gateway.', 'MUSE_ACCOUNT_UNKNOWN')
    if account.get('enabled') is False:
        raise MuseTaskError('Tài khoản Muse đã chọn đang bị tắt.', 'MUSE_ACCOUNT_DISABLED')
    if account.get('ok') is False or account.get('essential_ok') is False:
        raise MuseTaskError('Tài khoản Muse đã chọn đang báo lỗi đăng nhập.', 'MUSE_ACCOUNT_UNHEALTHY')
    return account


async def generate_clip(batch_id, job_id, clip_id, account_id, prompt=None, client=None, auto=False):
    """Create attempt + CLIP asset for one clip and submit it on `account_id`.

    `prompt` is request-local: it rides this attempt only and never rewrites the
    clip's stored prompt. Returns the refreshed Tab-3 review payload."""
    from agent.db.production_phased_video import review
    override = str(prompt or '').strip() or None
    muse_adapter.require_dispatch_allowed()
    account = await _resolve_account(account_id, client)
    async with transaction() as db:
        batch, job, clip = await _batch_and_job(db, batch_id, job_id, clip_id)
        from agent.db.production_muse_image import busy as image_busy
        if account_id in await image_busy(db):
            raise MuseTaskError('Tài khoản đang giữ chỗ tạo ảnh Muse.', 'MUSE_ACCOUNT_BUSY')
        limit_code = await production_muse.video_limit_active(db, account_id)
        if limit_code:
            msg = ('Tài khoản Muse đang chạm hạn mức tạo video tuần.'
                   if limit_code == 'WEEKLY_VIDEO_LIMIT'
                   else 'Tài khoản Muse đang nghỉ do chạm giới hạn tạo video theo ngày.')
            raise MuseTaskError(msg, 'MUSE_VIDEO_LIMIT_ACTIVE')
        if job['execution_target'] == 'FINAL' or job.get('final_video_asset_id'):
            raise MuseTaskError('Sản phẩm đã ghép Final; không tạo lại clip.', 'MUSE_FINAL_LOCKED')
        latest = await _latest_muse_task(db, job_id, clip_id)
        if await _one(db, "SELECT 1 FROM production_muse_task WHERE job_id=? AND clip_id=? "
                           "AND status IN ('PENDING','SUBMITTED')", (job_id, clip_id)):
            raise MuseTaskError('Chờ task Muse hiện tại hoàn tất trước khi tạo phiên bản mới.',
                                'MUSE_TASK_UNRESOLVED')
        retry_of = None
        if auto:
            from agent.db.production_muse_scheduler import retry_source
            if not clip['output_asset_id'] and job['execution_target'] != 'FINAL' and not job['final_video_asset_id']:
                retry_of = await retry_source(db, batch_id, clip_id)
            if not retry_of:
                raise MuseTaskError('Clip không còn đủ điều kiện Auto Retry.', 'MUSE_RETRY_NOT_DUE')
        elif await _one(db, """SELECT 1 FROM production_muse_task t
                JOIN production_attempt a ON a.id=t.attempt_id
                LEFT JOIN production_attempt chosen ON chosen.clip_id=t.clip_id
                  AND chosen.stage='GENERATING_CLIPS'
                  AND chosen.output_asset_id=? AND chosen.status='COMPLETED'
                WHERE t.job_id=? AND t.clip_id=? AND t.status='UNKNOWN'
                  AND a.superseded_by_attempt_id IS NULL
                  AND (chosen.attempt_number IS NULL OR a.attempt_number > chosen.attempt_number)""",
                (clip['output_asset_id'], job_id, clip_id)):
            raise MuseTaskError('Chờ task Muse hiện tại hoàn tất trước khi tạo phiên bản mới.',
                                'MUSE_TASK_UNRESOLVED')
        if not job.get('approved_image_asset_id'):
            raise MuseTaskError('Job chưa chốt ảnh nguồn ở Quản lý ảnh.', 'MUSE_SOURCE_REQUIRED')
        source = next((a for a in job['assets'] if a['id'] == job['approved_image_asset_id']), None)
        if not source or source['kind'] != 'GENERATED_IMAGE' or source['status'] != 'COMPLETED':
            raise MuseTaskError('Ảnh nguồn đã chốt không hợp lệ.', 'MUSE_SOURCE_INVALID')
        effective_prompt = str(override or clip['prompt'] or '').strip()
        if not effective_prompt:
            raise MuseTaskError('Prompt clip là bắt buộc.', 'MUSE_PROMPT_REQUIRED')
        if batch['muse_aspect_ratio'] not in ('9:16', '16:9') or batch['muse_duration_sec'] not in (5, 6, 8, 10):
            raise MuseTaskError('Cấu hình video Muse không hợp lệ.', 'MUSE_CONFIG_INVALID')
        number = await _one(db, 'SELECT coalesce(max(attempt_number),0)+1 AS n FROM production_attempt '
                                'WHERE job_id=? AND stage=? AND clip_id IS ?',
                            (job_id, 'GENERATING_CLIPS', clip_id))
        attempt_id, asset_id = str(uuid4()), str(uuid4())
        await db.execute("""INSERT INTO production_asset (id,job_id,clip_id,kind,status,metadata)
            VALUES (?,?,?,'CLIP','PENDING',?)""",
            (asset_id, job_id, clip_id, json.dumps({'provider': 'MUSE', 'local_verified': False})))
        await db.execute("""INSERT INTO production_attempt
            (id,job_id,clip_id,stage,attempt_number,output_asset_id,status,auto_retry,retry_of_attempt_id)
            VALUES (?,?,?,'GENERATING_CLIPS',?,?,'PENDING',?,?)""",
            (attempt_id, job_id, clip_id, number['n'], asset_id, int(auto), retry_of))
        row, _ = await production_muse.create_reservation(
            db, attempt_id=attempt_id, job_id=job_id, clip_id=clip_id, position=clip['position'],
            prompt=effective_prompt, account_id=account['id'], account_label=account.get('label'),
            aspect_ratio=batch['muse_aspect_ratio'], duration_sec=batch['muse_duration_sec'], input_asset_id=source['id'])
        if retry_of:
            # Old UNKNOWN tasks keep their real status (history is never rewritten),
            # but stop fencing the clip once Auto Retry replaces them.
            await db.execute(f"""UPDATE production_attempt SET superseded_by_attempt_id=?,updated_at={_STAMP}
                WHERE job_id=? AND clip_id=? AND stage='GENERATING_CLIPS' AND id<>?
                  AND superseded_by_attempt_id IS NULL
                  AND id IN (SELECT attempt_id FROM production_muse_task WHERE clip_id=? AND status='UNKNOWN')""",
                (attempt_id, job_id, clip_id, attempt_id, clip_id))
        await db.execute(f"UPDATE production_clip SET status='PROCESSING',updated_at={_STAMP} "
                         "WHERE id=? AND output_asset_id IS NULL AND status IN ('PENDING','FAILED')", (clip_id,))
    try:
        _row, submitted = await muse_adapter.send_reserved_task(row, client)
    except MuseTaskError as exc:
        reason = f'Muse submit bị từ chối: {exc}'
        async with transaction() as db:
            saved_task = await _one(db, 'SELECT status FROM production_muse_task WHERE attempt_id=?', (attempt_id,))
            if not saved_task or saved_task['status'] != 'UNKNOWN':
                await db.execute(f"UPDATE production_attempt SET status='FAILED',error=?,updated_at={_STAMP} WHERE id=?",
                                 (reason, attempt_id))
                await db.execute(f"UPDATE production_asset SET status='FAILED',updated_at={_STAMP} WHERE id=?", (asset_id,))
                await db.execute(f"UPDATE production_clip SET status='FAILED',error=?,updated_at={_STAMP} "
                                 "WHERE id=? AND output_asset_id IS NULL", (reason, clip_id))
        raise
    if submitted:
        async with transaction() as db:
            await db.execute(f"UPDATE production_attempt SET status='PROCESSING',dispatched_at={_STAMP},"
                              f"updated_at={_STAMP} WHERE id=? AND status='PENDING'", (attempt_id,))
    return await review(batch_id)


async def select_version(batch_id, job_id, clip_id, asset_id):
    """Explicitly choose which completed Muse MP4 version the clip uses (the
    durable selection Final reads). History is never rewritten."""
    from agent.db.production_phased_video import review
    async with transaction() as db:
        await _batch_and_job(db, batch_id, job_id, clip_id)
        asset = await _one(db, "SELECT * FROM production_asset WHERE id=? AND job_id=? AND clip_id=? AND kind='CLIP'",
                           (asset_id, job_id, clip_id))
        if not asset or asset['status'] != 'COMPLETED':
            raise MuseTaskError('Chỉ chọn được phiên bản MP4 đã hoàn tất của clip này.', 'MUSE_SELECT_INVALID')
        owner = await _one(db, """SELECT a.id FROM production_attempt a JOIN production_muse_task t ON t.attempt_id=a.id
            WHERE a.output_asset_id=? AND a.job_id=? AND a.clip_id=? AND a.stage='GENERATING_CLIPS'""",
            (asset_id, job_id, clip_id))
        if not owner:
            raise MuseTaskError('Phiên bản không thuộc lane Muse của clip này.', 'MUSE_SELECT_INVALID')
        job = await _one(db, 'SELECT execution_target, final_video_asset_id FROM production_job WHERE id=?', (job_id,))
        if job['execution_target'] == 'FINAL' or job['final_video_asset_id']:
            raise MuseTaskError('Sản phẩm đã ghép Final; không đổi phiên bản clip.', 'MUSE_FINAL_LOCKED')
        await db.execute(f"UPDATE production_attempt SET canonical_at={_STAMP},updated_at={_STAMP} WHERE id=?",
                         (owner['id'],))
        await db.execute(f"UPDATE production_clip SET output_asset_id=?,status='COMPLETED',error=NULL,updated_at={_STAMP} "
                         "WHERE id=?", (asset_id, clip_id))
    return await review(batch_id)


def _batch_task_rows(db, batch_id):
    return _rows(db, """SELECT t.* FROM production_muse_task t
        JOIN production_input_batch_item i ON i.job_id=t.job_id
        WHERE i.input_batch_id=? ORDER BY t.created_at,t.rowid""", (batch_id,))


async def reconcile_terminal_task(db, task_row):
    """Close attempt/asset/clip of a FAILED Muse task (Muse produced nothing, or
    produced an unusable file). COMPLETED rows and canonical clips are never
    touched; UNKNOWN stays open so the clip remains fenced."""
    if task_row['status'] != 'FAILED':
        return False
    attempt = await _one(db, 'SELECT * FROM production_attempt WHERE id=?', (task_row['attempt_id'],))
    if not attempt or attempt['status'] == 'COMPLETED':
        return False
    code = task_row['error_code'] or 'MUSE_FAILED'
    message = (task_row['error_message'] or '').strip()
    reason = f'{code}: {message}' if message else code
    changed = False
    cursor = await db.execute(f"UPDATE production_attempt SET status='FAILED',error=?,updated_at={_STAMP} "
                              "WHERE id=? AND status IN ('PENDING','PROCESSING')", (reason, attempt['id']))
    changed = changed or cursor.rowcount > 0
    if attempt['output_asset_id']:
        asset = await _one(db, 'SELECT * FROM production_asset WHERE id=?', (attempt['output_asset_id'],))
        if asset and asset['status'] in ('PENDING', 'PROCESSING'):
            try:
                metadata = json.loads(asset['metadata'] or '{}')
            except ValueError:
                metadata = {}
            metadata.update(provider='MUSE', gateway_task_id=task_row['gateway_task_id'],
                            error_code=code, local_verified=False)
            cursor = await db.execute(f"UPDATE production_asset SET status='FAILED',metadata=?,updated_at={_STAMP} "
                                      "WHERE id=? AND status IN ('PENDING','PROCESSING')",
                                      (json.dumps(metadata), asset['id']))
            changed = changed or cursor.rowcount > 0
    cursor = await db.execute(f"UPDATE production_clip SET status='FAILED',error=?,updated_at={_STAMP} "
                              "WHERE id=? AND output_asset_id IS NULL AND status IN ('PENDING','PROCESSING')",
                              (reason, attempt['clip_id']))
    return changed or cursor.rowcount > 0


async def finalize_task(task_row):
    """Copy the verified MP4 into the job's media area under the canonical clip
    name (`clips/{position:03d}-{asset}.mp4`) and mark attempt/asset (and an
    empty clip selection) canonical. Idempotent."""
    if task_row['status'] != 'COMPLETED':
        return
    async with transaction() as db:
        attempt = await _one(db, 'SELECT * FROM production_attempt WHERE id=?', (task_row['attempt_id'],))
        if not attempt or not attempt['output_asset_id']:
            return
        asset = await _one(db, 'SELECT * FROM production_asset WHERE id=?', (attempt['output_asset_id'],))
        if not asset:
            return
        clip = await _one(db, 'SELECT position, status, output_asset_id FROM production_clip WHERE id=?', (attempt['clip_id'],))
        if not clip:
            return
        if asset['status'] != 'COMPLETED':
            staged = Path(task_row['output_path'] or '')
            if not staged.is_file() or staged.stat().st_size != (task_row['size_bytes'] or -1):
                raise MuseTaskError('Tệp MP4 đã verify không còn nguyên vẹn; không nhập vào job.',
                                    'MUSE_FINALIZE_SOURCE_MISSING')
            clips_dir = assets_service.confined(task_row['job_id'], assets_service.job_dir(task_row['job_id']) / 'clips')
            clips_dir.mkdir(parents=True, exist_ok=True)
            target = assets_service.confined(task_row['job_id'],
                                             clips_dir / f"{int(clip['position']):03d}-{asset['id']}.mp4")
            temp = assets_service.confined(task_row['job_id'], clips_dir / f'{asset["id"]}.part')
            shutil.copy2(staged, temp)
            temp.replace(target)
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            if digest != task_row['sha256']:
                target.unlink(missing_ok=True)
                raise MuseTaskError('SHA-256 của bản copy không khớp bản đã verify.', 'MUSE_FINALIZE_HASH_MISMATCH')
            metadata = json.dumps({
                'provider': 'MUSE', 'gateway_task_id': task_row['gateway_task_id'],
                'account_id': task_row['account_id'], 'sha256': digest, 'size_bytes': target.stat().st_size,
                'width': task_row['probed_width'], 'height': task_row['probed_height'],
                'duration': task_row['probed_duration'], 'content_type': 'video/mp4',
                'local_verified': True, 'download_status': 'COMPLETED'})
            await db.execute(f"UPDATE production_asset SET status='COMPLETED',local_path=?,metadata=?,updated_at={_STAMP} WHERE id=?",
                             (str(target), metadata, asset['id']))
        elif not (asset.get('local_path') and Path(asset['local_path']).is_file()):
            return
        job_row = await _one(db, 'SELECT execution_target, final_video_asset_id FROM production_job WHERE id=?',
                             (task_row['job_id'],))
        final_locked = bool(job_row and (job_row['execution_target'] == 'FINAL' or job_row['final_video_asset_id']))
        selected_other = bool(clip['output_asset_id'] and clip['output_asset_id'] != asset['id'] and clip['status'] == 'COMPLETED')
        if final_locked or selected_other:
            # Late-arriving duplicate/historical video: record completed attempt in
            # history, never set canonical_at, never overwrite selected clip or FINAL job.
            await db.execute(f"UPDATE production_attempt SET status='COMPLETED',updated_at={_STAMP} WHERE id=?",
                             (attempt['id'],))
            return
        await db.execute(f"""UPDATE production_attempt
            SET status='COMPLETED',canonical_at=coalesce(canonical_at,{_STAMP}),updated_at={_STAMP} WHERE id=?""",
            (attempt['id'],))
        await db.execute(f"""UPDATE production_clip SET output_asset_id=?,status='COMPLETED',error=NULL,updated_at={_STAMP}
            WHERE id=? AND (output_asset_id IS NULL OR (output_asset_id=? AND status<>'COMPLETED'))""",
            (asset['id'], attempt['clip_id'], asset['id']))
        # Retire any strictly older unsuperseded UNKNOWN attempts on this clip so
        # historical unknowns never block Final once a newer canonical MP4 lands.
        await db.execute(f"""UPDATE production_attempt SET superseded_by_attempt_id=?,updated_at={_STAMP}
            WHERE job_id=? AND clip_id=? AND stage='GENERATING_CLIPS'
              AND attempt_number < ? AND superseded_by_attempt_id IS NULL
              AND id IN (SELECT attempt_id FROM production_muse_task WHERE clip_id=? AND status='UNKNOWN')""",
            (attempt['id'], task_row['job_id'], attempt['clip_id'], attempt['attempt_number'], attempt['clip_id']))


async def poll_batch(batch_id, client=None):
    """Poll every open Muse task of the batch and recover any verified result
    not finalized yet. Never creates a new generation (a PENDING replay reuses
    the attempt's own Idempotency-Key). Returns the Tab-3 review payload."""
    from agent.db.production_phased_video import review
    if batch_id in _POLLING_BATCHES:
        return await review(batch_id)
    _POLLING_BATCHES.add(batch_id)
    try:
        async with schema._db_lock:
            db = await schema.get_db()
            await _muse_batch(db, batch_id)
            rows = await _batch_task_rows(db, batch_id)
        for row in rows:
            if row['status'] in ('PENDING', 'SUBMITTED'):
                await muse_adapter.poll_attempt(row['attempt_id'], client=client)
                row = await production_muse.get_by_attempt(row['attempt_id'])
                if row and row['status'] == 'SUBMITTED':
                    async with transaction() as db:
                        await db.execute(f"UPDATE production_attempt SET status='PROCESSING',"
                                         f"dispatched_at=coalesce(dispatched_at,{_STAMP}),updated_at={_STAMP} "
                                         "WHERE id=? AND status='PENDING'", (row['attempt_id'],))
            if row and row['status'] == 'COMPLETED':
                await finalize_task(row)
            elif row and row['status'] == 'FAILED':
                async with transaction() as db:
                    await reconcile_terminal_task(db, row)
        return await review(batch_id)
    finally:
        _POLLING_BATCHES.discard(batch_id)
