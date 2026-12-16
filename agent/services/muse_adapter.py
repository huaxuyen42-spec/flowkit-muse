"""Muse adapter (Flow x Muse lane): submit one FlowKit clip to the local muse2api
gateway on ONE chosen account, track it and ingest the verified MP4.

Safety rules encoded here:
- The chosen account is used exactly (the gateway pins it and never rotates,
  retries or hedges); FlowKit alone decides any retry.
- The task row is written before any HTTP call and carries a stable
  Idempotency-Key, so a POST whose answer was lost is replayed with the same key
  and can never start a second generation.
- A failure the gateway cannot prove "no video" for (timeout, interrupted,
   unknown after send, task vanished) becomes UNKNOWN. Only the opt-in scheduler
   may start a separate replacement attempt.
- The MP4 is trusted only after download, MP4 signature, a full ffprobe/ffmpeg
  decode and a sha256 digest — never on HTTP 200 alone.
- Source images come from FlowKit's own verified asset rows; no client path.
"""
import shutil
from pathlib import Path

from agent.config import MUSE_IMAGE_MAX_BYTES, MUSE_MIN_DURATION_SEC, OUTPUT_DIR
from agent.db import production_muse, schema
from agent.db.production import _one
from agent.db.production_muse import MuseTaskError, classify_failure
from agent.db.production_workflow import transaction
from agent.services import production_assets
from agent.services.muse_client import (MuseGatewayClient, MuseGatewayConfigError,
                                        MuseGatewayOffline, MuseGatewayRejected)

_MIME = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}
# HTTP answers that prove the gateway refused before creating any task.
_REFUSED_BEFORE_TASK = (400, 401, 403, 404, 409, 413, 422, 429)
_SENDING = set()


def gateway_client():
    """Factory kept in this module so tests can substitute the gateway at one seam."""
    return MuseGatewayClient()


def require_dispatch_allowed():
    """Same fence as Google Vids: the manual image acceptance runtime never spends video quota."""
    from agent.services import manual_image_acceptance
    if manual_image_acceptance.ENABLED:
        raise MuseTaskError('Muse dispatch is disabled in manual image acceptance mode.', 'MUSE_DISABLED_MODE')
    from agent.services import render_gate
    if render_gate.enabled():
        raise MuseTaskError(render_gate.MESSAGE, 'VIDEO_SUBMIT_BLOCKED')


def muse_dir():
    root = (OUTPUT_DIR / 'muse').resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _staging_path(kind, attempt_id, suffix):
    path = muse_dir() / Path(f'{kind}-{attempt_id}{suffix}').name
    if not path.resolve().is_relative_to(muse_dir()):
        raise MuseTaskError('Muse staging path escapes its root.', 'MUSE_PATH_ESCAPED')
    return path


async def _verified_asset(job_id, input_asset_id):
    from agent.db import schema
    from agent.db.production import _get_job
    async with schema._db_lock:
        db = await schema.get_db()
        job = await _get_job(db, job_id)
        if not job:
            raise MuseTaskError('Job không tồn tại.', 'MUSE_JOB_UNKNOWN')
        asset = next((a for a in job['assets'] if a['id'] == input_asset_id), None)
    if not asset or asset.get('kind') != 'GENERATED_IMAGE' or asset.get('status') != 'COMPLETED':
        raise MuseTaskError('Ảnh nguồn phải là ảnh đã tạo xong trong job này.', 'MUSE_SOURCE_INVALID')
    if not (asset.get('local_path') and Path(asset['local_path']).is_file()):
        from agent.services.flow_client import get_flow_client
        try:
            await production_assets.ensure_generated_image(asset, get_flow_client())
        except production_assets.OutputError as exc:
            raise MuseTaskError(str(exc), 'MUSE_SOURCE_FILE_MISSING') from None
        async with schema._db_lock:
            job = await _get_job(await schema.get_db(), job_id)
            asset = next((a for a in (job or {}).get('assets', []) if a['id'] == input_asset_id), None)
        if not asset:
            raise MuseTaskError('Ảnh nguồn không còn khả dụng.', 'MUSE_SOURCE_INVALID')
    metadata = asset.get('metadata') or {}
    if not metadata.get('local_verified') and asset.get('download_status') != 'COMPLETED':
        raise MuseTaskError('Ảnh nguồn chưa được FlowKit xác minh cục bộ.', 'MUSE_SOURCE_UNVERIFIED')
    try:
        production_assets.confined(job_id, asset.get('local_path'))
    except (production_assets.OutputError, ValueError, TypeError) as exc:
        raise MuseTaskError('Đường dẫn ảnh nguồn không thuộc job.', 'MUSE_SOURCE_INVALID') from exc
    return asset


