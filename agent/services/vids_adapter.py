"""Google Vids adapter (Hybrid Task 02A): submit one FlowKit clip to the LAB,
track it and ingest the verified MP4. No UI, no batch runner.

Safety rules encoded here:
- The selected LAB profile is used exactly; no fallback account, no fallback
  to the Flow video engine, no silent 1080p→720p downgrade.
- One attempt owns one LAB task: an attempt_id with a known lab_task_id is
  polled, never resubmitted; an UNKNOWN submission (ack lost) is never
  resubmitted automatically.
- LAB offline is distinguishable from a real FAILED task and never clears
  stored progress.
- The MP4 is only trusted after the official download endpoint, a full
  ffprobe verification and a sha256 digest — never on HTTP 200 alone.
- Source images are resolved from FlowKit's own verified asset rows; client
  supplied paths are never used.
"""
import shutil
from pathlib import Path

from agent.config import OUTPUT_DIR, VIDS_DURATION_TOLERANCE_SEC, VIDS_IMAGE_MAX_BYTES
from agent.db import production_vids
from agent.db.production_vids import VidsTaskError
from agent.db.production_workflow import transaction
from agent.services import production_assets
from agent.services.vids_client import (LAB_MODEL, VidsLabClient, VidsLabOffline,
                                        VidsLabRejected, VidsTaskMissing)

# LAB task states that still mean "work in flight" for FlowKit purposes.
_LAB_ACTIVE = ('queued', 'dispatching', 'running', 'verifying', 'retry_wait')


def vids_dir():
    root = (OUTPUT_DIR / 'vids').resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _staging_path(kind, attempt_id, suffix):
    """Confined staging location owned by FlowKit (inputs and result MP4s)."""
    safe = Path(f'{kind}-{attempt_id}{suffix}').name
    path = vids_dir() / safe
    if not path.resolve().is_relative_to(vids_dir()):
        raise VidsTaskError('Vids staging path escapes its root.', 'VIDS_PATH_ESCAPED')
    return path


def _validate_config(model, aspect_ratio, duration_sec, prompt):
    if model not in LAB_MODEL:
        raise VidsTaskError('Model Google Vids không hỗ trợ.', 'VIDS_MODEL_INVALID')
    if aspect_ratio not in ('9:16', '16:9'):
        raise VidsTaskError('Khung hình Google Vids không hỗ trợ.', 'VIDS_ASPECT_INVALID')
    if duration_sec not in (8, 10):
        raise VidsTaskError('Thời lượng Google Vids phải là 8 hoặc 10 giây.', 'VIDS_DURATION_INVALID')
    if not str(prompt or '').strip():
        raise VidsTaskError('Prompt clip là bắt buộc.', 'VIDS_PROMPT_REQUIRED')


def _check_profile(profiles, profile_id):
    for profile in profiles:
        if profile.get('id') == profile_id:
            if profile.get('enabled') is False:
                raise VidsTaskError('Tài khoản Google Vids đã chọn đang bị tắt trên LAB.', 'VIDS_PROFILE_DISABLED')
            if profile.get('status') == 'disabled':
                raise VidsTaskError('Tài khoản Google Vids đã chọn không khả dụng.', 'VIDS_PROFILE_DISABLED')
            return profile
    raise VidsTaskError('Tài khoản Google Vids đã chọn không tồn tại trên LAB.', 'VIDS_PROFILE_UNKNOWN')


async def _stage_image(attempt_id, asset):
    """Copy the verified local image into the Vids staging area (original
    untouched). Non-JPEG/PNG sources are re-encoded to PNG for the LAB."""
    source = asset.get('local_path')
    if not source or not Path(source).is_file():
        raise VidsTaskError('Ảnh nguồn đã chốt không còn tệp cục bộ; hãy tải lại ảnh trong Quản lý ảnh.',
                            'VIDS_SOURCE_FILE_MISSING')
    data = Path(source).read_bytes()
    if not data or len(data) > VIDS_IMAGE_MAX_BYTES:
        raise VidsTaskError('Ảnh nguồn rỗng hoặc vượt giới hạn 32 MB của LAB.', 'VIDS_SOURCE_SIZE')
    suffix = Path(source).suffix.lower()
    target = _staging_path('input', attempt_id, '.png' if suffix not in ('.jpg', '.jpeg', '.png') else suffix)
    if suffix in ('.jpg', '.jpeg', '.png'):
        target.write_bytes(data)
    else:
        import io
        from PIL import Image
        Image.open(io.BytesIO(data)).convert('RGBA' if suffix == '.webp' else 'RGB').save(target, 'PNG')
    return target


