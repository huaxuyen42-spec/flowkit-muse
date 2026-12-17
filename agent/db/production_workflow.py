"""Transactional production state transitions; generation stays in FlowKit's queue."""
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4, uuid5

from agent.config import PRODUCTION_STALL_THRESHOLD, PRODUCTION_VERIFY_TIMEOUT, USE_BATCH_RPC
from agent.db import crud, schema
from agent.db.production import _one, _rows, _get_job, _insert_asset, image_scene_id, waiting_video_prompts, ProductionValidationError
from agent.db.production_management import cleanup_pending, assert_not_cleaning

logger = logging.getLogger(__name__)

#: Bounded hold for a reference upload whose outcome stayed unclear. Separate
#: from PRODUCTION_VERIFY_TIMEOUT on purpose: video verification keeps its own
#: budget; uploads answer within minutes or never.
UPLOAD_VERIFY_TIMEOUT = 180
#: Hard cap of upload attempts for one reference in a recovery chain (the first
#: attempt included). Never retried in parallel; when exhausted the job stops
#: with an operator-visible error instead of looping forever.
UPLOAD_MAX_ATTEMPTS = 5
from agent.materials import get_material
from agent.models.production import ProductionAssetCreate
from agent.worker._parsing import _is_uuid

UNKNOWN = "Outcome unclear; verify the existing operation before retrying."
WAITING = "Waiting for the Flow extension/session. Progress is saved."
VERIFYING = "Verifying the existing Flow operation result; no new generation will be submitted."
HOLD = "PRODUCTION_OUTCOME_UNKNOWN"
POLL_WAIT = "PRODUCTION_POLL_WAIT"
CONNECTION_WAIT = "PRODUCTION_CONNECTION_WAIT"
#: Google's named quota rejection. Only this exact application code (message or
#: evidence) is definitive; a bare RESOURCE_EXHAUSTED/rpc_error_code 8 is not.
QUOTA_CODE = "PUBLIC_ERROR_USER_QUOTA_REACHED"
QUOTA_REJECTED = "PRODUCTION_QUOTA_REJECTED"


def rejected_before_send(result):
    """These extension errors occur before fetch; an unacknowledged fetch is never retried."""
    message = str(result.get("error") or "").lower()
    return any(code in message for code in (
        "no_flow_tab", "no_at_token", "flow_tab_discarded", "captcha_failed", "flow_target_tab_mismatch"))


def tab_identity_lost(result):
    """The bound tab is gone rather than merely busy: waiting cannot recover it.

    Staying PENDING forever would keep the batch in SWITCHING, where the
    operator has no way to re-select a tab, so this outcome is settled as a
    failure the operator resolves by re-binding a tab (or retrying the upload).
    """
    message = str(result.get("error") or "").lower()
    return any(code in message for code in ("no_flow_tab", "flow_tab_discarded"))

ACTIVE = ('PREPARING', 'GENERATING_IMAGE', 'GENERATING_CLIPS', 'WAITING_CONNECTION', 'FAILED', 'FINALIZING')

#: Production's own execution allowlist; never derived from /api/models.
#: Low Priority is accepted only when stored explicitly, never as the default.
DEFAULT_VIDEO_MODEL = 'veo_3_1_i2v_lite'
PRODUCTION_VIDEO_MODELS = frozenset({
    'veo_3_1_i2v_lite', 'veo_3_1_i2v_s_fast_ultra', 'abra_i2v_8s',
    'veo_3_1_i2v_lite_low_priority',
    'macaron_cookie_r2v_10s', 'veo_3_1_r2v_lite_low_priority',
})
from agent.services.flow_batch import INGREDIENTS_MODELS  # noqa: E402  (dependency-free constants)
UNRECORDED_MODEL = ('This job started before its video model was recorded. '
                    'Duplicate it to choose a model before generating new clips.')

#: Google answered the submit itself with this rejection: a known outcome that
#: needs user action (re-sign-in; see the README runbook), never an auto-retry.
UNUSUAL_ACTIVITY = 'PUBLIC_ERROR_UNUSUAL_ACTIVITY'


def unusual_activity_error(req_type):
    kind = 'image' if req_type == 'GENERATE_IMAGE' else 'video'
    return f'{UNUSUAL_ACTIVITY}: Google Flow rejected the {kind} request because unusual activity was detected.'


def _rejection(error):
    return error if (error or '').startswith((UNUSUAL_ACTIVITY, OPERATOR_DISCARD)) else None


def unsupported_model_error(key):
    return f'Video model {key!r} is not supported for production. Duplicate the job and choose a supported model.'


async def _execution_video_model(db, job):
    """Return (key, error) for a NEW clip submission; freeze the key durably.

    A NULL key is snapshotted to the default only before the job's first clip
    attempt, in the caller's transaction, so it is durable before any worker
    can submit. NULL with earlier clip attempts cannot be proven: fail closed.
    """
    key = job.get('video_model_key')
    if key in INGREDIENTS_MODELS:
        if (job.get('review_mode') != 'PHASED' or job.get('video_engine') != 'FLOW'
                or job.get('orientation') != 'VERTICAL' or not job.get('flow_target')
                or not _is_uuid(job.get('ingredient_media_id') or '')):
            return None, 'Ingredients 10s requires PHASED, portrait, explicit target and frozen Tab-2 image.'
    if key is not None:
        return (key, None) if key in PRODUCTION_VIDEO_MODELS else (None, unsupported_model_error(key))
    if any(a['stage'] == 'GENERATING_CLIPS' for a in job['attempts']):
        return None, UNRECORDED_MODEL
    await _update(db, 'production_job', job['id'], video_model_key=DEFAULT_VIDEO_MODEL)
    job['video_model_key'] = DEFAULT_VIDEO_MODEL
    return DEFAULT_VIDEO_MODEL, None


async def video_model_for_request(rid):
    """The frozen model of the production job owning ``rid`` (None: legacy/unrecorded)."""
    async with schema._db_lock:
        row = await _one(await schema.get_db(), '''SELECT coalesce(r.video_model_key,j.video_model_key) AS video_model_key FROM production_attempt a
            JOIN request r ON r.id=a.request_id
            JOIN production_job j ON j.id=a.job_id WHERE a.request_id=?''', (rid,))
    return row['video_model_key'] if row else None


async def image_config_for_request(rid):
    """Per-attempt Flow image config (model, thinking, resolution) for request `rid`.

    Reads all three fields from the most specific layer that sets `image_model`
    (request -> attempt -> job) so a per-image regenerate override to a model
    without thinking/2K never inherits stale thinking/2K from the job."""
    async with schema._db_lock:
        row = await _one(
            await schema.get_db(),
            '''SELECT r.image_model AS r_m, r.image_thinking AS r_t, r.image_resolution AS r_r,
                      a.image_model AS a_m, a.image_thinking AS a_t, a.image_resolution AS a_r,
                      j.image_model AS j_m, j.image_thinking AS j_t, j.image_resolution AS j_r
               FROM request r
               LEFT JOIN production_attempt a ON a.request_id=r.id
               LEFT JOIN production_job j ON j.id=a.job_id
               WHERE r.id=?''',
            (rid,),
        )
    if not row:
        return None, None, None
    for prefix in ('r', 'a', 'j'):
        if row.get(f'{prefix}_m'):
            return row[f'{prefix}_m'], row[f'{prefix}_t'], row[f'{prefix}_r']
    return None, None, None


async def migrate(db):
    """Add dispatch evidence and active-attempt constraints without replacing tables."""
    for table, column in (
        ('production_job', 'ingredient_media_id'),
        ('request', 'video_model_key'),
        ('request', 'image_model'),
        ('request', 'image_thinking'),
        ('request', 'image_resolution'),
    ):
        existing = {r[1] for r in await (await db.execute(f'PRAGMA table_info({table})')).fetchall()}
        if column not in existing:
            await db.execute(f'ALTER TABLE {table} ADD COLUMN {column} TEXT')
    columns = {r[1] for r in await (await db.execute('PRAGMA table_info(production_attempt)')).fetchall()}
    if 'dispatched_at' not in columns:
        await db.execute('ALTER TABLE production_attempt ADD COLUMN dispatched_at TEXT')
    if 'independent_generation' not in columns:
        await db.execute('ALTER TABLE production_attempt ADD COLUMN independent_generation INTEGER NOT NULL DEFAULT 0')
    if 'auto_retry' not in columns:
        await db.execute('ALTER TABLE production_attempt ADD COLUMN auto_retry INTEGER NOT NULL DEFAULT 0')
    for name in ('unknown_since', 'retry_of_attempt_id', 'submitted_at', 'retry_sent_at', 'abandoned_at', 'abandon_reason',
                 'video_media_seen_id', 'image_model', 'image_thinking', 'image_resolution'):
        if name not in columns:
            await db.execute(f'ALTER TABLE production_attempt ADD COLUMN {name} TEXT')
    for name, definition in (('abandon_after_seconds', 'INTEGER'),
                             ('historical_result', 'INTEGER NOT NULL DEFAULT 0')):
        if name not in columns:
            await db.execute(f'ALTER TABLE production_attempt ADD COLUMN {name} {definition}')
    if 'flow_target' not in columns:
        # Per-attempt target snapshot: a batch retarget must never re-route an
        # already-created attempt/request to the new project.
        await db.execute('ALTER TABLE production_attempt ADD COLUMN flow_target TEXT')
    await db.executescript("""
        DROP INDEX IF EXISTS production_active_generation;
        CREATE UNIQUE INDEX IF NOT EXISTS production_active_generation
        ON production_attempt(job_id, stage, coalesce(clip_id,''))
        WHERE request_id IS NOT NULL AND status IN ('PENDING','PROCESSING')
          AND stalled_at IS NULL AND superseded_by_attempt_id IS NULL AND independent_generation=0;
        CREATE UNIQUE INDEX IF NOT EXISTS production_active_upload
        ON production_attempt(job_id, asset_id)
        WHERE stage='PREPARING' AND asset_id IS NOT NULL AND status IN ('PENDING','PROCESSING');
        CREATE UNIQUE INDEX IF NOT EXISTS production_attempt_request
        ON production_attempt(request_id) WHERE request_id IS NOT NULL;
    """)
    await db.commit()