def _read_image(asset):
    source = asset.get('local_path')
    if not source or not Path(source).is_file():
        raise MuseTaskError('Ảnh nguồn đã chốt không còn tệp cục bộ; hãy tải lại ảnh trong Quản lý ảnh.',
                            'MUSE_SOURCE_FILE_MISSING')
    data = Path(source).read_bytes()
    if not data or len(data) > MUSE_IMAGE_MAX_BYTES:
        raise MuseTaskError('Ảnh nguồn rỗng hoặc vượt giới hạn 40 MB của Muse.', 'MUSE_SOURCE_SIZE')
    suffix = Path(source).suffix.lower()
    if suffix in _MIME:
        return data, _MIME[suffix], suffix
    import io
    from PIL import Image
    stream = io.BytesIO()
    Image.open(io.BytesIO(data)).convert('RGB').save(stream, 'PNG')
    return stream.getvalue(), 'image/png', '.png'


async def _job_and_flag(job_id, input_asset_id):
    """Verified source image plus the batch's include-ref switch (read at send
    time, so a change after continue-clips still applies)."""
    from agent.db import schema
    from agent.db.production import _get_job
    async with schema._db_lock:
        db = await schema.get_db()
        job = await _get_job(db, job_id)
        if not job:
            raise MuseTaskError('Job không tồn tại.', 'MUSE_JOB_UNKNOWN')
        row = await (await db.execute('''SELECT b.include_ref_video FROM production_input_batch_item i
            JOIN production_input_batch b ON b.id=i.input_batch_id WHERE i.job_id=?''', (job_id,))).fetchone()
    return job, bool(row and row[0])


def _product_photo(job, asset_id):
    """The original product photo (REF_A) as bytes. Only REF_A qualifies: a preset
    KOL reference must never be sent as an ingredient."""
    reference = next((a for a in sorted(job.get('references') or [], key=lambda a: a['position'])
                      if a.get('reference_role') == 'REF_A'), None)
    if not reference:
        raise MuseTaskError('Lô đang bật gửi kèm ảnh sản phẩm gốc nhưng job không có ảnh Ref A.',
                            'MUSE_REFERENCE_MISSING')
    if reference.get('id') == asset_id:
        raise MuseTaskError('Ảnh sản phẩm gốc trùng ảnh 1; tắt gửi kèm ảnh gốc hoặc chọn ảnh khác.',
                            'MUSE_REFERENCE_DUPLICATE')
    try:
        production_assets.confined(job['id'], reference.get('local_path'))
    except (production_assets.OutputError, ValueError, TypeError) as exc:
        raise MuseTaskError('Đường dẫn ảnh sản phẩm gốc không thuộc job.', 'MUSE_REFERENCE_INVALID') from exc
    return _read_image(reference)[0], _MIME.get(Path(reference['local_path']).suffix.lower(),
                                               'image/png')


async def send_reserved_task(row, client=None):
    """Submit or replay one reservation with its own Idempotency-Key."""
    require_dispatch_allowed()
    attempt_id = row['attempt_id']
    if attempt_id in _SENDING:
        return row, False
    _SENDING.add(attempt_id)
    try:
        row = await production_muse.get_by_attempt(attempt_id)
        if row['status'] != 'PENDING' or row['gateway_task_id']:
            return row, False
        return await _send(row, client)
    finally:
        _SENDING.discard(attempt_id)


