"""Task 02B: connect the Google Vids adapter to one Hybrid clip (Tab 3).

One clip generation creates the durable production_attempt + CLIP asset,
submits through the Task 02A adapter, polls by the stored LAB task id and, on
verified completion, finalizes the MP4 into the job's own media area as a
READY clip version. One vids version per clip in 02B; multi-version
regeneration and final assembly belong to Task 03. The Flow video lane stays
fenced for HYBRID: no request rows, no Flow media UUIDs, no reconcile
participation (the job remains DRAFT at its IMAGE_READY boundary).

Safety rules carried over from 02A:
- The submission is idempotent per attempt; an UNKNOWN outcome is never
  resubmitted and an existing LAB task id is always polled, never recreated.
- LAB offline never mutates stored progress.
- The canonical clip selection is only written while it is empty; a late
  result of another attempt can never overwrite a valid selection.
"""
import hashlib
import json
import shutil
from pathlib import Path
from uuid import uuid4

from agent.db import production_vids, schema
from agent.db.production import _get_job, _one, _rows
from agent.db.production_vids import VidsTaskError
from agent.db.production_workflow import transaction
from agent.services import production_assets as assets_service
from agent.services import vids_adapter
from agent.services.vids_adapter import poll_attempt, submit_clip_task
from agent.services.vids_client import VidsLabError, VidsLabOffline, VidsLabScopeUnsupported

# One explicit video action per batch at a time: a double click gets an
# immediate refusal instead of a second set of approvals/submissions.
_ACTIVE_BATCHES: set[str] = set()
_POLLING_BATCHES: set[str] = set()
# Turn ownership of a scoped LAB scheduler run, so FlowKit only ever stops the
# scope it started itself (never a manual/global run or another turn).
_ACTION_SCOPES: dict[str, dict] = {}


async def _batch_and_job(db, batch_id, job_id, clip_id):
    batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
    if not batch:
        raise VidsTaskError('Không tìm thấy lô.', 'VIDS_BATCH_UNKNOWN', 404)
    if batch['review_mode'] != 'HYBRID' or not batch['materialized_at']:
        raise VidsTaskError('Lô không phải Hybrid đã materialize.', 'VIDS_BATCH_NOT_HYBRID')
    job = await _get_job(db, job_id)
    if not job or job.get('review_mode') != 'HYBRID' or job.get('video_engine') != 'GOOGLE_VIDS':
        raise VidsTaskError('Job không phải Hybrid dùng Google Vids.', 'VIDS_JOB_NOT_HYBRID')
    if job.get('archived_at'):
        raise VidsTaskError('Job đã lưu trữ.', 'VIDS_JOB_ARCHIVED')
    linked = await _one(db, 'SELECT 1 FROM production_input_batch_item WHERE input_batch_id=? AND job_id=?',
                        (batch_id, job_id))
    if not linked:
        raise VidsTaskError('Job không thuộc lô này.', 'VIDS_JOB_NOT_IN_BATCH', 404)
    clip = next((c for c in job['clips'] if c['id'] == clip_id), None)
    if not clip:
        raise VidsTaskError('Clip không thuộc job này.', 'VIDS_CLIP_UNKNOWN', 404)
    return batch, job, clip


def _vids_config(batch, profile_id=None):
    config = dict(profile_id=profile_id or batch['vids_profile_id'], model=batch['vids_model'],
                  aspect_ratio=batch['vids_aspect_ratio'], duration_sec=batch['vids_duration_sec'])
    if not config['profile_id']:
        raise VidsTaskError('Lô chưa chọn tài khoản Google Vids.', 'VIDS_PROFILE_REQUIRED')
    return config


async def _existing_vids_attempt(db, job_id, clip_id):
    return await _one(db, """SELECT a.id AS attempt_id, t.status AS vids_status, t.id AS task_id,
        t.lab_task_id AS lab_task_id, t.lab_status AS lab_status
        FROM production_attempt a JOIN production_vids_task t ON t.attempt_id=a.id
        WHERE a.job_id=? AND a.clip_id=? AND a.stage='GENERATING_CLIPS'
        ORDER BY a.attempt_number DESC LIMIT 1""", (job_id, clip_id))


async def _attempt_snapshot(job_id, clip_id):
    async with schema._db_lock:
        db = await schema.get_db()
        return await _existing_vids_attempt(db, job_id, clip_id)


async def _hybrid_batch(db, batch_id):
    batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
    if not batch:
        raise VidsTaskError('Không tìm thấy lô.', 'VIDS_BATCH_UNKNOWN', 404)
    if batch['review_mode'] != 'HYBRID' or not batch['materialized_at']:
        raise VidsTaskError('Lô không phải Hybrid đã materialize.', 'VIDS_BATCH_NOT_HYBRID')
    return batch


def _queued_lab_tasks(rows):
    """LAB task ids still waiting for a dispatcher (queued/retry_wait)."""
    return [row['lab_task_id'] for row in rows
            if row['status'] == 'SUBMITTED' and row['lab_task_id']
            and (row['lab_status'] or 'queued') in ('queued', 'retry_wait')]


def _scope_lab_tasks(rows):
    """Every in-flight LAB task of the selection: the scoped scheduler may
    only dispatch these, and it stays on until they are all terminal."""
    return sorted({row['lab_task_id'] for row in rows
                   if row['status'] == 'SUBMITTED' and row['lab_task_id']})


async def _ensure_local_image(job, asset):
    """The approved image must be a verified local file before staging. When
    only a Flow URL exists, the existing lazy cache path downloads and
    verifies it; the original asset row/selection is never changed."""
    if asset.get('local_path') and Path(asset['local_path']).is_file():
        return
    from agent.services.flow_client import get_flow_client
    await assets_service.ensure_generated_image(asset, get_flow_client())