async def submit_clip_task(*, attempt_id, job_id, clip_id=None, position=None, prompt,
                           profile_id, model, aspect_ratio, duration_sec,
                           input_asset_id, client=None):
    """Submit one clip task to the LAB. Idempotent per attempt_id: an attempt
    with a known task id is returned untouched; an UNKNOWN submission is
    never resubmitted here. Returns (row, submitted: bool)."""
    from agent.services.manual_image_acceptance import require_vids_disabled
    require_vids_disabled()
    _validate_config(model, aspect_ratio, duration_sec, prompt)
    client = client or VidsLabClient()

    # Duplicate guard first: never re-enter the LAB for a known attempt.
    async with transaction() as db:
        row, created = await production_vids.create_submission(
            db, attempt_id=attempt_id, job_id=job_id, clip_id=clip_id, position=position,
            prompt=prompt.strip(), profile_id=profile_id, model=model, aspect_ratio=aspect_ratio,
            duration_sec=duration_sec)
    if not created:
        return row, False
    task_id = row['id']
    try:
        asset = await _verified_asset(job_id, input_asset_id)
        staged = await _stage_image(attempt_id, asset)
        async with transaction() as db:
            await db.execute("UPDATE production_vids_task SET input_asset_id=?,input_path=? WHERE id=?",
                             (input_asset_id, str(staged), task_id))
        # Read-only profile check before anything is sent: an invalid, disabled
        # or unknown profile refuses the submit without any generation. The
        # verified identity seen here is snapshotted as the requested identity.
        from agent.db.production_vids_accounts import identity_of
        profile = _check_profile(await client.profiles(), profile_id)
        async with transaction() as db:
            await production_vids.record_requested_identity(db, task_id, identity_of(profile))
        payload = await client.create_task(
            prompt=prompt.strip(), model=LAB_MODEL[model], aspect_ratio=aspect_ratio,
            duration_sec=duration_sec, profile_id=profile_id,
            image_bytes=staged.read_bytes(), image_filename=staged.name)
    except VidsLabOffline:
        # The create request may or may not have reached the LAB: keep UNKNOWN,
        # never auto-resubmit. Task 02B surfaces this to the operator.
        async with transaction() as db:
            await production_vids.mark(db, task_id, 'UNKNOWN', error_code='VIDS_LAB_UNREACHABLE',
                                       error_message='Không nhận được xác nhận từ LAB; không tự gửi lại.')
        return await production_vids.get_by_attempt(attempt_id), False
    except VidsLabRejected as exc:
        # The LAB answered with an error: the attempt is terminal, so a later
        # click never resubmits it; the operator can regenerate explicitly.
        async with transaction() as db:
            await production_vids.mark(db, task_id, 'FAILED', error_code='VIDS_LAB_REJECTED',
                                       error_message=str(exc))
        raise VidsTaskError(str(exc), 'VIDS_LAB_REJECTED') from None
    except VidsTaskError as exc:
        async with transaction() as db:
            await production_vids.mark(db, task_id, 'FAILED', error_code=exc.code, error_message=str(exc))
        raise
    async with transaction() as db:
        await production_vids.attach_lab_task(db, task_id, payload['id'], payload.get('status') or 'queued')
    return await production_vids.get_by_attempt(attempt_id), True


async def _verified_asset(job_id, input_asset_id):
    from agent.db.production import _get_job
    from agent.db import schema
    async with schema._db_lock:
        db = await schema.get_db()
        job = await _get_job(db, job_id)
        if not job:
            raise VidsTaskError('Job không tồn tại.', 'VIDS_JOB_UNKNOWN')
        asset = next((a for a in job['assets'] if a['id'] == input_asset_id), None)
    if not asset or asset.get('kind') != 'GENERATED_IMAGE':
        raise VidsTaskError('Ảnh nguồn phải là ảnh đã tạo trong job này.', 'VIDS_SOURCE_INVALID')
    if asset.get('status') != 'COMPLETED':
        raise VidsTaskError('Ảnh nguồn chưa hoàn tất.', 'VIDS_SOURCE_INVALID')
    metadata = asset.get('metadata') or {}
    if not metadata.get('local_verified') and asset.get('download_status') != 'COMPLETED':
        raise VidsTaskError('Ảnh nguồn chưa được FlowKit xác minh cục bộ.', 'VIDS_SOURCE_UNVERIFIED')
    try:
        production_assets.confined(job_id, asset.get('local_path'))
    except (production_assets.OutputError, ValueError) as exc:
        raise VidsTaskError('Đường dẫn ảnh nguồn không thuộc job.', 'VIDS_SOURCE_INVALID') from exc
    return asset


