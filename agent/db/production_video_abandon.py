"""Retire Auto Retry video attempts by age, independently of poll/listing health."""

from agent.db import crud, schema
from agent.db.production import _one, _rows
from agent.db.production_auto_retry import _age_seconds

MEDIA_SEEN_SECONDS = 300
REASON = 'VIDEO_DEADLINE_EXCEEDED'
MARKER = 'PRODUCTION_VIDEO_ABANDONED'
UNKNOWN_REASON = 'UNKNOWN quá thời hạn chờ video'
OPERATOR_REASON = 'người vận hành xác nhận đã mất'
OUTCOME_UNKNOWN = 'PRODUCTION_OUTCOME_UNKNOWN'


async def _eligible(db, rid, operation_id, *, unknown=False):
    row = await _one(db, '''SELECT a.id, a.submitted_at, a.output_asset_id, a.clip_id,
        c.current_request_id, c.output_asset_id AS selected_asset_id,
        COALESCE(a.video_media_seen_id,r.media_id) AS video_media_seen_id,
        cfg.video_abandon_after_seconds
        FROM request r JOIN production_attempt a ON a.request_id=r.id
        JOIN production_clip c ON c.id=a.clip_id
        JOIN production_job j ON j.id=a.job_id
        JOIN production_input_batch_item i ON i.job_id=j.id
        JOIN production_auto_retry cfg ON cfg.batch_id=i.input_batch_id
        WHERE r.id=? AND r.request_id=? AND r.type='GENERATE_VIDEO'
           AND r.output_url IS NULL
          AND ((?=0 AND r.status='PROCESSING' AND a.status='PROCESSING')
               OR (?=1 AND r.status='FAILED' AND r.error_message=? AND a.status IN ('PROCESSING','FAILED')))
          AND a.stage='GENERATING_CLIPS' AND a.submitted_at IS NOT NULL
          AND a.abandoned_at IS NULL AND a.canonical_at IS NULL AND a.superseded_by_attempt_id IS NULL
          AND j.review_mode='PHASED' AND j.video_engine='FLOW' AND j.archived_at IS NULL
          AND cfg.video_enabled=1''', (rid, operation_id, unknown, unknown, OUTCOME_UNKNOWN))
    age = _age_seconds(row['submitted_at']) if row else None
    return (row, age) if age is not None else (None, None)


async def seconds_remaining(rid, operation_id):
    async with schema._db_lock:
        db = await schema.get_db()
        row, age = await _eligible(db, rid, operation_id)
        if not row:
            row, age = await _eligible(db, rid, operation_id, unknown=True)
    return _limit(row) - age if row else None


def _limit(row):
    configured = row['video_abandon_after_seconds']
    return max(MEDIA_SEEN_SECONDS, configured) if row['video_media_seen_id'] else configured


async def note_media(rid, operation_id, media_id):
    """Persist a media observation only if it arrived before this batch's cutoff."""
    from agent.db.production_workflow import transaction
    from agent.services.production_evidence import uid

    if not uid(media_id):
        return False
    async with transaction() as db:
        row, age = await _eligible(db, rid, operation_id)
        if not row:
            row, age = await _eligible(db, rid, operation_id, unknown=True)
        if not row or (not row['video_media_seen_id'] and age >= _limit(row)):
            return False
        await db.execute('''UPDATE production_attempt SET video_media_seen_id=COALESCE(video_media_seen_id,?)
            WHERE request_id=? AND abandoned_at IS NULL AND canonical_at IS NULL
              AND EXISTS (SELECT 1 FROM request r WHERE r.id=production_attempt.request_id AND r.request_id=?)''',
                         (media_id, rid, operation_id))
    return True


async def abandon(rid, operation_id):
    return (await _abandon(rid, operation_id)
            or await _abandon(rid, operation_id, unknown=True))


async def _abandon(rid, operation_id, *, unknown=False):
    from agent.db.production_workflow import transaction
    from agent.services.production_lifecycle import fenced

    async with transaction() as db:
        if await fenced(db, 'REQUEST', rid):
            return False
        row, age = await _eligible(db, rid, operation_id, unknown=unknown)
        if not row or age < _limit(row):
            return False
        await _mark_abandoned(db, row, rid, operation_id, UNKNOWN_REASON if unknown else REASON,
                              _limit(row))
        return True


async def _mark_abandoned(db, row, rid, operation_id, reason, after_seconds=None):
    from agent.db.production_workflow import _update

    await _update(db, 'request', rid, status='FAILED', error_message=MARKER, next_retry_at=None)
    await _update(db, 'production_attempt', row['id'], status='FAILED', error=MARKER,
                  external_operation_id=operation_id, abandoned_at=crud._now(),
                  abandon_reason=reason, abandon_after_seconds=after_seconds)
    if row['output_asset_id']:
        await _update(db, 'production_asset', row['output_asset_id'], status='FAILED')
    if row['current_request_id'] == rid and not row['selected_asset_id']:
        await _update(db, 'production_clip', row['clip_id'], status='FAILED', error=MARKER)