async def _start_queued_scope(batch_id):
    """Dispatch exactly the batch's stored queued/retry_wait LAB tasks.

    Nothing is created, resubmitted or widened: only the tasks FlowKit already
    owns are handed to the scoped scheduler. A LAB that cannot run this scope
    raises a clear error — a retry must never end as a silent queued task."""
    async with schema._db_lock:
        db = await schema.get_db()
        await _hybrid_batch(db, batch_id)
        queued = sorted(set(_queued_lab_tasks(await _batch_task_rows(db, batch_id))))
        max_workers = await production_vids.get_max_workers(db, batch_id)
    if not queued:
        return {'started': False, 'running': False, 'queued': 0, 'owner': None, 'reason': 'nothing_queued'}
    owner = f'flowkit:{batch_id}:{uuid4().hex[:12]}'
    try:
        result = await vids_adapter.start_scheduler_scope(
            queued, owner=owner, max_concurrent_generations=max_workers)
    except VidsLabScopeUnsupported as exc:
        raise VidsTaskError(f'Clip đã xếp hàng nhưng {exc}', 'VIDS_SCOPE_UNSUPPORTED') from None
    except VidsLabError as exc:
        raise VidsTaskError(f'Clip đã xếp hàng nhưng LAB không tự chạy được: {exc}',
                            'VIDS_SCHEDULER_START_FAILED') from None
    if result.get('started'):
        _ACTION_SCOPES[batch_id] = {'owner': result.get('owner') or owner, 'task_ids': queued,
                                    'max_workers': max_workers}
    elif not result.get('running') and result.get('reason') != 'already_terminal':
        raise VidsTaskError('LAB không chạy scheduler cho các task đang chờ; bấm Tiếp tục task đang chờ để thử lại.',
                            'VIDS_SCHEDULER_START_FAILED')
    return {'started': bool(result.get('started')), 'running': bool(result.get('running')),
            'queued': len(queued), 'owner': result.get('owner') or owner, 'reason': result.get('reason'),
            'max_concurrent_generations': result.get('max_concurrent_generations') or max_workers}


async def generate_clip(batch_id, job_id, clip_id, prompt=None, auto=False, auto_dispatch=False,
                        profile_override=None, switch_source_attempt_id=None):
    """Create attempt + CLIP asset for one Hybrid clip and submit it to the
    LAB. Idempotent per attempt; a clip with an unresolved vids task refuses a
    second submission, while a clip whose vids attempts are all terminal may
    be regenerated into a NEW independent version (02B behaviour extended by
    Task 03A). `prompt` is request-local: it rides this attempt's task row
    only and never rewrites the clip's stored prompt. `auto` marks the attempt
    as Auto-Retry so the retry counter stays bounded. `auto_dispatch` is the
    single "Tạo lại" path: the LAB is checked BEFORE a new attempt exists, an
    already-queued task of this clip is reused instead of resubmitted, and the
    scoped scheduler is started for the stored queued task ids afterwards.
    `profile_override` is the account-switch target (never the batch's capped
    account) and `switch_source_attempt_id` links the replacement to its
    durable switch decision.
    Returns the refreshed Tab-3 review payload for the batch."""
    from agent.db.production_phased_video import review
    override = str(prompt or '').strip() or None
    reused = None
    if auto_dispatch:
        async with schema._db_lock:
            db = await schema.get_db()
            batch = (await _batch_and_job(db, batch_id, job_id, clip_id))[0]
            vids_config = _vids_config(batch)
            existing = await _existing_vids_attempt(db, job_id, clip_id)
        status = (existing['vids_status'] or 'PENDING') if existing else None
        if existing and status in ('PENDING', 'SUBMITTED', 'UNKNOWN'):
            if status == 'SUBMITTED' and existing['lab_task_id'] and \
                    (existing['lab_status'] or 'queued') in ('queued', 'retry_wait'):
                # Already enqueued: dispatch the exact stored lab_task_id.
                reused = existing
            else:
                raise VidsTaskError('Chờ task Google Vids hiện tại hoàn tất trước khi tạo phiên bản mới.',
                                    'VIDS_TASK_UNRESOLVED')
        if not reused:
            # Fail before any attempt row: a queued task nobody dispatches is
            # exactly the silent state this click must not create.
            await _preflight_lab(vids_config)
    if auto and not profile_override:
        # Auto Retry must not keep submitting into an account the LAB already
        # reported as capped; the switch service owns the next account.
        await _refuse_capped_auto(batch_id)
    if not reused:
        await _create_and_submit(batch_id, job_id, clip_id, override, auto,
                                 profile_override=profile_override,
                                 switch_source_attempt_id=switch_source_attempt_id)
    if auto_dispatch:
        scope = await _start_queued_scope(batch_id)
        payload = await review(batch_id)
        payload['retry'] = {'reused': bool(reused), 'scheduler': scope}
        return payload
    return await review(batch_id)


async def _refuse_capped_auto(batch_id):
    from agent.services import vids_adapter
    from agent.services.vids_client import VidsLabError
    async with schema._db_lock:
        db = await schema.get_db()
        setting = await _one(db, 'SELECT auto_switch_on_quota FROM production_vids_batch_setting WHERE batch_id=?',
                             (batch_id,))
        batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
    if not setting or not setting['auto_switch_on_quota'] or not batch:
        return
    client = vids_adapter.lab_client()
    try:
        profiles = await client.profiles()
    except VidsLabError:
        return  # an offline LAB makes the submit path report the failure
    for profile in profiles:
        if profile.get('id') != batch['vids_profile_id']:
            continue
        if str((profile.get('quota') or {}).get('status') or '').lower() == 'capped':
            raise VidsTaskError('Tài khoản Google Vids đã chạm giới hạn; không gửi thêm generation.',
                                'VIDS_ACCOUNT_CAPPED')
        return