@asynccontextmanager
async def transaction():
    async with schema._db_lock:
        db = await schema.get_db()
        try:
            await db.execute('BEGIN IMMEDIATE')
            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def _update(db, table, row_id, **values):
    # Private helper: identifiers are literals at call sites, values are bound.
    assert table in {'production_job', 'production_clip', 'production_asset', 'production_attempt', 'scene', 'request'}
    if table == 'request' and (values.get('error_message') or '').startswith((HOLD, POLL_WAIT, VERIFYING, UNKNOWN)):
        # First uncertainty, not dispatch age or subsequent poll timestamps.
        await db.execute('''UPDATE production_attempt SET unknown_since=coalesce(unknown_since,
            (SELECT verification_started_at FROM request WHERE id=?),?)
            WHERE request_id=? AND stage='GENERATING_CLIPS' AND job_id IN
            (SELECT id FROM production_job WHERE review_mode='PHASED')''', (row_id, crud._now(), row_id))
    values['updated_at'] = crud._now()
    await db.execute(f"UPDATE {table} SET {', '.join(k+'=?' for k in values)} WHERE id=?", (*values.values(), row_id))


async def _state(db, job_id, status, stage=None, error=None):
    values = dict(status=status, error=error)
    if stage:
        values['current_stage'] = stage
    await _update(db, 'production_job', job_id, **values)


async def run_job(job_id, target="FINAL", *, source_batch_id=None):
    """Monotonically raise the durable target, then safely resume existing work."""
    rank = {"IMAGE": 1, "CLIPS": 2, "FINAL": 3}
    async with transaction() as db:
        if source_batch_id and not await _one(db, 'SELECT 1 FROM production_batch_item WHERE batch_id=? AND job_id=?', (source_batch_id,job_id)):
            return None
        job = await _one(db, 'SELECT * FROM production_job WHERE id=?', (job_id,))
        if not job:
            return None
        await assert_not_cleaning(db, job_id)
        muse_image_batch = await _one(db, '''SELECT b.image_engine FROM production_input_batch_item i
            JOIN production_input_batch b ON b.id=i.input_batch_id WHERE i.job_id=?''', (job_id,))
        if muse_image_batch and muse_image_batch['image_engine'] == 'MUSE':
            if job['status'] == 'DRAFT' and job['current_stage'] == 'DRAFT':
                from agent.services.muse_image import enabled
                if not enabled():
                    raise ProductionValidationError('Gateway ảnh Muse DEV chưa bật.')
                await _update(db, 'production_job', job_id, execution_target='IMAGE',
                              status='GENERATING_IMAGE', current_stage='GENERATING_IMAGE')
            return await _get_job(db, job_id)
        target = target if target in rank else "FINAL"
        if job.get('review_mode') in ('PHASED', 'HYBRID') or job.get('video_engine') in ('GOOGLE_VIDS', 'MUSE'):
            # execution_target defaults to FINAL as *configuration* for a pristine draft; that is
            # not evidence the job crossed the image boundary. Only block a job that has genuinely
            # advanced, otherwise the first PHASED whole-batch IMAGE run would no-op and the
            # coordinator would record dispatched_at without ever activating the job.
            # Hybrid/Vids jobs share the image-first rule, and no Run All pass may ever
            # cross their image boundary while the Vids adapter is absent (Task 01).
            advanced = not (job['status'] == 'DRAFT' and job['current_stage'] == 'DRAFT'
                            and not job.get('boundary_state'))
            if advanced and job['execution_target'] in ('CLIPS', 'FINAL'):
                return await _get_job(db, job_id)
            # Only the phased continue action may cross the image boundary.
            target = "IMAGE"
        if target == 'IMAGE' and job['boundary_state'] == 'IMAGE_READY' and await _one(db,
                "SELECT 1 FROM production_attempt WHERE job_id=? AND image_engine='MANUAL' AND status='COMPLETED'",
                (job_id,)):
            return await _get_job(db, job_id)
        pristine = job['status'] == 'DRAFT' and job['current_stage'] == 'DRAFT' and not job.get('boundary_state')
        if pristine or rank[target] > rank[job['execution_target']]:
            await _update(db, 'production_job', job_id, execution_target=target, boundary_state=None)
            job['execution_target'] = target
        if job['status'] == 'DRAFT' or job.get('boundary_state'):
            await _state(db, job_id, 'PREPARING', 'PREPARING')
            await _update(db, 'production_job', job_id, boundary_state=None)
        elif (await _get_job(db, job_id))['can_retry_reference']:
            # No upload/generation was sent. Preserve failed history and prepare a new upload attempt.
            saved = await _get_job(db, job_id)
            latest = {a['asset_id']: a for a in saved['attempts']}
            for asset_id in latest:
                await _new_attempt(db, job_id, 'PREPARING', asset_id=asset_id)
                await _update(db, 'production_asset', asset_id, status='PENDING')
            await _state(db, job_id, 'PREPARING', 'PREPARING')
        elif job['status'] == 'FAILED' and job['current_stage'] == 'FINALIZING':
            # Retry only local output work; never reset generation attempts.
            await _state(db, job_id, 'FINALIZING', 'FINALIZING')
        return await _get_job(db, job_id)


async def hold_for_binding(job_id, message):
    """Fail closed when no verified Flow target exists; dispatch never guesses.

    The job stays WAITING_CONNECTION (a runnable state) so the next tick retries
    the tab discovery and resumes by itself once the operator's tab is correct.
    A FAILED job keeps its recorded failure: a missing tab must not rewrite it.
    """
    async with transaction() as db:
        job = await _one(db, 'SELECT status, error FROM production_job WHERE id=?', (job_id,))
        if not job or job['status'] in ('DRAFT', 'FINALIZING', 'COMPLETED', 'FAILED'):
            return False
        if job['status'] == 'WAITING_CONNECTION' and job['error'] == message:
            return False
        await _state(db, job_id, 'WAITING_CONNECTION', error=message)
        return True


async def runnable_ids():
    async with schema._db_lock:
        rows = await _rows(await schema.get_db(),
            f"SELECT id FROM production_job WHERE status IN ({','.join('?' for _ in ACTIVE)}) ORDER BY created_at, rowid", ACTIVE)
        return [r['id'] for r in rows]


_UNSET = object()


def _snapshot_target(value):
    if value is _UNSET:
        return None
    from agent.services.flow_target import target_json
    return target_json(value)