async def scheduler_scope(client=None):
    """Read-only LAB scope state; refused by an older LAB (fail closed)."""
    return await (client or VidsLabClient()).scheduler_scope()


def lab_client():
    """Factory kept in this module so tests can substitute the LAB at one seam."""
    return VidsLabClient()


async def start_scheduler_scope(task_ids, owner=None, client=None, max_concurrent_generations=None):
    """Enable dispatch for exactly these LAB task ids; never the global queue.
    `max_concurrent_generations` is the batch's Max Workers setting: the LAB
    keeps one profile/tab and submits up to N generations inside it."""
    from agent.services.manual_image_acceptance import require_vids_disabled
    require_vids_disabled()
    return await (client or VidsLabClient()).start_scheduler_scope(
        task_ids, owner=owner, max_concurrent_generations=max_concurrent_generations)


async def set_scheduler_limit(owner, max_concurrent_generations, client=None):
    """Hot-save the running scope's concurrency; owner-matched by the LAB."""
    return await (client or VidsLabClient()).set_scheduler_limit(owner, max_concurrent_generations)


async def stop_scheduler_scope(owner, client=None):
    """Stop only a scope this owner started (no-op when already auto-stopped)."""
    return await (client or VidsLabClient()).stop_scheduler_scope(owner)


async def cancel_queued_task(lab_task_id, client=None):
    """LAB-confirmed cancellation of a not-yet-executed task. A task a worker
    already owns answers 409 and is never treated as cancelled."""
    payload = await (client or VidsLabClient()).cancel_task(lab_task_id)
    status = str(((payload or {}).get('task') or {}).get('status') or '').lower()
    if status != 'cancelled':
        raise VidsTaskError('LAB chưa xác nhận hủy task đang chờ.', 'VIDS_CANCEL_UNCONFIRMED')
    return payload


async def poll_attempt(attempt_id, client=None):
    """One LAB poll for the attempt's known task. Offline leaves the stored
    row untouched and reports lab_reachable=False; completed triggers the
    MP4 ingest; failed/cancelled records the LAB error verbatim. Terminal
    rows (COMPLETED/FAILED) are returned as-is: polling never re-downloads
    or revives a closed attempt."""
    client = client or VidsLabClient()
    row = await production_vids.get_by_attempt(attempt_id)
    if not row:
        raise VidsTaskError('Không có task Vids cho attempt này.', 'VIDS_ATTEMPT_UNKNOWN', 404)
    if row['status'] in ('COMPLETED', 'FAILED'):
        return {**row, 'lab_reachable': None}
    if not row['lab_task_id']:
        # PENDING/UNKNOWN without a task id: the submit never got acknowledged,
        # so its fate is unknown. Never auto-resubmit from the poll path either.
        return {**row, 'lab_reachable': None}
    try:
        detail = await client.task(row['lab_task_id'])
    except VidsLabOffline:
        return {**row, 'lab_reachable': False}
    except VidsTaskMissing as exc:
        async with transaction() as db:
            await production_vids.mark(db, row['id'], 'FAILED', lab_status='missing',
                                       error_code='VIDS_TASK_MISSING_AT_LAB', error_message=str(exc))
        return await production_vids.get_by_attempt(attempt_id)
    lab_status = (detail.get('status') or '').lower()
    # Durable submit/execution evidence. The LAB reports which account actually
    # ran the task; a queued task (no submit state, not dispatched) proves nothing.
    submission = str(detail.get('submission_state') or '') or None
    assigned = detail.get('assigned_profile_id')
    identity = detail.get('assigned_identity') or {}
    # The LAB snapshots the identity in the same claim that bound the profile;
    # a snapshot naming another profile proves nothing about this task.
    if str(identity.get('profile_id') or '') != str(assigned or ''):
        identity = {}
    executed = submission in ('SUBMITTED', 'NOT_SUBMITTED', 'UNKNOWN') or lab_status in (
        'dispatching', 'running', 'verifying', 'completed')
    if submission or (assigned and executed):
        async with transaction() as db:
            if submission:
                await production_vids.record_submission_state(db, row['id'], submission)
            if assigned and executed:
                await production_vids.record_actual_evidence(
                    db, row['attempt_id'], assigned,
                    f"lab_task:{row['lab_task_id']}:{lab_status}:{submission or 'unknown'}",
                    identity=identity)
    if lab_status == 'completed':
        if detail.get('has_video') or detail.get('video_url'):
            return await _ingest(row, client, detail)
        async with transaction() as db:
            await production_vids.mark(db, row['id'], 'FAILED', lab_status=lab_status,
                                       error_code='VIDS_COMPLETED_WITHOUT_VIDEO',
                                       error_message='LAB báo hoàn thành nhưng không có tệp video.')
        return {**await production_vids.get_by_attempt(attempt_id), 'lab_reachable': True}
    if lab_status in ('failed', 'cancelled'):
        async with transaction() as db:
            await production_vids.mark(db, row['id'], 'FAILED', lab_status=lab_status,
                                       error_code=detail.get('error_code') or f'VIDS_LAB_{lab_status.upper()}',
                                       error_message=detail.get('error_message') or f'LAB báo {lab_status}.')
        return {**await production_vids.get_by_attempt(attempt_id), 'lab_reachable': True}
    async with transaction() as db:
        await production_vids.mark(db, row['id'], 'SUBMITTED', lab_status=lab_status or None)
    return {**await production_vids.get_by_attempt(attempt_id), 'lab_reachable': True}


