"""Regression coverage for persisted stalled clip recovery; all Flow work is faked."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import aiosqlite
import pytest

from agent.db import crud, production, production_workflow as workflow, schema
from agent.services import production_finalize as finalizer
from agent.worker import processor
from tests.unit.test_production import database, client
from tests.unit.test_production_orchestrator import setup, draft, image_done, requests


def old_time(seconds=3600):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime('%Y-%m-%dT%H:%M:%SZ')


async def rows(sql, params=()):
    async with schema._db_lock:
        db = await schema.get_db()
        return [dict(row) for row in await (await db.execute(sql, params)).fetchall()]


async def make_processing(job, position=1, *, age=3600):
    clip = next(c for c in job['clips'] if c['position'] == position)
    attempt = next(a for a in job['attempts'] if a['clip_id'] == clip['id'])
    operation = str(uuid4())
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("UPDATE request SET status='PROCESSING', request_id=? WHERE id=?", (operation, attempt['request_id']))
        await db.execute("UPDATE production_attempt SET status='PROCESSING', dispatched_at=?, operation_started_at=? WHERE id=?",
                         (old_time(age), old_time(age), attempt['id']))
        await db.execute("UPDATE production_clip SET status='PROCESSING' WHERE id=?", (clip['id'],))
        await db.execute("UPDATE production_asset SET status='PROCESSING' WHERE id=?", (attempt['output_asset_id'],))
        await db.commit()
    return clip, attempt


async def complete(attempt, media_id=None):
    media_id = media_id or str(uuid4())
    url = f'https://example.test/video/{media_id}'
    await crud.update_request(attempt['request_id'], status='COMPLETED', media_id=media_id, output_url=url)
    canonical = await workflow.generation_success(attempt['request_id'], media_id, url)
    return canonical, media_id, url


async def counts(job_id):
    result = {}
    for table in ('request', 'production_asset', 'production_attempt'):
        key = 'video_id' if table == 'request' else 'job_id'
        value = (await production.get_job(job_id))['flowkit_video_id'] if table == 'request' else job_id
        result[table] = (await rows(f'SELECT count(*) n FROM {table} WHERE {key}=?', (value,)))[0]['n']
    return result


async def test_detection_threshold_persistence_restart_and_no_generation(setup):
    _, _, runner = setup
    job = await image_done(setup, count=1)
    clip, attempt = await make_processing(job, age=10)
    before = await counts(job['id'])

    await runner.tick()
    active = await production.get_job(job['id'])
    current = next(a for a in active['attempts'] if a['id'] == attempt['id'])
    assert current['processing_state'] == 'PROCESSING'
    assert not current['retry_eligible']
    assert await counts(job['id']) == before

    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('UPDATE production_attempt SET operation_started_at=?, dispatched_at=? WHERE id=?',
                         (old_time(), old_time(), attempt['id']))
        await db.commit()
    await runner.tick()
    stalled = await production.get_job(job['id'])
    current = next(a for a in stalled['attempts'] if a['id'] == attempt['id'])
    assert current['processing_state'] == 'STALLED' and current['retry_eligible']
    assert next(c for c in stalled['clips'] if c['id'] == clip['id'])['status'] == 'PROCESSING'
    assert await counts(job['id']) == before

    await schema.close_db()
    await schema.init_db()
    reopened = await production.get_job(job['id'])
    assert next(a for a in reopened['attempts'] if a['id'] == attempt['id'])['processing_state'] == 'STALLED'
    await runner.tick()
    assert await counts(job['id']) == before


async def test_completed_never_stalls_and_failed_semantics_remain(setup):
    _, _, runner = setup
    completed_job = await image_done(setup, count=1)
    _, completed_attempt = await make_processing(completed_job)
    await complete(completed_attempt)
    await runner.tick()
    saved = await production.get_job(completed_job['id'])
    completed = next(a for a in saved['attempts'] if a['id'] == completed_attempt['id'])
    assert completed['processing_state'] == 'COMPLETED' and completed['stalled_at'] is None

    failed_job = await image_done(setup, count=1)
    failed_clip, failed_attempt = await make_processing(failed_job)
    await crud.update_request(failed_attempt['request_id'], status='FAILED', error_message='rejected')
    await runner.tick()
    saved = await production.get_job(failed_job['id'])
    assert saved['status'] == 'FAILED'
    assert next(c for c in saved['clips'] if c['id'] == failed_clip['id'])['status'] == 'FAILED'
    assert next(a for a in saved['attempts'] if a['id'] == failed_attempt['id'])['stalled_at'] is None


async def test_exact_slot_retry_is_transactional_and_preserves_siblings(setup):
    client, _, runner = setup
    job = await image_done(setup, count=2)
    clip, original = await make_processing(job, position=1)
    await runner.tick()
    before = await production.get_job(job['id'])
    sibling = next(c for c in before['clips'] if c['position'] == 2)
    image_id = before['generated_image_asset_id']
    final_id = before['final_video_asset_id']
    baseline = await counts(job['id'])

    first, second = await asyncio.gather(
        client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry'),
        client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry'))
    assert sorted((first.status_code, second.status_code)) == [202, 409]
    saved = await production.get_job(job['id'])
    candidates = [a for a in saved['attempts'] if a['clip_id'] == clip['id']]
    assert len(candidates) == 2
    assert (await counts(job['id'])) == {k: v + 1 for k, v in baseline.items()}
    assert saved['generated_image_asset_id'] == image_id and saved['final_video_asset_id'] == final_id
    assert next(c for c in saved['clips'] if c['position'] == 2) == sibling

    again = await client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry')
    assert again.status_code == 409
    assert again.json()['detail'] == 'This clip already has an active replacement.'
    assert await counts(job['id']) == {k: v + 1 for k, v in baseline.items()}

    # An unstalled slot is not eligible, and its active original blocks a replacement.
    other = await client.post(f'/api/production/jobs/{job["id"]}/clips/2/retry')
    assert other.status_code == 409
    assert await counts(job['id']) == {k: v + 1 for k, v in baseline.items()}


async def test_failed_historical_attempt_without_canonical_is_retryable(setup):
    client, _, runner = setup
    job = await image_done(setup, count=1)
    clip, attempt = await make_processing(job)
    await crud.update_request(attempt['request_id'], status='FAILED', error_message='rejected')
    await runner.tick()

    eligible, reason = await workflow.clip_retry_eligibility(job['id'], 1)
    assert eligible is True and reason is None
    response = await client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry')
    assert response.status_code == 202
    saved = await production.get_job(job['id'])
    assert len([a for a in saved['attempts'] if a['clip_id'] == clip['id']]) == 2


async def test_task09f_lineage_shape_is_retryable_read_only(setup):
    _, _, runner = setup
    job = await image_done(setup, count=1)
    clip, original = await make_processing(job)
    await crud.update_request(original['request_id'], status='FAILED', error_message='preserved failure')
    await runner.tick()
    await workflow.retry_stalled_clip(job['id'], 1)
    saved = await production.get_job(job['id'])
    replacement = saved['attempts'][-1]
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("UPDATE request SET status='PROCESSING', request_id=? WHERE id=?",
                         (str(uuid4()), replacement['request_id']))
        await db.execute("""UPDATE production_attempt
                            SET status='PROCESSING', dispatched_at=?, operation_started_at=?
                            WHERE id=?""", (old_time(), old_time(), replacement['id']))
        # Historical retry code assigned the non-canonical candidate asset early.
        await db.execute('UPDATE production_clip SET output_asset_id=? WHERE id=?',
                         (replacement['output_asset_id'], clip['id']))
        await db.commit()
    await runner.tick()

    before = await counts(job['id'])
    eligible, reason = await workflow.clip_retry_eligibility(job['id'], 1)
    assert eligible is True and reason is None
    assert await counts(job['id']) == before
    current = await production.get_job(job['id'])
    assert current['final_video_asset_id'] is None
    candidate = next(c for c in current['clips'] if c['id'] == clip['id'])['output_video']
    assert candidate['status'] == 'PROCESSING'
    assert not candidate['flow_media_id'] and not candidate['local_path']


async def test_reconcile_promotes_completed_retry_over_stale_candidate_pointer(setup):
    _, _, runner = setup
    job = await image_done(setup, count=1)
    clip, original = await make_processing(job)
    await runner.tick()
    await workflow.retry_stalled_clip(job['id'], 1)
    replacement = (await production.get_job(job['id']))['attempts'][-1]
    media_id = str(uuid4())
    url = f'https://example.test/video/{media_id}'

    # A historical retry may leave the clip pointing at an unproven candidate.
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('UPDATE production_clip SET output_asset_id=? WHERE id=?',
                         (original['output_asset_id'], clip['id']))
        await db.commit()
    await crud.update_request(replacement['request_id'], status='COMPLETED',
                              media_id=media_id, output_url=url)

    before = await counts(job['id'])
    await runner.tick()
    saved = await production.get_job(job['id'])
    canonical_clip = next(c for c in saved['clips'] if c['id'] == clip['id'])
    attempts = [a for a in saved['attempts'] if a['clip_id'] == clip['id']]
    assert canonical_clip['status'] == 'COMPLETED'
    assert canonical_clip['output_asset_id'] == replacement['output_asset_id']
    assert canonical_clip['output_video']['flow_media_id'] == media_id
    assert sum(bool(a['canonical_at']) for a in attempts) == 1
    assert next(a for a in attempts if a['id'] == replacement['id'])['canonical_at']
    assert await counts(job['id']) == before


async def test_retry_rejects_canonical_completed_and_invalid_slots(setup):
    client, _, _ = setup
    job = await image_done(setup, count=1)
    _, attempt = await make_processing(job)
    await complete(attempt)

    completed = await client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry')
    invalid = await client.post(f'/api/production/jobs/{job["id"]}/clips/99/retry')
    assert completed.status_code == invalid.status_code == 409
    assert 'complete' in completed.json()['detail']
    assert invalid.json()['detail'] == 'Clip position not found.'


async def test_replacement_can_stall_then_exactly_one_more_retry(setup):
    client, _, runner = setup
    job = await image_done(setup, count=1)
    _, original = await make_processing(job)
    await runner.tick()
    await client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry')
    saved = await production.get_job(job['id'])
    replacement = saved['attempts'][-1]
    await make_processing(saved, age=3600)
    # make_processing targets the first attempt; age the replacement explicitly.
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("UPDATE request SET status='PROCESSING', request_id=? WHERE id=?", (str(uuid4()), replacement['request_id']))
        await db.execute("UPDATE production_attempt SET status='PROCESSING', operation_started_at=?, dispatched_at=? WHERE id=?",
                         (old_time(), old_time(), replacement['id']))
        await db.commit()
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert next(a for a in saved['attempts'] if a['id'] == replacement['id'])['processing_state'] == 'STALLED'
    before = await counts(job['id'])
    await asyncio.gather(*(client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry') for _ in range(2)))
    assert await counts(job['id']) == {k: v + 1 for k, v in before.items()}


@pytest.mark.parametrize('winner', ['original', 'replacement'])
async def test_first_success_is_canonical_and_late_result_auditable(setup, winner):
    _, _, runner = setup
    job = await image_done(setup, count=1)
    clip, original = await make_processing(job)
    await runner.tick()
    await workflow.retry_stalled_clip(job['id'], 1)
    replacement = (await production.get_job(job['id']))['attempts'][-1]
    first, late = (original, replacement) if winner == 'original' else (replacement, original)

    first_result, first_media, first_url = await complete(first)
    late_result, late_media, _ = await complete(late)
    assert first_result is True and late_result is False
    saved = await production.get_job(job['id'])
    canonical_clip = next(c for c in saved['clips'] if c['id'] == clip['id'])
    assert canonical_clip['output_video']['flow_media_id'] == first_media
    late_attempt = next(a for a in saved['attempts'] if a['id'] == late['id'])
    assert late_attempt['status'] == 'COMPLETED' and late_attempt['superseded_by_attempt_id'] == first['id']
    assert next(a for a in saved['attempts'] if a['id'] == first['id'])['canonical_at']
    scene = (await rows('SELECT * FROM scene WHERE id=?', (clip['flowkit_scene_id'],)))[0]
    prefix = 'horizontal'
    assert scene[f'{prefix}_video_media_id'] != late_media

    await schema.close_db()
    await schema.init_db()
    reopened = await production.get_job(job['id'])
    assert next(c for c in reopened['clips'] if c['id'] == clip['id'])['output_video']['flow_media_id'] == first_media


async def test_concurrent_success_has_one_durable_winner(setup):
    _, _, runner = setup
    job = await image_done(setup, count=1)
    clip, original = await make_processing(job)
    await runner.tick()
    await workflow.retry_stalled_clip(job['id'], 1)
    replacement = (await production.get_job(job['id']))['attempts'][-1]
    m1, m2 = str(uuid4()), str(uuid4())
    results = await asyncio.gather(
        workflow.generation_success(original['request_id'], m1, f'https://example.test/{m1}'),
        workflow.generation_success(replacement['request_id'], m2, f'https://example.test/{m2}'))
    assert sorted(results) == [False, True]
    saved = await production.get_job(job['id'])
    attempts = [a for a in saved['attempts'] if a['clip_id'] == clip['id']]
    assert sum(bool(a['canonical_at']) for a in attempts) == 1
    assert sum(bool(a['superseded_by_attempt_id']) for a in attempts) == 1


@pytest.mark.parametrize('request_status, operation_started, dispatched', [
    ('PROCESSING', None, None),
    ('PROCESSING', old_time(10), old_time(10)),
    ('PENDING', None, None),
    ('PENDING', old_time(10), old_time(10)),
])
async def test_startup_classifies_old_clip_before_queue_and_keeps_retry_evidence(
        setup, request_status, operation_started, dispatched):
    _, flow, _ = setup
    job = await image_done(setup, count=1)
    clip, attempt = await make_processing(job)
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('UPDATE request SET status=?, created_at=? WHERE id=?',
                         (request_status, old_time(), attempt['request_id']))
        await db.execute('''UPDATE production_attempt
                            SET status=?, created_at=?, operation_started_at=?, dispatched_at=?
                            WHERE id=?''',
                         (request_status, old_time(), operation_started, dispatched, attempt['id']))
        await db.commit()
    before = await counts(job['id'])
    age_before = (await rows('''SELECT created_at,operation_started_at,dispatched_at
                                FROM production_attempt WHERE id=?''', (attempt['id'],)))[0]

    await processor.WorkerController()._cleanup_stale_processing()

    request = await crud.get_request(attempt['request_id'])
    saved = await production.get_job(job['id'])
    current = next(a for a in saved['attempts'] if a['id'] == attempt['id'])
    age_after = (await rows('''SELECT created_at,operation_started_at,dispatched_at
                               FROM production_attempt WHERE id=?''', (attempt['id'],)))[0]
    # Startup recovery preserves all dispatch evidence and re-exposes the known
    # remote operation for poll-only verification; it never resubmits it.
    assert request['status'] == 'PENDING'
    assert request['request_id']
    assert current['processing_state'] == 'STALLED' and current['retry_eligible']
    assert age_after == age_before
    assert attempt['request_id'] in {row['id'] for row in await crud.list_actionable_requests()}
    assert await workflow.claim_generation(attempt['request_id']) is True
    assert await counts(job['id']) == before
    assert flow.videos == [] and flow.polls == []
    assert next(c for c in saved['clips'] if c['id'] == clip['id'])['output_asset_id'] is None


async def test_startup_recovers_young_clip_and_holds_dispatched_image(setup):
    client, flow, runner = setup
    job = await image_done(setup, count=1)
    _, clip_attempt = await make_processing(job, age=10)
    await processor.WorkerController()._cleanup_stale_processing()
    young = await crud.get_request(clip_attempt['request_id'])
    assert young['status'] == 'PENDING'
    assert clip_attempt['request_id'] in {row['id'] for row in await crud.list_actionable_requests()}

    image_job = await draft(client, count=1)
    await client.post(f'/api/production/jobs/{image_job["id"]}/run')
    await runner.tick()
    image_req = next(r for r in await requests(image_job) if r['type'] == 'GENERATE_IMAGE')
    assert await workflow.claim_generation(image_req['id']) is True
    await processor.WorkerController()._cleanup_stale_processing()
    assert (await crud.get_request(image_req['id']))['status'] == 'FAILED'
    assert flow.videos == [] and flow.polls == []


@pytest.mark.parametrize('blocked_field', ['stalled_at', 'canonical_at', 'superseded_by_attempt_id'])
async def test_selection_and_claim_reject_non_actionable_attempts(setup, blocked_field):
    job = await image_done(setup, count=1)
    _, attempt = await make_processing(job, age=10)
    value = old_time(0) if blocked_field != 'superseded_by_attempt_id' else attempt['id']
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute(f'UPDATE production_attempt SET {blocked_field}=? WHERE id=?', (value, attempt['id']))
        # A stalled attempt with no persisted remote operation id is genuinely
        # unknowable and stays excluded; the poll-only resumable variant (known
        # operation id) is covered by the dedicated restart-recovery tests below.
        extra = ", request_id=NULL" if blocked_field == 'stalled_at' else ""
        await db.execute(f"UPDATE request SET status='PENDING'{extra} WHERE id=?", (attempt['request_id'],))
        await db.commit()
    assert attempt['request_id'] not in {row['id'] for row in await crud.list_actionable_requests()}
    assert await workflow.claim_generation(attempt['request_id']) is False


async def test_both_stale_attempts_do_not_create_third_on_startup(setup):
    _, flow, runner = setup
    job = await image_done(setup, count=1)
    _, original = await make_processing(job)
    await runner.tick()
    await workflow.retry_stalled_clip(job['id'], 1)
    saved = await production.get_job(job['id'])
    replacement = saved['attempts'][-1]
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("UPDATE request SET status='PROCESSING', request_id=? WHERE id=?",
                         (str(uuid4()), replacement['request_id']))
        await db.execute("UPDATE production_attempt SET status='PROCESSING', dispatched_at=?, operation_started_at=? WHERE id=?",
                         (old_time(), old_time(), replacement['id']))
        await db.commit()
    before = await counts(job['id'])

    await processor.WorkerController()._cleanup_stale_processing()
    await runner.tick()

    after = await production.get_job(job['id'])
    attempts = [a for a in after['attempts'] if a['clip_id'] == original['clip_id']]
    assert len(attempts) == 2 and all(a['processing_state'] == 'STALLED' for a in attempts)
    assert await counts(job['id']) == before
    assert flow.videos == [] and flow.polls == []


async def test_stalled_migration_upgrade_and_idempotence(tmp_path):
    db = await aiosqlite.connect(tmp_path / 'legacy-stalled.db')
    await db.executescript("""
        CREATE TABLE request (id TEXT PRIMARY KEY);
        CREATE TABLE production_asset (
            id TEXT PRIMARY KEY, kind TEXT, reference_role TEXT
        );
        CREATE TABLE production_job (
            id TEXT PRIMARY KEY, archived_at TEXT, execution_target TEXT,
            boundary_state TEXT, created_at TEXT
        );
        CREATE TABLE production_attempt (
            id TEXT PRIMARY KEY, job_id TEXT, stage TEXT, clip_id TEXT,
            asset_id TEXT, request_id TEXT, status TEXT
        );
        INSERT INTO production_attempt VALUES
            ('attempt','job','GENERATING_CLIPS','clip',NULL,'request','PROCESSING');
    """)
    await production.migrate(db)
    await workflow.migrate(db)
    await production.migrate(db)
    await workflow.migrate(db)
    columns = {row[1] for row in await (await db.execute('PRAGMA table_info(production_attempt)')).fetchall()}
    indexes = {row[1] for row in await (await db.execute('PRAGMA index_list(production_attempt)')).fetchall()}
    assert {'dispatched_at', 'operation_started_at', 'stalled_at', 'stall_reason',
            'canonical_at', 'superseded_by_attempt_id'} <= columns
    assert {'production_active_generation', 'production_active_upload',
             'production_attempt_request'} <= indexes
    assert 'video_model_key' in {r[1] for r in await (await db.execute('PRAGMA table_info(request)')).fetchall()}
    assert 'ingredient_media_id' in {r[1] for r in await (await db.execute('PRAGMA table_info(production_job)')).fetchall()}
    assert await (await db.execute('SELECT count(*) FROM production_attempt')).fetchone() == (1,)
    await db.close()


async def test_finalization_requires_canonical_valid_media(setup):
    _, _, runner = setup
    job = await image_done(setup, count=1)
    clip, attempt = await make_processing(job)
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("UPDATE production_job SET status='FINALIZING', current_stage='FINALIZING' WHERE id=?", (job['id'],))
        await db.execute("UPDATE production_clip SET status='COMPLETED' WHERE id=?", (clip['id'],))
        await db.commit()
    with pytest.raises(Exception, match='all current clip generations'):
        await finalizer.begin(job['id'])

    await complete(attempt)
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute("UPDATE production_job SET status='FINALIZING', current_stage='FINALIZING' WHERE id=?", (job['id'],))
        await db.commit()
    begun = await finalizer.begin(job['id'])
    assert begun and begun[0]['id'] == job['id']


# ─── Restart/reconnect reconciliation of stalled clip operations ──────────
# Live incident (5-job Auto Batch): a backend restart after poll timeouts left
# stalled clip attempts with persisted remote operation ids. Reconnecting the
# extension never resumed them. These tests pin the approved semantics:
# verify the existing operation first, adopt proven success, retry only proven
# failure, stay fail-closed when the outcome is unknowable — never resubmit.


async def test_restart_recovers_stalled_clip_by_polling_existing_operation(setup):
    """Exact crash window: clip 1 canonical, clip 2 submitted then the process
    stopped mid-poll; restart + reconnect must reconcile, not regenerate."""
    client, flow, runner = setup
    job = await image_done(setup, count=2)
    # Clip 1 completed normally before the outage.
    clip1 = next(c for c in job['clips'] if c['position'] == 1)
    req1 = next(r for r in await requests(job)
                if r['type'] == 'GENERATE_VIDEO' and r['scene_id'] == clip1['flowkit_scene_id'])
    await processor._process_one(req1)
    assert len(flow.videos) == 1
    polls_before = len(flow.polls)
    # Clip 2 was submitted (remote op id persisted) then stalled past the threshold.
    clip2, attempt2 = await make_processing(job, position=2)
    await runner.tick()
    stalled = await production.get_job(job['id'])
    assert stalled['status'] == 'WAITING_CONNECTION'
    assert stalled['error'] == workflow.VERIFYING
    current = next(a for a in stalled['attempts'] if a['id'] == attempt2['id'])
    assert current['processing_state'] == 'STALLED' and current['external_operation_id']

    # Backend restarts; the extension reconnects. Startup recovery preserves the
    # operation id and hands the same request back for poll-only verification.
    await schema.close_db()
    await schema.init_db()
    await processor.WorkerController()._cleanup_stale_processing()
    resumed = await crud.get_request(attempt2['request_id'])
    assert resumed['status'] == 'PENDING'
    assert resumed['request_id'] == current['external_operation_id']
    assert resumed['id'] in {row['id'] for row in await crud.list_actionable_requests()}
    await runner.tick()
    waiting = await production.get_job(job['id'])
    assert waiting['status'] == 'WAITING_CONNECTION' and waiting['error'] == workflow.VERIFYING

    # The reconnected worker adopts the already-finished remote result.
    await processor._process_one(resumed)
    assert len(flow.videos) == 1                     # zero new generation spend
    assert len(flow.polls) == polls_before + 1       # one verification poll, no submit
    assert flow.polls[-1][0]['operation']['name'] == resumed['request_id']

    # The original Run All target (FINAL) continues without a new submission.
    await runner.tick()
    final = await production.get_job(job['id'])
    assert final['status'] == 'FINALIZING'
    assert final['execution_target'] == 'FINAL'
    assert all(c['status'] == 'COMPLETED' for c in final['clips'])
    assert sum(bool(a['canonical_at']) for a in final['attempts'] if a['clip_id']) == 2
    assert len(await requests(job)) == 3             # 1 image + 2 clips; no duplicates


async def test_stalled_clip_waits_for_reconnect_then_resumes_without_run_all(setup):
    """Disconnected at restart: no pickup while offline; reconnection wakes the
    existing request automatically; repeated reconnects/sweeps stay idempotent."""
    client, flow, runner = setup
    job = await image_done(setup, count=1)
    clip, attempt = await make_processing(job)
    await runner.tick()

    flow.connected = False
    await schema.close_db()
    await schema.init_db()
    await processor.WorkerController()._cleanup_stale_processing()
    await runner.tick()
    waiting = await production.get_job(job['id'])
    assert waiting['status'] == 'WAITING_CONNECTION' and waiting['error'] == workflow.VERIFYING
    assert flow.videos == [] and flow.polls == []    # nothing happens while offline

    # Reconnect: no Run All, no operator click; the persisted request resumes.
    flow.connected = True
    resumed = await crud.get_request(attempt['request_id'])
    await processor._process_one(resumed)
    await processor.WorkerController()._cleanup_stale_processing()  # repeated sweep
    await runner.tick()
    await runner.tick()                                            # repeated reconcile
    final = await production.get_job(job['id'])
    assert final['status'] == 'FINALIZING'
    assert len(flow.videos) == 0 and len(flow.polls) == 1
    assert len(await requests(job)) == 2
    attempts = [a for a in final['attempts'] if a['clip_id'] == clip['id']]
    assert len(attempts) == 1
    assert sum(bool(a['canonical_at']) for a in attempts) == 1


async def test_stalled_clip_provable_remote_failure_allows_exactly_one_retry(setup, monkeypatch):
    """A definitively failed remote operation becomes safely retryable: exactly
    one controlled exact-slot replacement, never an automatic blind respawn."""
    client, flow, runner = setup
    job = await image_done(setup, count=1)
    clip, attempt = await make_processing(job)
    await runner.tick()
    await processor.WorkerController()._cleanup_stale_processing()

    original_poll = flow.check_video_status

    async def failed_poll(ops, project_id=None):
        flow.polls.append(ops)
        flow.scopes.append(project_id)
        return {'data': {'operations': [{'operation': {'name': ops[0]['operation']['name']},
                                         'status': 'MEDIA_GENERATION_STATUS_FAILED'}]}}
    monkeypatch.setattr(flow, 'check_video_status', failed_poll)
    resumed = await crud.get_request(attempt['request_id'])
    await processor._process_one(resumed)
    await runner.tick()
    failed = await production.get_job(job['id'])
    assert failed['status'] == 'FAILED'
    assert next(c for c in failed['clips'] if c['id'] == clip['id'])['status'] == 'FAILED'
    assert flow.videos == []                         # verification spent nothing

    eligible, reason = await workflow.clip_retry_eligibility(job['id'], 1)
    assert eligible is True and reason is None
    first, second = await asyncio.gather(
        client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry'),
        client.post(f'/api/production/jobs/{job["id"]}/clips/1/retry'))
    assert sorted((first.status_code, second.status_code)) == [202, 409]

    monkeypatch.setattr(flow, 'check_video_status', original_poll)
    replacement = next(r for r in await requests(job) if r['status'] == 'PENDING')
    await processor._process_one(replacement)
    await runner.tick()
    final = await production.get_job(job['id'])
    assert final['status'] == 'FINALIZING'
    assert len(flow.videos) == 1                     # exactly one controlled retry
    lineage = [a for a in final['attempts'] if a['clip_id'] == clip['id']]
    assert len(lineage) == 2
    assert sum(bool(a['canonical_at']) for a in lineage) == 1


async def test_unacknowledged_submission_stays_fail_closed_after_restart(setup):
    """Dispatched but never acknowledged (no remote op id): genuinely unknowable,
    so the job stays fail-closed with an explicit verification state — it is not
    labelled a connection problem and nothing is retried automatically."""
    client, flow, runner = setup
    job = await image_done(setup, count=1)
    clip, attempt = await make_processing(job)
    async with schema._db_lock:
        db = await schema.get_db()
        await db.execute('UPDATE request SET request_id=NULL WHERE id=?', (attempt['request_id'],))
        await db.commit()
    await processor.WorkerController()._cleanup_stale_processing()
    await runner.tick()
    saved = await production.get_job(job['id'])
    assert saved['status'] == 'WAITING_CONNECTION'
    assert saved['error'] == workflow.UNKNOWN
    assert attempt['request_id'] not in {r['id'] for r in await crud.list_actionable_requests()}
    assert await workflow.claim_generation(attempt['request_id']) is False
    eligible, _ = await workflow.clip_retry_eligibility(job['id'], 1)
    assert eligible is False
    assert flow.videos == [] and flow.polls == []


async def test_stalled_recovery_never_adopts_across_jobs(setup):
    """Reconciling one job's operation must not touch another job's stalled clip."""
    client, flow, runner = setup
    job_a = await image_done(setup, count=1)
    job_b = await image_done(setup, count=1)
    clip_b, attempt_b = await make_processing(job_b)
    _, attempt_a = await make_processing(job_a)
    await runner.tick()
    await processor.WorkerController()._cleanup_stale_processing()

    resumed = await crud.get_request(attempt_a['request_id'])
    await processor._process_one(resumed)
    await runner.tick()
    a = await production.get_job(job_a['id'])
    b = await production.get_job(job_b['id'])
    assert a['status'] == 'FINALIZING'
    assert len(flow.polls) == 1
    b_clip = next(c for c in b['clips'] if c['id'] == clip_b['id'])
    assert b_clip['status'] != 'COMPLETED' and b_clip['output_asset_id'] is None
    b_attempt = next(x for x in b['attempts'] if x['id'] == attempt_b['id'])
    assert b_attempt['status'] != 'COMPLETED' and not b_attempt['canonical_at']
    assert b['status'] == 'WAITING_CONNECTION' and b['error'] == workflow.VERIFYING