async def _send(row, client=None):
    task_id = row['id']
    try:
        client = client or gateway_client()
        asset = await _verified_asset(row['job_id'], row['input_asset_id'])
        image, mime, suffix = _read_image(asset)
        staged = _staging_path('input', row['attempt_id'], suffix)
        staged.write_bytes(image)
        async with transaction() as db:
            await db.execute('UPDATE production_muse_task SET input_path=? WHERE id=?', (str(staged), task_id))
        images = [(image, mime)]
        job, include_ref = await _job_and_flag(row['job_id'], row['input_asset_id'])
        if include_ref:
            images.append(_product_photo(job, row['input_asset_id']))
        async with schema._db_lock:
            if await production_muse.video_limit_active(await schema.get_db(), row['account_id']):
                # Keep the original key for an unresolved acknowledgement.
                return row, False
        payload = await client.create_video(
            prompt=row['prompt'], images=images,
            duration_sec=row['duration_sec'], aspect_ratio=row['aspect_ratio'],
            account_id=row['account_id'], idempotency_key=row['idempotency_key'])
    except MuseGatewayOffline:
        # The POST may have been accepted. Stay PENDING: the replay uses the same
        # Idempotency-Key, so it returns that task instead of creating another.
        async with transaction() as db:
            await production_muse.mark(db, task_id, 'PENDING', error_code='GATEWAY_UNREACHABLE',
                                       error_message='Chưa nhận xác nhận từ gateway; sẽ gửi lại cùng khóa chống trùng.')
        return await production_muse.get_by_attempt(row['attempt_id']), False
    except MuseGatewayRejected as exc:
        if exc.status is not None and exc.status < 300:
            # The gateway accepted the POST (2xx) but its answer is not the patched
            # contract: a task may now run, possibly on another account. Never replay.
            async with transaction() as db:
                await production_muse.mark(db, task_id, 'UNKNOWN', error_code='GATEWAY_CONTRACT_MISMATCH',
                                           error_message=str(exc))
            raise MuseTaskError(str(exc), 'GATEWAY_CONTRACT_MISMATCH') from None
        if exc.status in _REFUSED_BEFORE_TASK:
            async with transaction() as db:
                await production_muse.mark(db, task_id, 'FAILED', error_code='GATEWAY_REJECTED',
                                           error_message=str(exc), sent=False)
            raise MuseTaskError(str(exc), 'GATEWAY_REJECTED') from None
        # 5xx or malformed answer: a task may exist; replay with the same key.
        async with transaction() as db:
            await production_muse.mark(db, task_id, 'PENDING', error_code='GATEWAY_ERROR',
                                       error_message=str(exc))
        return await production_muse.get_by_attempt(row['attempt_id']), False
    except MuseGatewayConfigError as exc:
        async with transaction() as db:
            await production_muse.mark(db, task_id, 'FAILED', error_code='GATEWAY_NOT_CONFIGURED',
                                       error_message=str(exc), sent=False)
        raise MuseTaskError(str(exc), 'GATEWAY_NOT_CONFIGURED') from None
    except MuseTaskError as exc:
        async with transaction() as db:
            await production_muse.mark(db, task_id, 'FAILED', error_code=exc.code,
                                       error_message=str(exc), sent=False)
        raise
    async with transaction() as db:
        await production_muse.attach_gateway_task(db, task_id, payload['id'], payload.get('status') or 'queued')
    return await production_muse.get_by_attempt(row['attempt_id']), True