async def _new_attempt(db, job_id, stage, *, clip_id=None, asset_id=None, request_id=None,
                       output_asset_id=None, dispatched=False, independent=False, auto=False,
                       flow_target=_UNSET):
    n = await _one(db, 'SELECT coalesce(max(attempt_number),0)+1 n FROM production_attempt WHERE job_id=? AND stage=? AND clip_id IS ? AND asset_id IS ?',
                   (job_id, stage, clip_id, asset_id))
    aid = str(uuid4())
    await db.execute('''INSERT INTO production_attempt
        (id,job_id,stage,clip_id,asset_id,request_id,output_asset_id,attempt_number,status,dispatched_at,independent_generation,auto_retry,flow_target)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (aid,job_id,stage,clip_id,asset_id,request_id,output_asset_id,n['n'],
         'PROCESSING' if dispatched else 'PENDING',crud._now() if dispatched else None,int(independent),int(auto),
         _snapshot_target(flow_target)))
    return aid


async def _queue(db, job, clip, stage, *, independent=False, edit_prompt=None, auto=False,
                 target=_UNSET):
    image = stage == 'GENERATING_IMAGE'
    if not image and waiting_video_prompts(job):
        raise ProductionValidationError('Chờ nhập JSON video')
    if not image and clip.get('prompt_manifest_id') and edit_prompt is None:
        edit_prompt = clip['prompt']
    source_media_id = None
    source_ref_media_id = None
    if not image and job.get('video_model_key') in INGREDIENTS_MODELS:
        _, error = await _execution_video_model(db, job)
        if error:
            raise ProductionValidationError(error)
        from agent.db import production_retarget
        source = next((a for a in job['assets'] if a['id'] == job.get('approved_image_asset_id')), None)
        media = await production_retarget.target_media(db, job, source)
        if not media or media[0] != job['ingredient_media_id']:
            raise ProductionValidationError('Frozen Tab-2 ingredient does not match the approved target media.')
        source_media_id = job['ingredient_media_id']
        # Per-batch switch, read at dispatch so a change after continue-clips still
        # applies. Jobs outside an input batch keep the 1-ingredient payload.
        flag = await (await db.execute('''SELECT b.include_ref_video FROM production_input_batch_item i
            JOIN production_input_batch b ON b.id=i.input_batch_id WHERE i.job_id=?''', (job['id'],))).fetchone()
        if flag and flag[0]:
            # Second ingredient: the original product photo, resolved on the current
            # target per dispatch so a retarget never reuses the old project's id.
            # Only REF_A is the product photo; a preset KOL reference must never be
            # sent as one, so the role decides and position 1 is just the tiebreak.
            reference = next((a for a in sorted(job.get('references') or [], key=lambda a: a['position'])
                              if a.get('reference_role') == 'REF_A'), None)
            ref_media = await production_retarget.target_media(db, job, reference)
            if not ref_media or not _is_uuid(ref_media[0]):
                raise ProductionValidationError('Ảnh sản phẩm gốc chưa có media trên Flow target hiện tại.')
            if ref_media[0] == source_media_id:
                raise ProductionValidationError('Ảnh sản phẩm gốc trùng ảnh 1; tắt gửi kèm ảnh gốc hoặc chọn ảnh khác.')
            source_ref_media_id = ref_media[0]
    rid = await crud.insert_request(db, 'GENERATE_IMAGE' if image else 'GENERATE_VIDEO',
        orientation=job['orientation'], scene_id=clip['flowkit_scene_id'],
        project_id=job['flowkit_project_id'], video_id=job['flowkit_video_id'],
        edit_prompt=None if image else edit_prompt, source_media_id=source_media_id,
        source_ref_media_id=source_ref_media_id)
    if source_media_id is not None:
        await db.execute('UPDATE request SET video_model_key=? WHERE id=?', (job.get('video_model_key'), rid))
    if image and job.get('image_model'):
        await db.execute(
            'UPDATE request SET image_model=?,image_thinking=?,image_resolution=? WHERE id=?',
            (job.get('image_model'), job.get('image_thinking'), job.get('image_resolution'), rid),
        )
    asset_id = await _insert_asset(db, job['id'], ProductionAssetCreate(
        kind='GENERATED_IMAGE' if image else 'CLIP', clip_id=None if image else clip['id']))
    target = job.get('flow_target') if target is _UNSET else target
    aid = await _new_attempt(db, job['id'], stage, clip_id=None if image else clip['id'], request_id=rid,
                             output_asset_id=asset_id, independent=independent, auto=auto,
                             flow_target=target)
    if image and job.get('image_model'):
        await db.execute(
            'UPDATE production_attempt SET image_model=?,image_thinking=?,image_resolution=? WHERE id=?',
            (job.get('image_model'), job.get('image_thinking'), job.get('image_resolution'), aid),
        )
    if image:
        await _update(db, 'production_job', job['id'], generated_image_asset_id=asset_id)
    else:
        # Candidates are not canonical until a successful result atomically wins.
        await _update(db, 'production_clip', clip['id'], current_request_id=rid, status='PENDING', error=None)


def _age_seconds(value, now=None):
    if not value:
        return 0
    now = now or datetime.now(timezone.utc)
    return (now - datetime.fromisoformat(value.replace('Z', '+00:00'))).total_seconds()


def _operation_age_anchor(attempt, req):
    """Return the oldest durable evidence for an already-created remote operation.

    Claim/recovery code may legitimately rewrite dispatch fields.  Once an external
    operation id exists, creation time is the stable lower bound and prevents those
    housekeeping writes from making an old operation look young again.
    """
    values = [attempt.get('operation_started_at'), attempt.get('dispatched_at'),
              attempt.get('created_at'), req.get('created_at')]
    return min((value for value in values if value), default=None)


async def _mark_stalled(db, attempt, req, threshold=PRODUCTION_STALL_THRESHOLD):
    eligible = (
        attempt['stage'] == 'GENERATING_CLIPS' and req['type'] == 'GENERATE_VIDEO'
        and req.get('request_id') and req['status'] in ('PENDING', 'PROCESSING')
        and not req.get('media_id') and not req.get('output_url')
        and not attempt.get('canonical_at') and not attempt.get('superseded_by_attempt_id')
    )
    started = _operation_age_anchor(attempt, req)
    if eligible and started and _age_seconds(started) >= threshold:
        if not attempt.get('stalled_at'):
            await _update(db, 'production_attempt', attempt['id'], stalled_at=crud._now(),
                          stall_reason='Remote clip operation exceeded the configured processing threshold.')
        return True
    return bool(attempt.get('stalled_at'))


async def _consume(db, job, stall_threshold=PRODUCTION_STALL_THRESHOLD):
    """Consume all persisted worker results; late candidates remain auditable.

    Uncertainty is classified so the job state can distinguish a genuinely
    unknowable outcome (HOLD: fail-closed, operator verification required) from
    a known remote operation that is still being verified (VERIFY: polling that
    exact operation continues; never a resubmission) and from a pre-send
    connection wait (CONNECTION).
    """
    hold = False
    verify = False
    connection = False
    failed = False
    for attempt in job['attempts']:
        if attempt['stage'] not in ('GENERATING_IMAGE', 'GENERATING_CLIPS'):
            continue
        if attempt.get('image_engine') == 'MANUAL':
            continue  # A local upload has no Flow request to consume.
        if (job.get('review_mode') == 'PHASED' and job['execution_target'] == 'CLIPS'
                and job.get('approved_image_asset_id') and attempt['stage'] == 'GENERATING_IMAGE'):
            # Continue froze a valid image after checking every image request was terminal.
            # Historical failed/newer image versions must not replace it or fail the clip phase.
            continue
        req = await _one(db, 'SELECT * FROM request WHERE id=?', (attempt['request_id'],))
        if attempt.get('historical_result'):
            continue  # Saved for explicit selection; never promote via reconciliation.
        if attempt['stage'] == 'GENERATING_IMAGE' and attempt.get('superseded_by_attempt_id'):
            # A confirmed manual replacement owns the image; late evidence stays historical.
            continue
        if job.get('review_mode') == 'PHASED' and attempt.get('clip_id'):
            slot = next((c for c in job['clips'] if c['id'] == attempt['clip_id']), None)
            if slot and slot['current_request_id'] != attempt['request_id']:
                # Recover request-local results after a crash between request and
                # asset persistence, without replacing the current selection.
                if req and attempt.get('independent_generation'):
                    if req['status'] == 'COMPLETED' and _is_uuid(req.get('media_id') or '') and req.get('output_url'):
                        await _update(db, 'production_asset', attempt['output_asset_id'], status='COMPLETED',
                                      flow_media_id=req['media_id'], remote_url=req['output_url'])
                        await _update(db, 'production_attempt', attempt['id'], status='COMPLETED',
                                      external_operation_id=req.get('request_id'), error=None)
                    elif req['status'] == 'FAILED':
                        await _update(db, 'production_attempt', attempt['id'], status='FAILED', error=req.get('error_message'))
                continue
        if not req:
            hold = True
            continue
        if req.get('error_message', '') and req['error_message'].startswith(HOLD):
            hold = True
            await _update(db, 'production_attempt', attempt['id'], error=UNKNOWN)
            continue
        fields = dict(status=req['status'], external_operation_id=req['request_id'], error=None)
        clip_id = attempt['clip_id']
        if req['status'] == 'COMPLETED':
            if not _is_uuid(req.get('media_id') or '') or not req.get('output_url'):
                hold = True
                await _update(db, 'production_attempt', attempt['id'], error='Completed request is missing valid media metadata; verification required.')
                continue
            asset_id = attempt['output_asset_id']
            if not asset_id:
                hold = True
                continue
            await _update(db, 'production_asset', asset_id, status='COMPLETED', flow_media_id=req['media_id'], remote_url=req['output_url'])
            if clip_id:
                clip = await _one(db, 'SELECT * FROM production_clip WHERE id=?', (clip_id,))
                winner = await _one(db, '''SELECT id, output_asset_id FROM production_attempt
                    WHERE clip_id=? AND canonical_at IS NOT NULL''', (clip_id,))
                now = crud._now()
                if job.get('review_mode') == 'PHASED' or not winner or winner['output_asset_id'] == asset_id:
                    if job.get('review_mode') == 'PHASED':
                        await db.execute('UPDATE production_attempt SET canonical_at=NULL WHERE clip_id=? AND id<>?', (clip_id, attempt['id']))
                    await _update(db, 'production_clip', clip_id, status='COMPLETED', error=None, output_asset_id=asset_id)
                    fields['canonical_at'] = attempt.get('canonical_at') or now
                else:
                    fields['superseded_by_attempt_id'] = winner['id']
            else:
                await _update(db, 'production_job', job['id'], generated_image_asset_id=asset_id)
        elif req['status'] == 'FAILED':
            fields['error'] = (_rejection(req.get('error_message'))
                               or 'Flow generation failed. Review this attempt before a targeted retry.')
            clip = await _one(db, 'SELECT * FROM production_clip WHERE id=?', (clip_id,)) if clip_id else None
            if not clip or not clip.get('output_asset_id'):
                failed = True
                if clip_id:
                    await _update(db, 'production_clip', clip_id, status='FAILED', error=fields['error'])
            if attempt['output_asset_id']:
                await _update(db, 'production_asset', attempt['output_asset_id'], status='FAILED')
        else:
            if await _mark_stalled(db, attempt, req, stall_threshold):
                fields['error'] = attempt.get('stall_reason') or 'Remote clip operation is stalled; explicit retry is available while polling continues.'
                if req.get('request_id'):
                    # The persisted remote operation id is durable evidence: polling
                    # that exact operation resumes after restart/reconnect and never
                    # resubmits, so this is verification, not a connection problem.
                    verify = True
            if req.get('error_message', '') and req['error_message'].startswith((POLL_WAIT, CONNECTION_WAIT)):
                fields['error'] = WAITING if req['error_message'].startswith(CONNECTION_WAIT) else 'Waiting to verify the existing video operation; no new render will be submitted.'
                if req['error_message'].startswith(CONNECTION_WAIT):
                    connection = True
                else:
                    verify = True
            clip = await _one(db, 'SELECT * FROM production_clip WHERE id=?', (clip_id,)) if clip_id else None
            if clip_id and not clip.get('output_asset_id'):
                await _update(db, 'production_clip', clip_id, status=req['status'], error=fields['error'])
            if attempt['output_asset_id']:
                await _update(db, 'production_asset', attempt['output_asset_id'], status=req['status'])
        await _update(db, 'production_attempt', attempt['id'], **fields)
    uncertain = hold or verify or connection
    kind = 'HOLD' if hold else 'VERIFY' if verify else 'CONNECTION' if connection else None
    return uncertain, failed, kind


async def _mapping(db, job, effective_prompts):
    """Create one dedicated video and N ROOT scenes in one transaction."""
    vid = job['flowkit_video_id']
    if not vid:
        if job['attempts']:
            return False
        vid = str(uuid5(UUID(job['id']), 'video'))
        await db.execute('INSERT INTO video (id,project_id,title,orientation) VALUES (?,?,?,?)',
                         (vid, job['flowkit_project_id'], job['name'], job['orientation']))
        await _update(db, 'production_job', job['id'], flowkit_video_id=vid)
        job['flowkit_video_id'] = vid
    material = get_material(job['material']) or await _one(db, 'SELECT * FROM material WHERE id=?', (job['material'],))
    if not material:
        return False
    prefix = material.get('scene_prefix') or ''
    image_prompt = job['image_prompt']
    if prefix and not image_prompt.startswith(prefix):
        image_prompt = f'{prefix} {image_prompt}'
    if job.get('video_prompt_mode') == 'JSON':
        sid = job.get('image_scene_id') or str(uuid5(UUID(job['id']), 'image-scene'))
        if not job.get('image_scene_id'):
            await db.execute('''INSERT INTO scene (id,video_id,display_order,prompt,image_prompt,chain_type,source)
                VALUES (?,?,1,?,?,'ROOT','root')''', (sid, vid, job['image_prompt'], image_prompt))
            await _update(db, 'production_job', job['id'], image_scene_id=sid)
            job['image_scene_id'] = sid
        scene = await _one(db, 'SELECT * FROM scene WHERE id=?', (sid,))
        if not scene or scene['video_id'] != vid or scene['parent_scene_id'] or scene['chain_type'] != 'ROOT':
            return False
    for clip in job['clips']:
        sid = clip['flowkit_scene_id']
        if not sid:
            if clip['current_request_id'] or job['attempts']:
                return False
            sid = str(uuid5(UUID(job['id']), clip['id']))
            await db.execute('''INSERT INTO scene (id,video_id,display_order,prompt,image_prompt,video_prompt,chain_type,source)
                VALUES (?,?,?,?,?,?,'ROOT','root')''',
                (sid, vid, clip['position'], job['image_prompt'], image_prompt, clip['prompt']))
            await _update(db, 'production_clip', clip['id'], flowkit_scene_id=sid, effective_prompt=effective_prompts[clip['id']])
            clip['flowkit_scene_id'] = sid
        scene = await _one(db, 'SELECT * FROM scene WHERE id=?', (sid,))
        if not scene or scene['video_id'] != vid or scene['parent_scene_id'] or scene['chain_type'] != 'ROOT':
            return False
        if scene['horizontal_end_scene_media_id'] or scene['vertical_end_scene_media_id']:
            return False
    return True


SHARED_KOL_WAIT = ('Waiting for the shared KOL upload of this batch to resolve; '
                   'no duplicate upload is sent.')


def _share_scope(flowkit_project_id, flow_target):
    from agent.services.flow_target import target_value
    target = target_value(flow_target) or {}
    return flowkit_project_id, target.get('project_id'), target.get('account_path')


async def _shared_kol(db, job, ref):
    """Reuse ONE upload of an input batch's KOL across that batch's jobs.

    Returns ('READY', sibling_asset) when another job of the same input batch
    already holds verified media for the same KOL (same source asset and bytes)
    on the same Flow project/account; ('WAIT', None) while such a sibling's own
    upload is still unresolved, so no duplicate is sent; else (None, None) and
    this job uploads it. Retargeted siblings are never borrowed from.
    """
    metadata = ref.get('metadata') or {}
    source = metadata.get('input_asset_id')
    if ref.get('reference_role') != 'KOL' or not source:
        return None, None
    rows = await _rows(db, '''SELECT a.*, j.flowkit_project_id AS job_project, j.flow_target AS job_target,
            j.status AS job_status, j.archived_at AS job_archived
        FROM production_asset a
        JOIN production_job j ON j.id=a.job_id
        JOIN production_input_batch_item other ON other.job_id=a.job_id
        JOIN production_input_batch_item mine ON mine.job_id=? AND mine.input_batch_id=other.input_batch_id
        WHERE a.kind='REFERENCE' AND a.reference_role='KOL' AND a.job_id<>?
          AND json_extract(a.metadata,'$.input_asset_id')=?
          AND NOT EXISTS (SELECT 1 FROM production_retarget_job r WHERE r.job_id=a.job_id)
        ORDER BY a.created_at, a.rowid''', (job['id'], job['id'], source))
    scope = _share_scope(job['flowkit_project_id'], job.get('flow_target'))
    waiting = False
    for row in rows:
        if (_share_scope(row['job_project'], row['job_target']) != scope
                or json.loads(row['metadata'] or '{}').get('sha256') != metadata.get('sha256')):
            continue
        if row['status'] == 'COMPLETED' and _is_uuid(row.get('flow_media_id') or ''):
            return 'READY', row
        if row['job_status'] in ACTIVE and row['job_status'] != 'FAILED' and not row['job_archived']:
            if await _one(db, '''SELECT 1 FROM production_attempt WHERE job_id=? AND asset_id=?
                    AND stage='PREPARING' AND status IN ('PENDING','PROCESSING') LIMIT 1''',
                    (row['job_id'], row['id'])):
                waiting = True
    return ('WAIT', None) if waiting else (None, None)


async def reconcile(job_id, *, connected, batch, effective_prompts):
    """One DB-only tick. Return a claimed reference upload, if needed."""
    async with transaction() as db:
        job = await _get_job(db, job_id)
        if (not job or job['status'] in ('DRAFT','FINALIZING','COMPLETED')
                or job.get('error') == OPERATOR_DISCARD or await cleanup_pending(db,job_id)):
            return None
        uncertain, failed, kind = await _consume(db, job)
        job = await _get_job(db, job_id)
        from agent.db import production_retarget
        if await production_retarget.blocked(db, job_id):
            # A target switch owns the batch: already-sent operations keep being
            # reconciled above, but no new work (upload, queue, finalize) starts
            # until the operator explicitly continues the eligible parts.
            return None
        image = job['generated_image']
        clips_done = image and image['status'] == 'COMPLETED' and job['clips'] and all(c['status']=='COMPLETED' for c in job['clips'])
        if clips_done:
            if job['execution_target'] == 'FINAL':
                await _state(db, job_id, 'FINALIZING', 'FINALIZING')
            else:
                await _update(db, 'production_job', job_id, status='DRAFT', current_stage='GENERATING_CLIPS',
                              boundary_state='CLIPS_READY', error=None)
            return None
        if (waiting_video_prompts(job) and not uncertain
                and image and image['status'] == 'COMPLETED'):
            await _update(db, 'production_job', job_id, status='DRAFT', current_stage='GENERATING_IMAGE',
                          execution_target='IMAGE', boundary_state='IMAGE_READY', error=None)
            return None
        if failed or job['status'] == 'FAILED':
            rejected = next((_rejection(a.get('error')) for a in reversed(job['attempts'])
                             if _rejection(a.get('error'))), None)
            await _state(db, job_id, 'FAILED', error=rejected or 'A production step failed. Successful outputs are preserved; targeted retry requires review.')
            return None
        if uncertain:
            await _state(db, job_id, 'WAITING_CONNECTION',
                          error=UNKNOWN if kind == 'HOLD' else VERIFYING if kind == 'VERIFY' else WAITING)
            return None
        if not batch:
            await _state(db, job_id, 'FAILED', error='Production generation requires Flow batch transport.')
            return None
        key = job.get('video_model_key')
        if key in INGREDIENTS_MODELS and (
                job.get('review_mode') != 'PHASED' or job.get('video_engine') != 'FLOW'
                or job.get('orientation') != 'VERTICAL' or not job.get('flow_target')):
            await _state(db, job_id, 'FAILED', error='Ingredients 10s requires PHASED, portrait and explicit binding.')
            return None
        if (key is not None and key not in PRODUCTION_VIDEO_MODELS
                and not any(a['stage'] == 'GENERATING_CLIPS' for a in job['attempts'])):
            # Reject before any reference upload or image spend.
            await _state(db, job_id, 'FAILED', error=unsupported_model_error(key))
            return None
        if not connected:
            await _state(db, job_id, 'WAITING_CONNECTION', error=WAITING)
            return None
        project = await _one(db, 'SELECT status FROM project WHERE id=?', (job['flowkit_project_id'],))
        if not project or project['status'] != 'ACTIVE':
            await _state(db, job_id, 'FAILED', error='The FlowKit project must be active.')
            return None
        if not await _mapping(db, job, effective_prompts):
            await _state(db, job_id, 'FAILED', error='Workflow mapping or material changed. Verify linked scenes before continuing.')
            return None
        from agent.services.muse_image import LOCAL_PROJECT_ID
        if job['flowkit_project_id'] == LOCAL_PROJECT_ID:
            return None  # The local Muse project cannot enter any Flow dispatch path.
        from agent.db.production_phased_pause import dispatch_paused
        preparing_image = not image or image['status'] != 'COMPLETED' or job['execution_target'] == 'IMAGE'
        references_paused = preparing_image and await dispatch_paused(db, job_id, 'GENERATING_IMAGE')
        for ref in job['references']:
            media = await production_retarget.target_media(db, job, ref)
            if media:
                await _update(db, 'production_asset', ref['id'], status='COMPLETED')
                continue
            if references_paused:
                return None
            if await production_retarget.is_retargeted(db, job):
                # Never fall back to the old project's media after a switch: the
                # per-target upload is the only valid reference on the new one.
                await _state(db, job_id, 'WAITING_CONNECTION', 'PREPARING',
                             'Reference upload to the new Flow project is not ready.')
                return None
            old = [a for a in job['attempts'] if a['stage']=='PREPARING' and a['asset_id']==ref['id']]
            if old and old[-1]['status'] == 'PENDING' and not old[-1]['dispatched_at']:
                await _update(db, 'production_attempt', old[-1]['id'], status='PROCESSING', dispatched_at=crud._now())
                await _update(db, 'production_asset', ref['id'], status='PROCESSING')
                return dict(job_id=job_id, project_id=job['flowkit_project_id'], attempt_id=old[-1]['id'],
                            asset_id=ref['id'], local_path=ref['local_path'], preparing_image=preparing_image)
            if old:
                last = old[-1]
                if last['status'] == 'FAILED':
                    await _state(db, job_id, 'FAILED', 'PREPARING', 'Reference preparation failed. Check the local image before retrying.')
                    return None
                # The age anchor is the attempt's dispatch time: orchestrator
                # ticks only re-read it, never reset it.
                held = _age_seconds(last.get('dispatched_at') or last.get('updated_at'))
                if last['status'] != 'PROCESSING' or held < UPLOAD_VERIFY_TIMEOUT:
                    await _state(db, job_id, 'WAITING_CONNECTION', 'PREPARING', 'Reference upload outcome is unclear; verify it before uploading again.')
                    return None
                if len(old) >= UPLOAD_MAX_ATTEMPTS:
                    # Recovery chain exhausted: stop with a clear error rather
                    # than looping; the operator resolves the Flow session and
                    # retries explicitly. The last unclear attempt is closed
                    # fail-closed so the state is cleanly terminal (and a manual
                    # retry becomes eligible). Evidence and history stay intact.
                    if last['status'] == 'PROCESSING':
                        await _update(db, 'production_attempt', last['id'], status='FAILED')
                    await _state(db, job_id, 'FAILED', 'PREPARING',
                                 f'Reference upload retry limit reached ({UPLOAD_MAX_ATTEMPTS} attempts). Verify the Flow tab/connection before retrying.')
                    return None
                # Bounded hold expired: the attempt fails closed with its
                # evidence, and ONE fresh sequential attempt may claim the same
                # reference again — never a concurrent duplicate upload.
                await _update(db, 'production_attempt', last['id'], status='FAILED')
            shared, sibling = await _shared_kol(db, job, ref)
            if shared == 'READY':
                # Same input-batch KOL already on this Flow project/account:
                # reuse its media id instead of uploading the same image again.
                metadata = dict(ref.get('metadata') or {}, shared_kol_from_asset_id=sibling['id'])
                await _update(db, 'production_asset', ref['id'], flow_media_id=sibling['flow_media_id'],
                              remote_url=sibling.get('remote_url'), status='COMPLETED',
                              metadata=json.dumps(metadata, ensure_ascii=False))
                ref.update(flow_media_id=sibling['flow_media_id'], remote_url=sibling.get('remote_url'),
                           status='COMPLETED', metadata=metadata)
                logger.info('Job %s reuses shared KOL media from asset %s', job_id[:8], sibling['id'][:8])
                continue
            if shared == 'WAIT':
                await _state(db, job_id, 'WAITING_CONNECTION', 'PREPARING', SHARED_KOL_WAIT)
                return None
            if not ref.get('local_path'):
                await _state(db, job_id, 'FAILED', 'PREPARING', 'Each reference needs a valid media ID or a local image file.')
                return None
            aid = await _new_attempt(db, job_id, 'PREPARING', asset_id=ref['id'], dispatched=True)
            await _update(db, 'production_asset', ref['id'], status='PROCESSING')
            await _state(db, job_id, 'PREPARING', 'PREPARING')
            return dict(job_id=job_id, project_id=job['flowkit_project_id'], attempt_id=aid,
                        asset_id=ref['id'], local_path=ref['local_path'], preparing_image=preparing_image)
        # Map production references through the existing character_names/imageInputs path.
        names = []
        for ref in job['references']:
            media = await production_retarget.target_media(db, job, ref)
            if not media:
                await _state(db, job_id, 'WAITING_CONNECTION', 'PREPARING',
                             'Reference upload to the new Flow project is not ready.')
                return None
            cid = str(uuid5(UUID(job_id), ref['id']))
            name = f'production-ref-{ref["id"]}'
            await db.execute('''INSERT INTO character (id,name,slug,entity_type,media_id,reference_image_url)
                VALUES (?,?,?,'visual_asset',?,?)
                ON CONFLICT(id) DO UPDATE SET media_id=excluded.media_id,
                  reference_image_url=excluded.reference_image_url''',
                (cid, name, name, media[0], media[1]))
            await db.execute('INSERT OR IGNORE INTO project_character (project_id,character_id) VALUES (?,?)', (job['flowkit_project_id'],cid))
            names.append(name)
        source = {'flowkit_scene_id': image_scene_id(job)}
        await _update(db, 'scene', source['flowkit_scene_id'], character_names=json.dumps(names))
        if not image or image['status'] != 'COMPLETED':
            existing = [a for a in job['attempts'] if a['stage']=='GENERATING_IMAGE']
            if not existing:
                await _queue(db, job, source, 'GENERATING_IMAGE')
            await _state(db, job_id, 'GENERATING_IMAGE', 'GENERATING_IMAGE')
            return None
        if job['execution_target'] == 'IMAGE':
            await _update(db, 'production_job', job_id, status='DRAFT', current_stage='GENERATING_IMAGE',
                          boundary_state='IMAGE_READY', error=None)
            return None
        if job.get('video_engine') == 'GOOGLE_VIDS':
            # Engine isolation (Hybrid Task 01): clips belong to Google Vids, and no Vids
            # adapter exists yet. Hold without failing so no Flow video request is queued
            # and no progress, selection or history is reset; Task 02 lifts this.
            await _state(db, job_id, 'WAITING_CONNECTION',
                         error='Google Vids adapter chưa sẵn sàng; clip sẽ được tạo qua Google Vids ở giai đoạn sau.')
            return None
        if job.get('video_engine') == 'MUSE':
            # Engine isolation: Muse clips are created only by the Muse lane, never
            # as Flow video requests. Hold without resetting progress or selection.
            await _state(db, job_id, 'WAITING_CONNECTION',
                         error='Clip của lô Flow x Muse chỉ được tạo qua lane Muse.')
            return None
        prefix = 'vertical' if job['orientation']=='VERTICAL' else 'horizontal'
        image_media = await production_retarget.target_media(db, job, image)
        if not image_media:
            await _state(db, job_id, 'WAITING_CONNECTION', 'GENERATING_CLIPS',
                         'The approved image is not available on the current Flow project.')
            return None
        pending = [clip for clip in job['clips'] if clip['status'] != 'COMPLETED' and not any(
            a['stage']=='GENERATING_CLIPS' and a['clip_id']==clip['id'] for a in job['attempts'])]
        if pending:
            # Freeze the execution model in the same transaction as the requests.
            _, error = await _execution_video_model(db, job)
            if error:
                await _state(db, job_id, 'FAILED', error=error)
                return None
        for clip in job['clips']:
            await _update(db, 'scene', clip['flowkit_scene_id'], **{
                f'{prefix}_image_media_id': image_media[0], f'{prefix}_image_url': image_media[1], f'{prefix}_image_status':'COMPLETED'})
            if clip in pending:
                await _queue(db, job, clip, 'GENERATING_CLIPS')
        await _state(db, job_id, 'GENERATING_CLIPS', 'GENERATING_CLIPS')
        return None


def _clip_retry_eligibility(job, position):
    """Pure exact-slot retry decision; callers may inspect it without enqueueing."""
    clip = next((c for c in job['clips'] if c['position'] == position), None)
    if not clip:
        return False, 'Clip position not found.'
    attempts = [a for a in job['attempts']
                if a['stage'] == 'GENERATING_CLIPS' and a['clip_id'] == clip['id']]
    if job['status'] == 'COMPLETED' or job.get('final_video_asset_id') or clip['status'] == 'COMPLETED':
        return False, 'This clip is already complete or finalization has completed.'
    canonical = [a for a in attempts if a.get('canonical_at')]
    canonical_asset = next((a for a in job['assets']
                            if a['id'] == clip.get('output_asset_id')), None)
    valid_media = bool(canonical_asset and canonical_asset['status'] == 'COMPLETED'
                       and (canonical_asset.get('flow_media_id')
                            or canonical_asset.get('local_path')))
    if canonical or valid_media:
        return False, 'This clip already has canonical media.'
    active = [a for a in attempts if a['status'] in ('PENDING', 'PROCESSING')
              and not a.get('stalled_at') and not a.get('superseded_by_attempt_id')]
    if active:
        return False, 'This clip already has an active replacement.'
    retryable = [a for a in attempts if not a.get('canonical_at')
                 and not a.get('superseded_by_attempt_id')
                 and (a.get('stalled_at') or a['status'] == 'FAILED')]
    if not retryable:
        return False, 'This clip is not eligible for stalled-operation retry.'
    return True, None


async def clip_retry_eligibility(job_id, position):
    """Read-only public eligibility check used by diagnostics and tests."""
    async with schema._db_lock:
        job = await _get_job(await schema.get_db(), job_id)
    if not job:
        return None, 'Production job not found.'
    eligible, reason = _clip_retry_eligibility(job, position)
    return eligible, reason


async def retry_stalled_clip(job_id, position):
    """Explicitly queue one exact-slot replacement after a transactional decision."""
    async with transaction() as db:
        job = await _get_job(db, job_id)
        if not job:
            return None
        await assert_not_cleaning(db, job_id)
        eligible, reason = _clip_retry_eligibility(job, position)
        if not eligible:
            raise ValueError(reason)
        clip = next(c for c in job['clips'] if c['position'] == position)
        _, error = await _execution_video_model(db, job)
        if error:
            raise ValueError(error)
        await _queue(db, job, clip, 'GENERATING_CLIPS')
        await _state(db, job_id, 'GENERATING_CLIPS', 'GENERATING_CLIPS', None)
        return await _get_job(db, job_id)


async def finish_upload(action, *, media_id=None, error=None, uncertain=False):
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'JOB',action['job_id']): return
        if media_id and _is_uuid(media_id):
            await _update(db, 'production_asset', action['asset_id'], flow_media_id=media_id, status='COMPLETED')
            await _update(db, 'production_attempt', action['attempt_id'], status='COMPLETED', error=None)
        elif uncertain:
            await _update(db, 'production_attempt', action['attempt_id'], error=error or UNKNOWN)
            await _state(db, action['job_id'], 'WAITING_CONNECTION', 'PREPARING', UNKNOWN)
        else:
            await _update(db, 'production_asset', action['asset_id'], status='FAILED')
            await _update(db, 'production_attempt', action['attempt_id'], status='FAILED', error=error)
            await _state(db, action['job_id'], 'FAILED', 'PREPARING', error)


async def _owner(db, rid):
    return await _one(db, 'SELECT * FROM production_attempt WHERE request_id=?', (rid,))


def _attempt_actionable(attempt):
    """Only unfinished, non-retired candidates may run; manual versions are independent."""
    return not (attempt.get('stalled_at') or attempt.get('canonical_at')
                or attempt.get('superseded_by_attempt_id'))


async def _retired_generation(db, attempt):
    if (attempt.get('canonical_at') or attempt.get('superseded_by_attempt_id')
            or attempt.get('abandoned_at') or attempt.get('historical_result')):
        return True
    if attempt.get('clip_id') and not attempt.get('independent_generation'):
        slot = await _one(db, '''SELECT c.current_request_id, j.review_mode FROM production_clip c
            JOIN production_job j ON j.id=c.job_id WHERE c.id=?''', (attempt['clip_id'],))
        return not slot or (slot['review_mode'] == 'PHASED' and slot['current_request_id'] != attempt['request_id'])
    return False


def _poll_only_resumable(req):
    """Batch transport re-polls a persisted operation id; it cannot resubmit it.

    Claiming such a request again resumes verification of the exact same remote
    operation (zero new generation spend). On the legacy transport a bare op id
    would be resubmitted, so those requests stay fail-closed.
    """
    return bool(USE_BATCH_RPC and req['type'] == 'GENERATE_VIDEO' and req.get('request_id'))


async def claim_generation(rid, *, active_request_ids=()):
    """None=legacy, False=do not dispatch, True=claimed production request.

    A persisted claim BEFORE dispatch closes the restart/resubmit gap. It cannot
    guarantee external exactly-once delivery; missing acknowledgements are held.
    The transactional checks are authoritative even if a queue reader saw stale
    state immediately before a recovery or late-completion transaction committed.
    """
    async with transaction() as db:
        req = await _one(db, 'SELECT * FROM request WHERE id=?', (rid,))
        if not req:
            return False  # A queue reader may have seen an insertion that rolled back.
        from agent.services import manual_image_acceptance
        if not await manual_image_acceptance.allowed(db, req):
            return False
        from agent.services.production_lifecycle import fenced as _nb_fenced
        if await _nb_fenced(db, 'REQUEST', rid):
            return False
        attempt = await _owner(db, rid)
        if 'VIDEO' in req['type']:
            owner = await _one(db, '''SELECT id FROM production_job WHERE video_prompt_mode='JSON'
                AND (flowkit_video_id=? OR image_scene_id=? OR id IN
                     (SELECT job_id FROM production_clip WHERE flowkit_scene_id=?)) LIMIT 1''',
                (req.get('video_id'), req.get('scene_id'), req.get('scene_id')))
            if owner and waiting_video_prompts(await _get_job(db, owner['id'])):
                return False
        if not attempt:
            return None
        if (attempt['stage'] == 'GENERATING_CLIPS' or 'VIDEO' in req['type']) and waiting_video_prompts(await _get_job(db, attempt['job_id'])):
            return False
        from agent.db import production_retarget
        if await production_retarget.blocked(db, attempt['job_id']):
            return False
        if await _retired_generation(db, attempt):
            return False
        if await cleanup_pending(db,attempt['job_id']):
            return False
        if req['status'] != 'PENDING':
            return False
        if attempt.get('clip_id') and await _one(db, '''
            SELECT 1 FROM production_attempt a JOIN request r ON r.id=a.request_id
            WHERE a.clip_id=? AND r.status='PROCESSING' AND (a.auto_retry=1 OR ?=1) LIMIT 1''',
                (attempt['clip_id'], attempt['auto_retry'])):
            return False
        if not req.get('request_id'):
            job = await _get_job(db, attempt['job_id'])
            if (req.get('video_model_key') in INGREDIENTS_MODELS
                    or job.get('video_model_key') in INGREDIENTS_MODELS) and attempt['stage'] == 'GENERATING_CLIPS':
                _, error = await _execution_video_model(db, job)
                source = next((a for a in job['assets'] if a['id'] == job.get('approved_image_asset_id')), None)
                media = await production_retarget.target_media(db, job, source)
                if (error or req.get('video_model_key') != job['video_model_key']
                        or req.get('source_media_id') != job.get('ingredient_media_id')
                        or not media or media[0] != req.get('source_media_id')
                        or req['orientation'] != 'VERTICAL'):
                    return False
            from agent.db.production_auto_retry import video_dispatch_allowed
            if not await video_dispatch_allowed(db, attempt, active_request_ids=active_request_ids):
                return False
            # Skip new claims while paused. Image work is checked again at
            # the transport handoff; poll-only verification stays allowed.
            from agent.db.production_phased_pause import dispatch_paused
            if await dispatch_paused(db, attempt['job_id'], attempt['stage']):
                return False
        stalled = await _mark_stalled(db, attempt, req)
        if (stalled or not _attempt_actionable(attempt)) and not (stalled and _poll_only_resumable(req)):
            # Stalled with a known remote operation may be re-claimed for poll-only
            # verification; canonical/superseded/unknown outcomes stay fail-closed.
            return False
        if attempt['dispatched_at'] and not req['request_id']:
            await _update(db, 'request', rid, status='FAILED', error_message=HOLD)
            return False
        now = crud._now()
        await _update(db, 'production_attempt', attempt['id'], status='PROCESSING', dispatched_at=now,
                      operation_started_at=attempt.get('operation_started_at') or now)
        await _update(db, 'request', rid, status='PROCESSING', error_message=None)
        return True


async def abandon_claim_for_retarget(rid):
    """Release a claim taken just before a target switch began.

    The caller has not issued the RPC yet, so this turn provably never reached
    Google. Closing it (instead of leaving it claimed) lets the switched batch
    re-queue the part on the new target without a duplicate render or a stuck
    active-generation slot. An already-persisted operation is never touched.
    """
    async with transaction() as db:
        req = await _one(db, 'SELECT * FROM request WHERE id=?', (rid,))
        attempt = await _owner(db, rid)
        if not req or not attempt or req.get('request_id'):
            return False
        from agent.db.production_retarget import RETARGET_UNSENT
        await _update(db, 'request', rid, status='FAILED', error_message=RETARGET_UNSENT)
        await _update(db, 'production_attempt', attempt['id'], status='FAILED', error=RETARGET_UNSENT)
        return True


async def recover_generation(req):
    """Classify persisted production work before exposing it to the worker."""
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'REQUEST',req['id']): return True
        current = await _one(db, 'SELECT * FROM request WHERE id=?', (req['id'],))
        attempt = await _owner(db, req['id'])
        if not current or not attempt:
            return False
        if await _retired_generation(db, attempt):
            return True
        known_clip_operation = current.get('request_id') and current['type'] == 'GENERATE_VIDEO'
        if known_clip_operation:
            stalled = await _mark_stalled(db, attempt, current)
            if stalled:
                # Stalled while PROCESSING at shutdown: hand the same persisted
                # operation back to the queue for poll-only verification. The poll
                # marker keeps the job in the verifying state, never a resubmission.
                if current['status'] == 'PROCESSING':
                    if _age_seconds(current.get('verification_started_at')) >= PRODUCTION_VERIFY_TIMEOUT:
                        # The verification budget was already spent before this
                        # restart; fail closed instead of restarting the campaign.
                        await _update(db, 'request', current['id'], status='FAILED', error_message=HOLD)
                        await _update(db, 'production_attempt', attempt['id'], error=UNKNOWN)
                    else:
                        await _update(db, 'request', current['id'], status='PENDING', error_message=POLL_WAIT)
            elif _attempt_actionable(attempt):
                await _update(db, 'request', current['id'], status='PENDING', error_message=None)
        elif current['status'] == 'PROCESSING':
            await _update(db, 'request', current['id'], status='FAILED', error_message=HOLD)
        return True


async def generation_success(rid, media_id, output_url, *, historical=False, metadata_patch=None):
    """Persist a production result and atomically claim its slot if still empty."""
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'REQUEST',rid): return False
        attempt = await _owner(db, rid)
        if not attempt:
            return True
        if attempt.get('abandoned_at'):
            return False  # No background discovery or adoption after abandonment.
        asset_id = attempt.get('output_asset_id')
        if not asset_id:
            return False
        asset = await _one(db, 'SELECT status,flow_media_id,metadata FROM production_asset WHERE id=?', (asset_id,))
        if asset and asset['status'] == 'COMPLETED' and asset.get('flow_media_id'):
            return False
        asset_updates = dict(status='COMPLETED', flow_media_id=media_id, remote_url=output_url)
        if metadata_patch:
            merged_meta = json.loads(asset['metadata'] or '{}') if asset else {}
            merged_meta.update(metadata_patch)
            asset_updates['metadata'] = json.dumps(merged_meta)
        await _update(db, 'production_asset', asset_id, **asset_updates)
        # Terminal success ends the verification campaign and settles the request
        # row itself: a late callback for a held/failed request must read as a
        # finished version, never as an unresolved send.
        req = await _one(db, 'SELECT request_id FROM request WHERE id=?', (rid,))
        await _update(db, 'request', rid, status='COMPLETED', media_id=media_id,
                      output_url=output_url, verification_started_at=None, error_message=None)
        values = dict(status='COMPLETED', external_operation_id=(req['request_id'] if req else None)
                      or attempt.get('external_operation_id'), error=None)
        if historical and attempt.get('clip_id'):
            await _update(db, 'production_attempt', attempt['id'], **values, historical_result=1)
            return False
        if not attempt.get('clip_id'):
            if attempt.get('superseded_by_attempt_id'):
                await _update(db, 'production_attempt', attempt['id'], **values)
                return False
            values['canonical_at'] = crud._now()
            await _update(db, 'production_attempt', attempt['id'], **values)
            return True
        clip = await _one(db, 'SELECT * FROM production_clip WHERE id=?', (attempt['clip_id'],))
        job = await _one(db, 'SELECT review_mode FROM production_job WHERE id=?', (attempt['job_id'],))
        if job['review_mode'] == 'PHASED' and clip['current_request_id'] != rid:
            await _update(db, 'production_attempt', attempt['id'], **values)
            return False  # Keep late evidence, never replace a newer PHASED slot selection.
        canonical = job['review_mode'] == 'PHASED' or not clip.get('output_asset_id') or clip['output_asset_id'] == asset_id
        if canonical:
            now = crud._now()
            if job['review_mode'] == 'PHASED':
                await db.execute('UPDATE production_attempt SET canonical_at=NULL WHERE clip_id=? AND id<>?', (clip['id'], attempt['id']))
            values['canonical_at'] = attempt.get('canonical_at') or now
            await _update(db, 'production_clip', clip['id'], output_asset_id=asset_id,
                          status='COMPLETED', error=None)
        else:
            winner = await _one(db, '''SELECT id FROM production_attempt
                WHERE clip_id=? AND output_asset_id=? AND canonical_at IS NOT NULL''',
                (clip['id'], clip['output_asset_id']))
            values['superseded_by_attempt_id'] = winner['id'] if winner else None
        await _update(db, 'production_attempt', attempt['id'], **values)
        return canonical


async def generation_failure(rid, result):
    """Production-only failure policy: no blind regeneration after dispatch."""
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'REQUEST',rid): return
        req = await _one(db, 'SELECT * FROM request WHERE id=?', (rid,))
        if not req: return
        from agent.db.production_phased_pause import IMAGE_PAUSED
        from agent.db.production_auto_retry import VIDEO_RETRY_WAIT
        if result.get('error') == IMAGE_PAUSED:
            attempt = await _owner(db, rid)
            if attempt and attempt['stage'] == 'GENERATING_IMAGE' and not req['request_id']:
                await _update(db, 'production_attempt', attempt['id'], status='PENDING', dispatched_at=None,
                              operation_started_at=None, error=None)
                await _update(db, 'request', rid, status='PENDING', error_message=None, next_retry_at=None)
                return
        if result.get('error') == VIDEO_RETRY_WAIT and not req['request_id']:
            attempt = await _owner(db, rid)
            if attempt and attempt['auto_retry'] and req['status'] == 'PROCESSING':
                await _update(db, 'production_attempt', attempt['id'], status='PENDING', dispatched_at=None,
                              operation_started_at=None, error=None)
                await _update(db, 'request', rid, status='PENDING', error_message=None, next_retry_at=None)
                return
        data = result.get('data')
        message = str(result.get('error') or (data.get('error') if isinstance(data, dict) else '') or '').lower()
        if req['type'] in ('GENERATE_IMAGE', 'REGENERATE_IMAGE', 'GENERATE_VIDEO', 'REGENERATE_VIDEO'):
            try:
                raw = json.dumps(result, default=str).lower()
            except (TypeError, ValueError):
                raw = message
            if QUOTA_CODE.lower() in raw and not req['request_id']:
                # Named quota rejection at submit: the outcome is known (no
                # operation, no render) and stays recoverable after a target
                # switch. Never treated as UNKNOWN, never auto-retried.
                error = f'{QUOTA_REJECTED}: {QUOTA_CODE} — Google Flow từ chối vì hết quota; chưa tạo operation.'
                await _update(db, 'request', rid, status='FAILED', error_message=error)
                attempt = await _owner(db, rid)
                if attempt:
                    await _update(db, 'production_attempt', attempt['id'], status='FAILED', error=error)
                    if attempt.get('output_asset_id'):
                        await _update(db, 'production_asset', attempt['output_asset_id'], status='FAILED')
                return
        definitive = any(word in message for word in (
            'operation failed', 'failed immediately', 'permission denied', 'does not have permission',
            'public_error_model_access_denied',
            'invalid argument', 'unsupported_on_batch_api', 'no_flow_project', 'scene not found', 'waiting for reference images'))
        if UNUSUAL_ACTIVITY.lower() in message and not req['request_id']:
            # Google rejected the submit itself, so the outcome is known: fail this
            # attempt with the specific reason and leave recovery to the user.
            error = unusual_activity_error(req['type'])
            await _update(db, 'request', rid, status='FAILED', error_message=error)
            attempt = await _owner(db, rid)
            if attempt:
                await _update(db, 'production_attempt', attempt['id'], error=error)
        elif rejected_before_send(result) and not req['request_id']:
            attempt = await _owner(db, rid)
            await _update(db, 'production_attempt', attempt['id'], status='PENDING', dispatched_at=None,
                          operation_started_at=None, error=WAITING)
            retry_at = (datetime.now(timezone.utc)+timedelta(seconds=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
            await _update(db, 'request', rid, status='PENDING', error_message=CONNECTION_WAIT, next_retry_at=retry_at)
        elif definitive:
            # Durable named-rejection marker: eligibility can prove this submit
            # never produced a render, so a target switch may safely re-send it.
            # Never persist the raw submit text; keep the safe rejection code/reason in logs.
            safe_reason = re.sub(r'https?://\S+', '<url>', message)[:200]
            logger.warning("Request %s rejected definitively by Flow (type=%s): %s", rid[:8], req['type'], safe_reason)
            await _update(db, 'request', rid, status='FAILED',
                          error_message='PRODUCTION_REJECTED: Flow rejected or failed the production generation.')
        elif req['request_id'] and req['type']=='GENERATE_VIDEO':
            # Verifying an already-submitted operation is bounded. Each round re-polls
            # the persisted operation id — it can never resubmit it — but an operation
            # whose result stays unresolvable must not be verified forever: past the
            # budget the outcome is unknowable, so it fails closed with the
            # operator-visible marker and leaves the explicit retry path available.
            verifying_since = req.get('verification_started_at') or crud._now()
            if _age_seconds(verifying_since) >= PRODUCTION_VERIFY_TIMEOUT:
                await _update(db, 'request', rid, status='FAILED', error_message=HOLD)
                attempt = await _owner(db, rid)
                if attempt:
                    await _update(db, 'production_attempt', attempt['id'], error=UNKNOWN)
            else:
                retry_at = (datetime.now(timezone.utc)+timedelta(seconds=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
                await _update(db, 'request', rid, status='PENDING', error_message=POLL_WAIT,
                              next_retry_at=retry_at, verification_started_at=verifying_since)
        else:
            # Fail closed, but never swallow the original message again: an
            # unclassified transport/binding rejection must be diagnosable.
            logger.error("Request %s failed closed (unclassified): %s", rid[:8], message)
            await _update(db, 'request', rid, status='FAILED', error_message=HOLD)


OPERATOR_DISCARD = "PRODUCTION_OPERATOR_DISCARDED"

async def record_binding_wait(rid, error):
    async with transaction() as db:
        # A binding lookup can finish after the operator closes the queued request.
        await db.execute('''UPDATE request SET error_message=?, updated_at=?
                            WHERE id=? AND status='PENDING' ''', (error, crud._now(), rid))

async def discard_batch_pending(batch_id):
    """Operator discard: close every unsent pending request of one input batch.

    Only requests with NO external operation id and NO dispatch are touched —
    provably nothing reached Google, so closing them cannot lose a render.
    Sent/PROCESSING/known-operation work stays untouched (fail-closed).
    Attempts in PREPARING have no request at all and are closed the same way.
    """
    async with transaction() as db:
        if not await _one(db, 'SELECT id FROM production_input_batch WHERE id=?', (batch_id,)):
            return None
        items = await _rows(db, 'SELECT job_id FROM production_input_batch_item WHERE input_batch_id=?', (batch_id,))
        job_ids = [i['job_id'] for i in items if i['job_id']]
        if not job_ids:
            return dict(closed_requests=0, closed_attempts=0, stopped_jobs=0, skipped=0)
        placeholders = ','.join('?' for _ in job_ids)
        attempts = await _rows(db, f'''SELECT * FROM production_attempt
            WHERE job_id IN ({placeholders}) AND status='PENDING'
              AND dispatched_at IS NULL AND submitted_at IS NULL AND external_operation_id IS NULL
              AND (request_id IS NOT NULL OR stage='PREPARING')''', job_ids)
        closed_requests = closed_attempts = skipped = 0
        for attempt in attempts:
            rid = attempt['request_id']
            if not rid:
                # PREPARING upload attempt: no request row exists yet.
                await _update(db, 'production_attempt', attempt['id'], status='FAILED', error=OPERATOR_DISCARD)
                closed_attempts += 1
                continue
            req = await _one(db, 'SELECT * FROM request WHERE id=?', (rid,))
            if not req:
                skipped += 1
                continue
            if (req['status'] != 'PENDING' or req.get('request_id')
                    or req.get('verification_started_at') or req.get('media_id') or req.get('output_url')
                    or await _one(db, 'SELECT 1 FROM production_attempt WHERE request_id=? AND id<>?',
                                  (rid, attempt['id']))):
                # Already sent or already terminal; never guessed here.
                skipped += 1
                continue
            await _update(db, 'request', rid, status='FAILED', error_message=OPERATOR_DISCARD)
            await _update(db, 'production_attempt', attempt['id'], status='FAILED', error=OPERATOR_DISCARD)
            if attempt.get('output_asset_id'):
                await db.execute('''UPDATE production_asset SET status='FAILED', updated_at=?
                                    WHERE id=? AND status='PENDING' ''',
                                 (crud._now(), attempt['output_asset_id']))
            closed_requests += 1
            closed_attempts += 1
        # A job can resume preparation without any queued attempt (for example,
        # its first upload was never claimed). Stop those waiters as well.
        stopped = await db.execute(f'''UPDATE production_job AS j
            SET status='FAILED', error=?, updated_at=?
            WHERE j.id IN ({placeholders}) AND j.status='WAITING_CONNECTION'
              AND j.current_stage='PREPARING'
              AND NOT EXISTS (SELECT 1 FROM production_attempt a WHERE a.job_id=j.id
                              AND a.status IN ('PENDING','PROCESSING'))''',
            (OPERATOR_DISCARD, crud._now(), *job_ids))
        return dict(closed_requests=closed_requests, closed_attempts=closed_attempts,
                    stopped_jobs=stopped.rowcount, skipped=skipped)

async def release_unsent_upload(action):
    """No RPC was issued: retain history and make the same upload claim reusable."""
    async with transaction() as db:
        from agent.services.production_lifecycle import fenced
        if await fenced(db,'JOB',action['job_id']): return
        await _update(db, 'production_attempt', action['attempt_id'], status='PENDING', dispatched_at=None, error=None)
        await _update(db, 'production_asset', action['asset_id'], status='PENDING')
        await _state(db, action['job_id'], 'WAITING_CONNECTION', 'PREPARING', WAITING)