def _verify_probe(row, probe):
    """Duration, orientation, resolution and size must match the request."""
    expected_long = 1920 if row['model'] == 'OMNI_1080P' else 1280
    long_edge = max(probe['width'], probe['height'])
    if abs(probe['duration'] - row['duration_sec']) > VIDS_DURATION_TOLERANCE_SEC:
        raise VidsTaskError(f"Thời lượng thực tế {probe['duration']:.2f}s khác yêu cầu {row['duration_sec']}s.",
                            'VIDS_DURATION_MISMATCH')
    vertical = row['aspect_ratio'] == '9:16'
    if vertical and probe['height'] <= probe['width']:
        raise VidsTaskError('Video không đúng khung hình dọc 9:16.', 'VIDS_ORIENTATION_MISMATCH')
    if not vertical and probe['width'] <= probe['height']:
        raise VidsTaskError('Video không đúng khung hình ngang 16:9.', 'VIDS_ORIENTATION_MISMATCH')
    if long_edge != expected_long:
        raise VidsTaskError(f'Độ phân giải {probe["width"]}x{probe["height"]} không khớp model đã yêu cầu.',
                            'VIDS_RESOLUTION_MISMATCH')


async def _ingest(row, client, detail):
    """Download via the official endpoint, verify with ffprobe, store the
    result. Failure keeps the row FAILED with a clear reason and preserves
    the downloaded file for inspection."""
    try:
        payload, content_type = await client.download(row['lab_task_id'])
        if payload and 'video' not in (content_type or '') and not payload[:12].startswith(b'\x00\x00\x00'):
            raise VidsTaskError('Tệp tải về không phải video MP4.', 'VIDS_DOWNLOAD_NOT_VIDEO')
        if not payload or len(payload) <= 1024:
            raise VidsTaskError('Tệp video tải về rỗng hoặc quá nhỏ.', 'VIDS_DOWNLOAD_EMPTY')
        target = _staging_path('clip', row['attempt_id'], '.mp4')
        temp = target.with_suffix('.part.mp4')
        temp.write_bytes(payload)
        shutil.move(temp, target)
        probe = production_assets.probe(target)
        _verify_probe(row, probe)
        async with transaction() as db:
            await production_vids.save_result(
                db, row['id'], output_path=str(target), sha256=probe['sha256'],
                size_bytes=probe['size_bytes'], probed_duration=probe['duration'],
                probed_width=probe['width'], probed_height=probe['height'])
    except VidsTaskMissing as exc:
        async with transaction() as db:
            await production_vids.mark(db, row['id'], 'FAILED', lab_status='completed',
                                       error_code='VIDS_DOWNLOAD_MISSING', error_message=str(exc))
    except (VidsTaskError, production_assets.OutputError) as exc:
        code = getattr(exc, 'code', 'VIDS_INGEST_FAILED')
        async with transaction() as db:
            await production_vids.mark(db, row['id'], 'FAILED', lab_status='completed',
                                       error_code=code, error_message=str(exc))
    return await production_vids.get_by_attempt(row['attempt_id'])