async def _create_and_submit(batch_id, job_id, clip_id, override, auto,
                             profile_override=None, switch_source_attempt_id=None):
    async with transaction() as db:
        batch, job, clip = await _batch_and_job(db, batch_id, job_id, clip_id)
        vids_config = _vids_config(batch, profile_override)
        existing = await _existing_vids_attempt(db, job_id, clip_id)
        if existing and (existing['vids_status'] or 'PENDING') in ('PENDING', 'SUBMITTED', 'UNKNOWN'):
            raise VidsTaskError('Chờ task Google Vids hiện tại hoàn tất trước khi tạo phiên bản mới.',
                                'VIDS_TASK_UNRESOLVED')
        if switch_source_attempt_id:
            already = await _one(db, 'SELECT id FROM production_attempt WHERE switch_source_attempt_id=?',
                                 (switch_source_attempt_id,))
            if already:
                raise VidsTaskError('Lần đổi tài khoản này đã có attempt thay thế.',
                                    'VIDS_SWITCH_ALREADY_REPLACED')
        if not job.get('approved_image_asset_id'):
            raise VidsTaskError('Job chưa chốt ảnh nguồn ở Quản lý ảnh.', 'VIDS_SOURCE_REQUIRED')
        source = next((a for a in job['assets'] if a['id'] == job['approved_image_asset_id']), None)
        if not source or source['kind'] != 'GENERATED_IMAGE' or source['status'] != 'COMPLETED':
            raise VidsTaskError('Ảnh nguồn đã chốt không hợp lệ.', 'VIDS_SOURCE_INVALID')
        number = await _one(db, 'SELECT coalesce(max(attempt_number),0)+1 AS n FROM production_attempt WHERE job_id=? AND stage=? AND clip_id IS ?',
                            (job_id, 'GENERATING_CLIPS', clip_id))
        attempt_id, asset_id = str(uuid4()), str(uuid4())
        await db.execute("""INSERT INTO production_asset (id,job_id,clip_id,kind,status,metadata)
            VALUES (?,?,?,'CLIP','PENDING',?)""",
            (asset_id, job_id, clip_id,
             '{"provider":"GOOGLE_VIDS","local_verified":false}'))
        await db.execute("""INSERT INTO production_attempt
            (id,job_id,clip_id,stage,attempt_number,output_asset_id,status,auto_retry,switch_source_attempt_id)
            VALUES (?,?,?,'GENERATING_CLIPS',?,?,'PENDING',?,?)""",
            (attempt_id, job_id, clip_id, number['n'], asset_id, 1 if auto else 0,
             switch_source_attempt_id))
        await db.execute("UPDATE production_clip SET status='PROCESSING',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=? AND output_asset_id IS NULL AND status IN ('PENDING','FAILED')",
                         (clip_id,))
    try:
        await _ensure_local_image(job, source)
        row, submitted = await submit_clip_task(
            attempt_id=attempt_id, job_id=job_id, clip_id=clip_id, position=clip['position'],
            prompt=override or clip['prompt'], input_asset_id=source['id'], **vids_config)
    except VidsTaskError:
        async with transaction() as db:
            await db.execute("UPDATE production_attempt SET status='FAILED',error='Google Vids submit bị từ chối.',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (attempt_id,))
            await db.execute("UPDATE production_asset SET status='FAILED',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?", (asset_id,))
            await db.execute("UPDATE production_clip SET status='FAILED',error='Google Vids submit bị từ chối.',updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=? AND output_asset_id IS NULL",
                             (clip_id,))
        raise
    if submitted:
        async with transaction() as db:
            await db.execute("UPDATE production_attempt SET status='PROCESSING',dispatched_at=strftime('%Y-%m-%dT%H:%M:%SZ','now'),updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
                             (attempt_id,))


def _batch_task_rows(db, batch_id):
    return _rows(db, """SELECT t.* FROM production_vids_task t
        JOIN production_input_batch_item i ON i.job_id=t.job_id
        WHERE i.input_batch_id=? ORDER BY t.created_at,t.rowid""", (batch_id,))


async def reconcile_terminal_task(db, task_row):
    """Close the attempt/asset/clip of a terminal LAB failure.

    A confirmed failure marks them FAILED; an unconfirmed result gets the same
    terminal status — never PENDING or UNKNOWN — and keeps the original LAB
    code in every row it reaches, so no automatic path can regenerate a video
    that may already exist. COMPLETED attempts/assets and canonical clips are
    never touched, and the attempt + vids task rows (history, lab_task_id) are
    never rewritten or deleted."""
    if task_row['status'] != 'FAILED':
        return False
    attempt = await _one(db, 'SELECT * FROM production_attempt WHERE id=?', (task_row['attempt_id'],))
    if not attempt or attempt['status'] == 'COMPLETED':
        return False
    code = task_row['error_code'] or 'VIDS_LAB_FAILED'
    message = (task_row['error_message'] or '').strip()
    terminal = 'UNCONFIRMED' if production_vids.result_unconfirmed(task_row) else 'FAILED'
    reason = f'{code}: {message}' if message else code
    if terminal == 'UNCONFIRMED':
        reason = f'{reason} — Không đủ bằng chứng ghép kết quả với clip; không tự tạo lại.'
    stamp = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
    changed = False
    cursor = await db.execute(
        f"UPDATE production_attempt SET status='FAILED',error=?,updated_at={stamp} "
        "WHERE id=? AND status IN ('PENDING','PROCESSING')", (reason, attempt['id']))
    changed = changed or cursor.rowcount > 0
    asset_id = attempt['output_asset_id']
    if asset_id:
        asset = await _one(db, 'SELECT * FROM production_asset WHERE id=?', (asset_id,))
        if asset and asset['status'] in ('PENDING', 'PROCESSING'):
            try:
                metadata = json.loads(asset['metadata'] or '{}')
            except ValueError:
                metadata = {}
            metadata.update(provider='GOOGLE_VIDS', lab_task_id=task_row['lab_task_id'],
                            terminal_state=terminal, error_code=code, local_verified=False)
            cursor = await db.execute(
                f"UPDATE production_asset SET status='FAILED',metadata=?,updated_at={stamp} "
                "WHERE id=? AND status IN ('PENDING','PROCESSING')",
                (json.dumps(metadata), asset_id))
            changed = changed or cursor.rowcount > 0
    if attempt.get('clip_id'):
        cursor = await db.execute(
            f"UPDATE production_clip SET status='FAILED',error=?,updated_at={stamp} "
            "WHERE id=? AND output_asset_id IS NULL AND status IN ('PENDING','PROCESSING')",
            (reason, attempt['clip_id']))
        changed = changed or cursor.rowcount > 0
    return changed


async def finalize_task(task_row):
    """Move the verified MP4 into the job's media area under the SAME canonical
    clip name the existing finalizer consumes (`clips/{position:03d}-{asset}.mp4`,
    see production_assets.clip_path) and mark the attempt, asset and (first)
    clip selection canonical. Idempotent: a finalized asset short-circuits, and
    an existing clip selection is never overwritten."""
    if task_row['status'] != 'COMPLETED':
        return
    async with transaction() as db:
        attempt = await _one(db, 'SELECT * FROM production_attempt WHERE id=?', (task_row['attempt_id'],))
        if not attempt or not attempt['output_asset_id']:
            return
        asset = await _one(db, 'SELECT * FROM production_asset WHERE id=?', (attempt['output_asset_id'],))
        if not asset or asset['status'] == 'COMPLETED':
            return
        clip = await _one(db, 'SELECT position FROM production_clip WHERE id=?', (attempt['clip_id'],))
        staged = Path(task_row['output_path'] or '')
        if not staged.is_file() or staged.stat().st_size != (task_row['size_bytes'] or -1):
            raise VidsTaskError('Tệp MP4 đã verify không còn nguyên vẹn; không nhập vào job.',
                                'VIDS_FINALIZE_SOURCE_MISSING')
        clips_dir = assets_service.confined(task_row['job_id'],
                                            assets_service.job_dir(task_row['job_id']) / 'clips')
        clips_dir.mkdir(parents=True, exist_ok=True)
        target = assets_service.confined(
            task_row['job_id'], clips_dir / f"{int(clip['position']):03d}-{asset['id']}.mp4")
        temp = assets_service.confined(task_row['job_id'], clips_dir / f'{asset["id"]}.part')
        shutil.copy2(staged, temp)
        temp.replace(target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        if digest != task_row['sha256']:
            temp.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
            raise VidsTaskError('SHA-256 của bản copy không khớp bản đã verify.', 'VIDS_FINALIZE_HASH_MISMATCH')
        metadata = json.dumps({
            'provider': 'GOOGLE_VIDS', 'lab_task_id': task_row['lab_task_id'],
            'sha256': digest, 'size_bytes': target.stat().st_size,
            'width': task_row['probed_width'], 'height': task_row['probed_height'],
            'duration': task_row['probed_duration'], 'content_type': 'video/mp4',
            'local_verified': True, 'download_status': 'COMPLETED'})
        await db.execute("UPDATE production_asset SET status='COMPLETED',local_path=?,metadata=?,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
                         (str(target), metadata, asset['id']))
        await db.execute("UPDATE production_attempt SET status='COMPLETED',canonical_at=strftime('%Y-%m-%dT%H:%M:%SZ','now'),updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
                         (attempt['id'],))
        # First successful result takes the canonical slot; a valid existing
        # selection is never overwritten by a late attempt.
        await db.execute("UPDATE production_clip SET output_asset_id=?,status='COMPLETED',error=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=? AND output_asset_id IS NULL",
                         (asset['id'], attempt['clip_id']))


async def poll_batch(batch_id):
    """Poll every active vids task of the batch (and recover any verified
    result that was not finalized yet, e.g. after a crash). Returns the
    refreshed Tab-3 review payload. A concurrent poll of the same batch (the
    dashboard button racing the background poll) returns the current snapshot
    instead of doing the work twice; polling never creates or resubmits a task."""
    from agent.db.production_phased_video import review
    if batch_id in _POLLING_BATCHES:
        return await review(batch_id)
    _POLLING_BATCHES.add(batch_id)
    try:
        async with schema._db_lock:
            rows = await _batch_task_rows(await schema.get_db(), batch_id)
        for row in rows:
            if row['status'] == 'SUBMITTED':
                await poll_attempt(row['attempt_id'])
                fresh = await production_vids.get_by_attempt(row['attempt_id'])
                if fresh and fresh['status'] == 'COMPLETED':
                    await finalize_task(fresh)
                elif fresh and fresh['status'] == 'FAILED':
                    async with transaction() as db:
                        await reconcile_terminal_task(db, fresh)
            elif row['status'] == 'COMPLETED':
                await finalize_task(row)
            elif row['status'] == 'FAILED':
                # Terminal before this poll (e.g. the LAB closed the task while the
                # tab was closed): close the linked rows without asking the LAB.
                async with transaction() as db:
                    await reconcile_terminal_task(db, row)
        # The old turn must be fully closed before a switch may open a new scope.
        await release_owned_scope(batch_id)
        from agent.db import production_vids_switching
        await production_vids_switching.scan(batch_id)
        return await review(batch_id)
    finally:
        _POLLING_BATCHES.discard(batch_id)


async def select_version(batch_id, job_id, clip_id, asset_id):
    """Explicitly choose which completed Vids MP4 version the clip uses (the
    durable selection the later Final step reads). History is never rewritten
    and a late attempt can never change this slot behind the user's back."""
    from agent.db.production_phased_video import review
    async with transaction() as db:
        await _batch_and_job(db, batch_id, job_id, clip_id)
        asset = await _one(db, "SELECT * FROM production_asset WHERE id=? AND job_id=? AND clip_id=? AND kind='CLIP'",
                           (asset_id, job_id, clip_id))
        if not asset or asset['status'] != 'COMPLETED':
            raise VidsTaskError('Chỉ chọn được phiên bản MP4 đã hoàn tất của clip này.', 'VIDS_SELECT_INVALID')
        owner = await _one(db, "SELECT 1 FROM production_attempt WHERE output_asset_id=? AND job_id=? AND clip_id=? AND stage='GENERATING_CLIPS' AND request_id IS NULL",
                           (asset_id, job_id, clip_id))
        if not owner:
            raise VidsTaskError('Phiên bản không thuộc lane Google Vids của clip này.', 'VIDS_SELECT_INVALID')
        await db.execute("UPDATE production_clip SET output_asset_id=?,status='COMPLETED',error=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id=?",
                         (asset_id, clip_id))
    return await review(batch_id)


async def continue_clips(batch_id):
    """Generate ONLY the clips that have no Vids version yet, one submission at
    a time (the LAB executes them sequentially on the single chosen profile).
    Clips that already have a version — READY, FAILED or UNKNOWN — are never
    touched by continue; those belong to regenerate / Auto Retry. Returns the
    refreshed Tab-3 review payload."""
    from agent.db.production_phased_video import review
    missing = []
    async with transaction() as db:
        batch = await _one(db, 'SELECT * FROM production_input_batch WHERE id=?', (batch_id,))
        if not batch:
            raise VidsTaskError('Không tìm thấy lô.', 'VIDS_BATCH_UNKNOWN', 404)
        if batch['review_mode'] != 'HYBRID' or not batch['materialized_at']:
            raise VidsTaskError('Lô không phải Hybrid đã materialize.', 'VIDS_BATCH_NOT_HYBRID')
        _vids_config(batch)
        for item in await _rows(db, 'SELECT job_id FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position', (batch_id,)):
            job = await _get_job(db, item['job_id']) if item['job_id'] else None
            if not job or job.get('review_mode') != 'HYBRID' or job.get('video_engine') != 'GOOGLE_VIDS' or job.get('archived_at'):
                continue
            for clip in job['clips']:
                existing = await _existing_vids_attempt(db, job['id'], clip['id'])
                if not existing:
                    missing.append((job['id'], clip['id']))
    errors = []
    for job_id, clip_id in missing:
        try:
            await generate_clip(batch_id, job_id, clip_id)
        except VidsTaskError as exc:
            errors.append({'clip_id': clip_id, 'code': exc.code, 'message': str(exc)})
    payload = await review(batch_id)
    payload['continue_errors'] = errors
    payload['continue_missing'] = len(missing)
    return payload


async def retry_failed_clips(batch_id):
    """Bulk "Tạo lại các clip lỗi" of one Hybrid batch.

    Every Hybrid clip whose vids lane is terminally FAILED gets ONE new
    attempt; all submissions are queued first and exactly one scoped
    scheduler start covers them (Parallel V2: up to the batch's Max Workers
    generations inside one profile/tab — the scope holds every queued task,
    not just five). COMPLETED, SUBMITTED and UNKNOWN clips are never retried
    — those belong to the per-clip actions — and a running scope is never
    widened: tasks queue anyway and the video tab's Resume dispatches them
    once the current turn ends. Concurrent bulk calls serialize on the batch
    guard; the summary reports exactly what was submitted, skipped, errored
    and queued — never a success the LAB did not confirm."""
    from agent.db.production_phased_video import review
    if batch_id in _ACTIVE_BATCHES:
        raise VidsTaskError('Đang xử lý một lượt tạo video khác cho lô này.', 'VIDS_BATCH_BUSY')
    _ACTIVE_BATCHES.add(batch_id)
    try:
        # Scope truth BEFORE any submission: a running turn is never widened;
        # its tasks queue anyway and Resume dispatches them when it ends.
        client = vids_adapter.lab_client()
        try:
            scope = await vids_adapter.scheduler_scope(client=client)
        except VidsLabScopeUnsupported as exc:
            raise VidsTaskError(str(exc), 'VIDS_SCOPE_UNSUPPORTED') from None
        except VidsLabOffline as exc:
            raise VidsTaskError(str(exc), 'VIDS_LAB_OFFLINE') from None
        except VidsLabError as exc:
            raise VidsTaskError(str(exc), 'VIDS_LAB_PREFLIGHT_FAILED') from None
        scope_running = bool(scope.get('scheduler_running'))
        candidates, skipped = [], []
        async with schema._db_lock:
            db = await schema.get_db()
            batch = await _hybrid_batch(db, batch_id)
            _vids_config(batch)
            max_workers = await production_vids.get_max_workers(db, batch_id)
            items = await _rows(db, 'SELECT job_id FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position',
                                (batch_id,))
            for item in items:
                job = await _get_job(db, item['job_id']) if item['job_id'] else None
                if not job or job.get('review_mode') != 'HYBRID' or job.get('video_engine') != 'GOOGLE_VIDS' or job.get('archived_at'):
                    continue
                for clip in job['clips']:
                    existing = await _existing_vids_attempt(db, job['id'], clip['id'])
                    status = (existing['vids_status'] or 'PENDING') if existing else None
                    if status == 'FAILED':
                        candidates.append((job['id'], clip['id']))
                    elif existing:
                        skipped.append({'job_id': job['id'], 'clip_id': clip['id'], 'vids_status': status,
                                        'reason': 'Task Google Vids chưa xác định kết quả; không tự gửi lại.' if status == 'UNKNOWN'
                                        else 'Task đang chạy hoặc đã xếp hàng; dùng nút Tạo lại của clip.' if status == 'SUBMITTED'
                                        else 'Clip đã có phiên bản hoàn thành; không tạo lại.'})
        submitted, errors = [], []
        for job_id, clip_id in candidates:
            try:
                await _create_and_submit(batch_id, job_id, clip_id, None, False)
            except VidsTaskError as exc:
                errors.append({'job_id': job_id, 'clip_id': clip_id, 'code': exc.code, 'message': str(exc)})
                continue
            row = await _attempt_snapshot(job_id, clip_id)
            vids_status = (row or {}).get('vids_status') or 'PENDING'
            if vids_status in ('PENDING', 'UNKNOWN'):
                errors.append({'job_id': job_id, 'clip_id': clip_id, 'code': 'VIDS_SUBMISSION_UNKNOWN',
                               'message': 'LAB chưa xác nhận task; không tự gửi lại.'})
            elif row:
                submitted.append({'job_id': job_id, 'clip_id': clip_id, 'lab_task_id': row['lab_task_id']})
        async with schema._db_lock:
            db = await schema.get_db()
            queued = sorted(set(_queued_lab_tasks(await _batch_task_rows(db, batch_id))))
        scheduler = {'started': False, 'running': scope_running, 'queued': len(queued),
                     'owner': None, 'reason': None,
                     'max_concurrent_generations': max_workers}
        if not queued:
            scheduler['reason'] = 'nothing_queued'
        elif scope_running:
            # Honest state: the tasks wait for the running turn; Resume opens them.
            scheduler['reason'] = 'already_running'
        else:
            try:
                result = await _start_queued_scope(batch_id)
            except VidsTaskError as exc:
                # Tasks stay queued; the video tab's Resume action opens them.
                scheduler.update(reason=exc.code, error=str(exc))
            else:
                scheduler.update(started=bool(result.get('started')), running=bool(result.get('running')),
                                 queued=int(result.get('queued') or len(queued)),
                                 owner=result.get('owner'), reason=result.get('reason'),
                                 max_concurrent_generations=int(result.get('max_concurrent_generations') or max_workers))
        payload = await review(batch_id)
        payload['bulk_retry'] = {'candidates': len(candidates), 'submitted': submitted,
                                 'skipped': skipped, 'errors': errors, 'queued': len(queued),
                                 'resume_hint': bool(queued) and not scheduler['started'],
                                 'scheduler': scheduler}
        return payload
    finally:
        _ACTIVE_BATCHES.discard(batch_id)


async def _preflight_lab(config):
    """Refuse the turn when the LAB cannot run exactly this scope safely.

    Offline LAB, an unknown/disabled profile or an already-running scheduler
    all stop the action before any approval or submission; an older LAB
    without scoped scheduling fails closed instead of widening to the global
    queue."""
    client = vids_adapter.lab_client()
    try:
        profiles = await client.profiles()
        vids_adapter._check_profile(profiles, config['profile_id'])
        scope = await vids_adapter.scheduler_scope(client=client)
    except VidsLabScopeUnsupported as exc:
        raise VidsTaskError(str(exc), 'VIDS_SCOPE_UNSUPPORTED') from None
    except VidsLabOffline as exc:
        raise VidsTaskError(str(exc), 'VIDS_LAB_OFFLINE') from None
    except VidsLabError as exc:
        raise VidsTaskError(str(exc), 'VIDS_LAB_PREFLIGHT_FAILED') from None
    if scope.get('scheduler_running'):
        raise VidsTaskError('LAB scheduler đang chạy một lượt khác; chờ lượt hiện tại kết thúc.',
                            'VIDS_SCHEDULER_BUSY')
    return client


async def start_selected(batch_id, job_ids):
    """The single "Tiếp tục tạo video cho N sản phẩm" action of a Hybrid batch.

    Order is explicit and one-way: preflight the exact selection and the LAB,
    approve the exact shown image of every selected product, submit only clips
    that have no Vids task yet, then start the LAB scheduler scoped to the
    task ids of this turn. Nothing is ever rolled back or resubmitted on a
    partial failure; the returned action summary reports what really happened.
    A product that is not ticked is never approved, submitted or dispatched."""
    from agent.db.production_phased import PhasedError, _image_versions, _selection, select_image
    from agent.db.production_phased_video import review
    if batch_id in _ACTIVE_BATCHES:
        raise VidsTaskError('Đang xử lý một lượt tạo video khác cho lô này.', 'VIDS_BATCH_BUSY')
    _ACTIVE_BATCHES.add(batch_id)
    try:
        requested = [str(job_id) for job_id in job_ids]
        async with schema._db_lock:
            db = await schema.get_db()
            batch = await _hybrid_batch(db, batch_id)
            config = _vids_config(batch)
            max_workers = await production_vids.get_max_workers(db, batch_id)
            items = await _rows(db, 'SELECT job_id FROM production_input_batch_item WHERE input_batch_id=? ORDER BY position',
                                (batch_id,))
            known = {item['job_id'] for item in items if item['job_id']}
            if not requested:
                raise VidsTaskError('Chưa chọn sản phẩm nào để tạo video.', 'VIDS_JOB_REQUIRED', 400)
            if any(job_id not in known for job_id in requested):
                raise VidsTaskError('Có sản phẩm đã chọn không thuộc lô này.', 'VIDS_JOB_NOT_IN_BATCH', 400)
            plans, blocked = [], []
            for job_id in requested:
                job = await _get_job(db, job_id)
                if not job or job.get('review_mode') != 'HYBRID' or job.get('video_engine') != 'GOOGLE_VIDS' or job.get('archived_at'):
                    blocked.append({'job_id': job_id, 'reason': 'Job không còn dùng Google Vids hoặc đã lưu trữ.'})
                    continue
                versions = await _image_versions(db, job)
                if any(version['status'] == 'GENERATING' for version in versions):
                    blocked.append({'job_id': job_id, 'reason': 'Ảnh đang được tạo lại; chờ kết quả trước khi tạo video.'})
                    continue
                selected, _ = _selection(job, versions)
                if not selected or selected['status'] != 'READY':
                    blocked.append({'job_id': job_id, 'reason': 'Chưa có ảnh dùng được để tạo video.'})
                    continue
                plans.append({'job': job, 'asset_id': selected['asset_id'],
                              'needs_approval': job.get('approved_image_asset_id') != selected['asset_id']})
        # Step 1: LAB preflight — no approval and no submission before this passes.
        await _preflight_lab(config)
        # Step 2: approve the exact selected version; already-approved images are skipped.
        approved, already_approved = [], []
        for plan in plans:
            if not plan['needs_approval']:
                already_approved.append(plan['job']['id'])
                continue
            try:
                await select_image(batch_id, plan['job']['id'], plan['asset_id'])
                approved.append(plan['job']['id'])
            except PhasedError as exc:
                blocked.append({'job_id': plan['job']['id'], 'reason': str(exc)})
        accepted = set(approved) | set(already_approved)
        # Step 3: submit only missing clips; in-flight and terminal tasks are never resent.
        submitted, skipped, errors = [], [], []
        for plan in plans:
            if plan['job']['id'] not in accepted:
                continue
            for clip in plan['job']['clips']:
                existing = await _attempt_snapshot(plan['job']['id'], clip['id'])
                if existing:
                    status = existing['vids_status'] or 'PENDING'
                    if status in ('PENDING', 'UNKNOWN'):
                        blocked.append({'job_id': plan['job']['id'], 'clip_id': clip['id'],
                                        'reason': 'Có task Google Vids chưa xác định kết quả; không tự gửi lại.'})
                    else:
                        skipped.append({'job_id': plan['job']['id'], 'clip_id': clip['id'],
                                        'lab_task_id': existing['lab_task_id'],
                                        'reason': 'Task đã có; không gửi lại.' if status == 'SUBMITTED'
                                        else 'Clip đã có phiên bản; không gửi lại.'})
                    continue
                try:
                    await generate_clip(batch_id, plan['job']['id'], clip['id'])
                except VidsTaskError as exc:
                    errors.append({'job_id': plan['job']['id'], 'clip_id': clip['id'], 'reason': str(exc)})
                    continue
                row = await _attempt_snapshot(plan['job']['id'], clip['id'])
                if row and (row['vids_status'] or 'PENDING') in ('PENDING', 'UNKNOWN'):
                    errors.append({'job_id': plan['job']['id'], 'clip_id': clip['id'],
                                   'reason': 'LAB chưa xác nhận task; không tự gửi lại.'})
                elif row:
                    submitted.append({'job_id': plan['job']['id'], 'clip_id': clip['id'],
                                      'lab_task_id': row['lab_task_id']})
        # Step 4: enable dispatch for exactly this turn's LAB tasks and nothing else.
        scheduler = {'started': False, 'owned': False, 'running': False, 'scope_size': 0,
                     'owner': None, 'reason': None, 'max_concurrent_generations': max_workers}
        scope_ids = []
        if accepted:
            async with schema._db_lock:
                db = await schema.get_db()
                rows = await _rows(db, """SELECT t.status, t.lab_task_id FROM production_vids_task t
                    JOIN production_input_batch_item i ON i.job_id=t.job_id
                    WHERE i.input_batch_id=? AND t.job_id IN (%s)"""
                    % ','.join('?' * len(accepted)), (batch_id, *sorted(accepted)))
            scope_ids = _scope_lab_tasks(rows)
        if scope_ids:
            owner = f'flowkit:{batch_id}:{uuid4().hex[:12]}'
            try:
                result = await vids_adapter.start_scheduler_scope(
                    scope_ids, owner=owner, max_concurrent_generations=max_workers)
            except VidsLabError as exc:
                scheduler['reason'] = str(exc)
            else:
                scheduler.update(started=bool(result.get('started')), owned=bool(result.get('owned')),
                                 running=bool(result.get('running')),
                                 scope_size=int(result.get('scope_size') or 0),
                                 owner=result.get('owner') or owner, reason=result.get('reason'),
                                 max_concurrent_generations=int(result.get('max_concurrent_generations')
                                                                or max_workers))
                if result.get('running'):
                    _ACTION_SCOPES[batch_id] = {'owner': scheduler['owner'], 'task_ids': scope_ids,
                                                'max_workers': max_workers}
        else:
            scheduler['reason'] = 'no_active_tasks'
        payload = await review(batch_id)
        payload['action'] = {'requested': len(requested), 'approved': approved,
                             'already_approved': already_approved, 'submitted': submitted,
                             'skipped': skipped, 'blocked': blocked, 'errors': errors,
                             'scheduler': scheduler}
        return payload
    finally:
        _ACTIVE_BATCHES.discard(batch_id)


def _active_generations(scope) -> int:
    value = scope.get('active_generations')
    if isinstance(value, (list, tuple, set)):
        return len(value)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _locally_active(rows) -> int:
    """Last known in-flight count when the LAB cannot be asked."""
    return sum(1 for row in rows if row['status'] == 'SUBMITTED'
               and (row['lab_status'] or '') in ('dispatching', 'running', 'verifying'))


def _validate_max_workers(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise VidsTaskError('Số video tạo đồng thời phải là số nguyên.',
                            'VIDS_MAX_WORKERS_INVALID', 400) from None
    if number < production_vids.MAX_WORKERS_MIN:
        raise VidsTaskError('Số video tạo đồng thời phải từ 1 trở lên.',
                            'VIDS_MAX_WORKERS_INVALID', 400)
    return min(number, production_vids.MAX_WORKERS_MAX)


async def scheduler_state(batch_id):
    """Read-only: how many tasks of this batch still wait and whether the LAB
    can safely resume them. The video tab shows the resume action only when
    queued tasks exist and the scheduler is OFF, plus the batch's Max Workers
    and how many generations are really running right now."""
    from agent.services.vids_adapter import scheduler_scope
    state = {'reachable': False, 'running': False, 'scope_active': False, 'scope_size': 0,
             'queued_tasks': 0, 'can_resume': False, 'resume_block_reason': None, 'error': None,
             'max_workers': production_vids.MAX_WORKERS_MIN,
             'max_concurrent_generations': production_vids.MAX_WORKERS_MIN,
             'active_generations': 0, 'owned': False}
    async with schema._db_lock:
        db = await schema.get_db()
        await _hybrid_batch(db, batch_id)
        rows = await _batch_task_rows(db, batch_id)
        state['max_workers'] = await production_vids.get_max_workers(db, batch_id)
        state['max_concurrent_generations'] = state['max_workers']
    queued = _queued_lab_tasks(rows)
    state['queued_tasks'] = len(queued)
    try:
        scope = await scheduler_scope()
    except VidsLabError as exc:
        state['error'] = str(exc)
        state['active_generations'] = _locally_active(rows)
    else:
        owner = str(scope.get('owner') or '')
        state.update(reachable=True, running=bool(scope.get('scheduler_running')),
                     scope_active=bool(scope.get('scope_active')),
                     scope_size=int(scope.get('scope_size') or 0),
                     active_generations=_active_generations(scope),
                     max_concurrent_generations=int(scope.get('max_concurrent_generations')
                                                    or state['max_workers']),
                     owned=bool(scope.get('scope_active')) and owner.startswith(f'flowkit:{batch_id}:'))
    if not state['reachable']:
        state['resume_block_reason'] = state['error']
    elif state['running']:
        state['resume_block_reason'] = 'LAB scheduler đang chạy; chờ lượt hiện tại kết thúc.'
    elif not queued:
        state['resume_block_reason'] = 'Không có task Google Vids nào đang chờ.'
    else:
        state['can_resume'] = True
    return state


async def set_max_workers(batch_id, value):
    """Persist the batch's Max Workers and hot-apply it to this batch's running
    scope. The LAB only reads the limit right before a NEW submission, so
    lowering it never aborts a generation already in flight; raising it lets
    the current turn submit more clips without restarting anything."""
    saved = _validate_max_workers(value)
    async with schema._db_lock:
        db = await schema.get_db()
        await _hybrid_batch(db, batch_id)
        saved = await production_vids.set_max_workers(db, batch_id, saved)
    entry = _ACTION_SCOPES.get(batch_id)
    if entry is not None:
        entry['max_workers'] = saved
    owner = entry.get('owner') if entry else None
    if not owner:
        # After a FlowKit restart the turn entry is gone but the LAB still holds
        # the owner string this batch generated; only that prefix may be updated.
        try:
            scope = await vids_adapter.scheduler_scope()
        except VidsLabError:
            scope = None
        candidate = str((scope or {}).get('owner') or '')
        if (scope or {}).get('scheduler_running') and (scope or {}).get('scope_active') \
                and candidate.startswith(f'flowkit:{batch_id}:'):
            owner = candidate
    hot_applied, hot_error = False, None
    if owner:
        try:
            result = await vids_adapter.set_scheduler_limit(owner, saved)
        except VidsLabScopeUnsupported as exc:
            hot_error = str(exc)
        except VidsLabError:
            hot_error = None  # offline: the stored value applies to the next turn
        else:
            hot_applied = bool(result.get('updated'))
    state = await scheduler_state(batch_id)
    state.update(saved=saved, hot_applied=hot_applied, hot_error=hot_error)
    return state


async def resume_batch(batch_id):
    """After a restart: re-enable dispatch for the tasks that are still queued.

    Only stored queued/retry_wait LAB tasks are reused — nothing is created,
    resubmitted or widened; the LAB auto-stops once they are all terminal."""
    from agent.db.production_phased_video import review
    if batch_id in _ACTIVE_BATCHES:
        raise VidsTaskError('Đang xử lý một lượt tạo video khác cho lô này.', 'VIDS_BATCH_BUSY')
    _ACTIVE_BATCHES.add(batch_id)
    try:
        async with schema._db_lock:
            db = await schema.get_db()
            batch = await _hybrid_batch(db, batch_id)
            _vids_config(batch)
            rows = await _batch_task_rows(db, batch_id)
            max_workers = await production_vids.get_max_workers(db, batch_id)
        queued = _queued_lab_tasks(rows)
        if not queued:
            return {'started': False, 'queued': 0, 'owner': None, 'reason': 'nothing_queued'}
        client = vids_adapter.lab_client()
        try:
            scope = await vids_adapter.scheduler_scope(client=client)
        except VidsLabScopeUnsupported as exc:
            raise VidsTaskError(str(exc), 'VIDS_SCOPE_UNSUPPORTED') from None
        except VidsLabError as exc:
            raise VidsTaskError(str(exc), 'VIDS_LAB_OFFLINE') from None
        if scope.get('scheduler_running'):
            raise VidsTaskError('LAB scheduler đang chạy; chờ lượt hiện tại kết thúc.', 'VIDS_SCHEDULER_BUSY')
        owner = f'flowkit:{batch_id}:{uuid4().hex[:12]}'
        try:
            result = await vids_adapter.start_scheduler_scope(
                sorted(set(queued)), owner=owner, client=client,
                max_concurrent_generations=max_workers)
        except VidsLabError as exc:
            raise VidsTaskError(str(exc), 'VIDS_SCHEDULER_START_FAILED') from None
        if not result.get('started'):
            raise VidsTaskError('LAB không bật được scheduler theo phạm vi cho các task đang chờ.',
                                'VIDS_SCHEDULER_START_FAILED')
        _ACTION_SCOPES[batch_id] = {'owner': result.get('owner') or owner, 'task_ids': sorted(set(queued)),
                                    'max_workers': max_workers}
        payload = await review(batch_id)
        payload['resume'] = {'started': True, 'queued': len(queued), 'owner': _ACTION_SCOPES[batch_id]['owner'],
                             'max_concurrent_generations': result.get('max_concurrent_generations') or max_workers}
        return payload
    finally:
        _ACTIVE_BATCHES.discard(batch_id)


async def release_owned_scope(batch_id):
    """Stop the scoped scheduler once every task of this turn is terminal.

    Owner-matched by the LAB: a manual/global run or another turn is never
    stopped. When the LAB already auto-stopped (the normal path) this is a
    no-op; an offline LAB keeps the entry so the next poll retries."""
    entry = _ACTION_SCOPES.get(batch_id)
    if not entry or not entry.get('task_ids'):
        _ACTION_SCOPES.pop(batch_id, None)
        return None
    async with schema._db_lock:
        db = await schema.get_db()
        rows = await _rows(db, 'SELECT status FROM production_vids_task WHERE lab_task_id IN (%s)'
                           % ','.join('?' * len(entry['task_ids'])), tuple(entry['task_ids']))
    if any(row['status'] in ('PENDING', 'SUBMITTED', 'UNKNOWN') for row in rows):
        return None
    try:
        result = await vids_adapter.stop_scheduler_scope(entry['owner'], client=vids_adapter.lab_client())
    except VidsLabError:
        return None
    _ACTION_SCOPES.pop(batch_id, None)
    return result