async def operator_candidates(db, batch_id):
    from agent.db.production_management import cleanup_pending
    from agent.services.production_lifecycle import fenced

    rows = await _rows(db, '''SELECT a.id, a.job_id, a.clip_id, a.output_asset_id,
        c.current_request_id, c.output_asset_id AS selected_asset_id, r.id AS rid,
        COALESCE(r.request_id, a.external_operation_id) AS operation_id
        FROM production_attempt a JOIN request r ON r.id=a.request_id
        JOIN production_clip c ON c.id=a.clip_id AND c.job_id=a.job_id
        JOIN production_job j ON j.id=a.job_id
        JOIN production_input_batch_item i ON i.job_id=j.id
        JOIN production_input_batch b ON b.id=i.input_batch_id
        WHERE b.id=? AND b.review_mode='PHASED' AND b.video_engine='FLOW'
          AND j.review_mode='PHASED' AND j.video_engine='FLOW' AND j.execution_target='CLIPS'
          AND j.archived_at IS NULL AND j.current_stage<>'FINALIZING' AND j.status<>'COMPLETED'
          AND a.stage='GENERATING_CLIPS' AND a.status='FAILED' AND a.abandoned_at IS NULL
          AND a.canonical_at IS NULL AND a.superseded_by_attempt_id IS NULL
          AND r.type='GENERATE_VIDEO' AND r.status='FAILED' AND r.error_message=?
          AND c.output_asset_id IS NULL AND c.status<>'COMPLETED'
          AND NOT EXISTS (SELECT 1 FROM production_asset x
            WHERE x.job_id=j.id AND (x.clip_id=c.id OR x.id=a.output_asset_id)
              AND (x.status='COMPLETED' OR x.local_path IS NOT NULL OR x.flow_media_id IS NOT NULL
                   OR x.remote_url IS NOT NULL))
          AND NOT EXISTS (SELECT 1 FROM production_attempt other
            LEFT JOIN request prior ON prior.id=other.request_id
            WHERE other.clip_id=c.id AND (other.status IN ('PROCESSING','COMPLETED') OR other.canonical_at IS NOT NULL
              OR prior.status IN ('PROCESSING','COMPLETED') OR prior.media_id IS NOT NULL OR prior.output_url IS NOT NULL
              OR (prior.status='PENDING' AND (other.auto_retry=0 OR prior.request_id IS NOT NULL))))
        ORDER BY i.position,c.position,a.attempt_number''', (batch_id, OUTCOME_UNKNOWN))
    eligible = []
    for row in rows:
        if not (await cleanup_pending(db, row['job_id']) or await fenced(db, 'CLIP', row['clip_id'])
                or await fenced(db, 'REQUEST', row['rid']) or await fenced(db, 'ASSET', row['output_asset_id'])):
            eligible.append(row)
    return eligible


async def confirm_operator_batch(batch_id, request_ids):
    from agent.db.production_phased import PhasedError
    from agent.db.production_retarget import require_unlocked
    from agent.db.production_workflow import transaction

    requested = set(request_ids)
    async with transaction() as db:
        batch = await _one(db, 'SELECT review_mode,video_engine FROM production_input_batch WHERE id=?', (batch_id,))
        if not batch:
            raise PhasedError('Không tìm thấy lô.', 404)
        if batch['review_mode'] != 'PHASED' or batch['video_engine'] != 'FLOW':
            raise PhasedError('Chỉ áp dụng cho video Flow của lô Phased.')
        await require_unlocked(db, batch_id)
        abandoned = []
        for row in await operator_candidates(db, batch_id):
            if row['rid'] in requested:
                await _mark_abandoned(db, row, row['rid'], row['operation_id'], OPERATOR_REASON)
                abandoned.append(row['rid'])
    return {'abandoned': abandoned, 'skipped': len(requested) - len(abandoned)}


async def reconcile_unknown(job_id):
    """Visit every submitted attempt, even with no spare slots or unreadable polls."""
    async with schema._db_lock:
        candidates = await _rows(await schema.get_db(), '''SELECT r.id, r.request_id AS operation_id
            FROM production_attempt a JOIN request r ON r.id=a.request_id
            WHERE a.job_id=? AND a.stage='GENERATING_CLIPS' AND a.abandoned_at IS NULL
              AND a.superseded_by_attempt_id IS NULL AND a.canonical_at IS NULL
               AND r.type='GENERATE_VIDEO'
               AND (r.status='PROCESSING' OR (r.status='FAILED' AND r.error_message=?))
               AND r.request_id IS NOT NULL''', (job_id, OUTCOME_UNKNOWN))
    changed = False
    for row in candidates:
        # The deadline is the only abandonment condition. These checks re-read
        # status under the transaction to fence a racing callback or scanner.
        if await abandon(row['id'], row['operation_id']):
            changed = True
    return changed