async def poll_attempt(attempt_id, client=None):
    """One gateway poll for the attempt. Offline leaves the row untouched
    (gateway_reachable=False). Terminal rows are returned as-is."""
    row = await production_muse.get_by_attempt(attempt_id)
    if not row:
        raise MuseTaskError('Không có task Muse cho attempt này.', 'MUSE_ATTEMPT_UNKNOWN', 404)
    if row['status'] in ('COMPLETED', 'FAILED', 'UNKNOWN'):
        return {**row, 'gateway_reachable': None}
    try:
        client = client or gateway_client()
    except MuseGatewayConfigError:
        return {**row, 'gateway_reachable': False}
    if row['status'] == 'PENDING' and not row['gateway_task_id']:
        try:
            fresh, _submitted = await send_reserved_task(row, client)
        except MuseTaskError:
            fresh = await production_muse.get_by_attempt(attempt_id)
        return {**fresh, 'gateway_reachable': fresh['status'] != 'PENDING'}
    try:
        detail = await client.task(row['gateway_task_id'])
    except MuseGatewayOffline:
        return {**row, 'gateway_reachable': False}
    except MuseGatewayRejected as exc:
        if exc.status == 404:
            # The gateway lost the task: Muse may still have produced the video.
            async with transaction() as db:
                await production_muse.mark(db, row['id'], 'UNKNOWN', gateway_status='missing',
                                           error_code='GATEWAY_TASK_MISSING', error_message=str(exc))
            return {**await production_muse.get_by_attempt(attempt_id), 'gateway_reachable': True}
        return {**row, 'gateway_reachable': False}
    status = str(detail.get('status') or '').lower()
    sent = detail.get('sent')
    if status == 'completed':
        return {**await _ingest(row, client, detail), 'gateway_reachable': True}
    if status == 'failed':
        code = detail.get('error_code') or 'GATEWAY_FAILED_UNCLASSIFIED'
        err_msg = str(detail.get('error') or '')[:500]
        sched = bool(sent) and (
            bool(detail.get('scheduled_task'))
            or production_muse.detect_scheduled_task_text(err_msg)
        )
        async with transaction() as db:
            current = await _one(db, 'SELECT status FROM production_muse_task WHERE id=?', (row['id'],))
            if current and current['status'] == 'SUBMITTED':
                if code in ('LIMIT_REACHED', 'WEEKLY_VIDEO_LIMIT'):
                    await production_muse.record_video_limit(
                        db, row, detail.get('video_limit_reset_at'), code=code)
                await production_muse.mark(
                    db, row['id'], classify_failure(code, scheduled_task=sched),
                    gateway_status=status, error_code=code, error_message=err_msg,
                    sent=sent, scheduled_task=sched)
        return {**await production_muse.get_by_attempt(attempt_id), 'gateway_reachable': True}
    async with transaction() as db:
        current = await _one(db, 'SELECT status FROM production_muse_task WHERE id=?', (row['id'],))
        if current and current['status'] == 'SUBMITTED':
            await production_muse.mark(db, row['id'], 'SUBMITTED', gateway_status=status or None,
                                       sent=True if sent else None)
    return {**await production_muse.get_by_attempt(attempt_id), 'gateway_reachable': True}


async def _ingest(row, client, detail):
    """Download the produced file, verify it is a decodable MP4 and record it.

    Muse already produced (and charged for) a video here, so a download that
    cannot be completed is UNKNOWN, never a silent retry trigger."""
    result = detail.get('result') if isinstance(detail.get('result'), dict) else {}
    filename = result.get('filename')
    try:
        payload, _content_type = await client.media(filename)
    except MuseGatewayOffline:
        return await production_muse.get_by_attempt(row['attempt_id'])  # retry on next poll
    except MuseGatewayRejected as exc:
        async with transaction() as db:
            await production_muse.mark(db, row['id'], 'UNKNOWN', gateway_status='completed',
                                       error_code='MUSE_DOWNLOAD_MISSING', error_message=str(exc), sent=True)
        return await production_muse.get_by_attempt(row['attempt_id'])
    try:
        if not payload or len(payload) <= 1024:
            raise MuseTaskError('Tệp video tải về rỗng hoặc quá nhỏ.', 'MUSE_DOWNLOAD_EMPTY')
        if payload[4:8] != b'ftyp':
            raise MuseTaskError('Tệp tải về không phải video MP4.', 'MUSE_DOWNLOAD_NOT_MP4')
        target = _staging_path('clip', row['attempt_id'], '.mp4')
        temp = target.with_suffix('.part.mp4')
        temp.write_bytes(payload)
        shutil.move(temp, target)
        probe = await production_assets.blocking(production_assets.probe, target)
        if probe['duration'] < MUSE_MIN_DURATION_SEC:
            raise MuseTaskError(f"Video Muse chỉ dài {probe['duration']:.2f}s.", 'MUSE_DURATION_TOO_SHORT')
        async with transaction() as db:
            await production_muse.save_result(
                db, row['id'], output_path=str(target), sha256=probe['sha256'],
                size_bytes=probe['size_bytes'], probed_duration=probe['duration'],
                probed_width=probe['width'], probed_height=probe['height'])
            await production_muse.clear_video_limits(db, row['account_id'])
    except (MuseTaskError, production_assets.OutputError) as exc:
        # A video was produced but is unusable: terminal, and the file is kept for inspection.
        async with transaction() as db:
            await production_muse.mark(db, row['id'], 'FAILED', gateway_status='completed',
                                       error_code=getattr(exc, 'code', 'MUSE_OUTPUT_INVALID'),
                                       error_message=str(exc), sent=True)
    return await production_muse.get_by_attempt(row['attempt_id'])
