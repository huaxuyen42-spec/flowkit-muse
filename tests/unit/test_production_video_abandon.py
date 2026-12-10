from datetime import datetime, timedelta, timezone
import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agent.db import crud, production, schema
from agent.db import production_auto_retry as retry, production_phased_video as videos
from agent.db import production_workflow as workflow
from agent.sdk.services import operations
from agent.services import flow_batch as fb
from agent.services import production_evidence as evidence
from agent.services.flow_client import FlowClient
from agent.worker import processor
from tests.unit.test_production_auto_retry import (  # noqa: F401
    phased, database, client, setup_clips,
)


@pytest.mark.parametrize('case', ['replace', 'exhausted', 'success_before_abandon'])
async def test_worker_retires_before_replacement_or_saves_historical(phased, monkeypatch, clock, case):
    _, flow, _, batch = await setup_clips(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]
    clip = group['clips'][0]
    job_id = group['job_id']
    await retry.save_config(batch['id'], video_enabled=True, max_attempts=1)
    await videos.change(batch['id'], job_id, clip['clip_id'], None, regenerate=True)
    rid = (await production.get_job(job_id))['clips'][0]['current_request_id']
    if case == 'exhausted':
        await workflow.generation_failure(rid, {'error': 'Operation failed'})
        retry.reset_pacing()
        await retry.scan(force=True)
        rid = (await production.get_job(job_id))['clips'][0]['current_request_id']

    worker = processor.WorkerController()
    worker._rate_limiter = processor.APIRateLimiter(5, 0)
    operation_id = str(uuid4())
    media_id = str(uuid4())
    flows = []
    polls = []

    async def only_one():
        async with schema._db_lock:
            db = await schema.get_db()
            row = await production._one(db, '''SELECT count(*) n FROM request r
                JOIN production_attempt a ON a.request_id=r.id WHERE a.clip_id=? AND r.status='PROCESSING' ''',
                                        (clip['clip_id'],))
        assert row['n'] == 1

    async def generate(**kwargs):
        flows.append(kwargs)
        await only_one()
        if len(flows) > 1:
            assert rid not in worker._active_ids
            job = await production.get_job(job_id)
            assert next(a for a in job['attempts'] if a['request_id'] == rid)['abandoned_at']
            return {'error': 'Operation failed'}
        return {'data': {'operations': [{'operation': {'name': operation_id},
                                         'status': 'MEDIA_GENERATION_STATUS_PENDING'}]}}

    async def poll(ops, project_id=None):
        await only_one()
        polls.append(ops[0]['operation']['name'])
        if len(polls) == 1:
            clock.advance(119)
        else:
            assert len(polls) == 2
            assert (await crud.get_request(rid))['status'] == 'PROCESSING'
            retry.reset_pacing()
            await retry.scan(force=True)
            assert (await production.get_job(job_id))['clips'][0]['current_request_id'] == rid
            clock.advance(1)
            if case == 'success_before_abandon':
                return {'data': {'operations': [{'operation': {'name': operation_id, 'metadata': {
                    'video': {'mediaId': media_id, 'fifeUrl': f'https://example.com/{media_id}'}}},
                    'status': 'MEDIA_GENERATION_STATUS_SUCCESSFUL'}]}}
        return {'data': {'operations': [{**ops[0], 'media_not_found': True}]}}

    monkeypatch.setattr(flow, 'generate_video', generate)
    monkeypatch.setattr(flow, 'check_video_status', poll)
    worker._active_ids.add(rid)
    await asyncio.wait_for(worker._run_one(await crud.get_request(rid)), timeout=3)
    assert worker.active_count == 0 and len(flows) == 1 and polls == [operation_id] * 2
    job = await production.get_job(job_id)
    old = next(a for a in job['attempts'] if a['request_id'] == rid)
    assert old['external_operation_id'] == operation_id
    review = (await videos.review(batch['id']))['groups'][0]['clips'][0]
    assert review['selected_asset_id'] == clip['selected_asset_id']
    if case == 'success_before_abandon':
        assert old['status'] == 'COMPLETED' and old['historical_result'] and not old['abandoned_at']
        assert any(v['status'] == 'READY' and v['historical'] for v in review['versions'])
        await workflow.reconcile(job_id, connected=True, batch=True, effective_prompts=[])
        assert (await production.get_job(job_id))['clips'][0]['output_asset_id'] == clip['selected_asset_id']
    else:
        assert old['status'] == 'FAILED' and old['abandoned_at']
        assert old['abandon_reason'] == 'MEDIA_NOT_FOUND' and old['abandon_after_seconds'] == 120
        assert not await workflow.claim_generation(rid)
        assert await workflow.recover_generation(await crud.get_request(rid))
        assert review['status'] == 'ABANDONED'
        assert review['abandoned']['operation_id'] == operation_id

    retry.reset_pacing()
    await retry.scan(force=True)
    current = (await production.get_job(job_id))['clips'][0]['current_request_id']
    if case != 'replace':
        assert current == rid
        return
    assert current != rid
    assert not await workflow.claim_generation(current, active_request_ids={rid})
    worker._active_ids.add(current)
    await asyncio.wait_for(worker._run_one(await crud.get_request(current)), timeout=3)
    assert len(flows) == 2 and worker.active_count == 0


@pytest.mark.parametrize('condition', ['one_missing', 'timeout', 'disconnect', 'retry_off'])
async def test_poll_does_not_retire_without_two_clean_rounds(monkeypatch, condition):
    from agent.db import production_video_abandon
    ticks = iter(range(40))
    monkeypatch.setattr(operations, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    monkeypatch.setattr(production_video_abandon, 'seconds_remaining',
                        AsyncMock(return_value=None if condition == 'retry_off' else -1))
    abandon = AsyncMock(return_value=True)
    monkeypatch.setattr(production_video_abandon, 'abandon', abandon)
    op = {'operation': {'name': str(uuid4())}, 'status': 'MEDIA_GENERATION_STATUS_PENDING'}
    confirmed = {'data': {'operations': [{**op, 'confirmed_media_missing': True}]}}

    async def poll(_, **kwargs):
        nonlocal rounds
        rounds += 1
        if rounds > 1:
            if condition == 'timeout':
                raise asyncio.TimeoutError()
            if condition == 'disconnect':
                return {'error': 'Extension not connected'}
            if condition == 'one_missing':
                return {'data': {'operations': [op]}}
        return confirmed

    rounds = 0
    result = await operations._poll_operations(type('Client', (), {'check_video_status': staticmethod(poll)})(),
                                              [op], timeout=8, request_id=str(uuid4()))
    assert result['error'].startswith('Polling timeout')
    abandon.assert_not_awaited()


async def test_two_media_not_found_polls_retire_with_unresolved_listing(monkeypatch):
    from agent.db import production_video_abandon
    ticks = iter(range(40))
    monkeypatch.setattr(operations, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)
    monkeypatch.setattr(production_video_abandon, 'seconds_remaining', AsyncMock(return_value=0))
    abandon = AsyncMock(return_value=True)
    monkeypatch.setattr(production_video_abandon, 'abandon', abandon)
    op = {'operation': {'name': str(uuid4())}, 'status': 'MEDIA_GENERATION_STATUS_PENDING'}
    rounds = 0

    async def poll(_, **kwargs):
        nonlocal rounds
        rounds += 1
        return {'data': {'operations': [{**op, 'media_not_found': True}]}}

    result = await operations._poll_operations(
        type('Client', (), {'check_video_status': staticmethod(poll)})(),
        [op], timeout=8, request_id=str(uuid4()))
    assert result == {'abandoned': True}
    assert rounds == 2
    abandon.assert_awaited_once()


@pytest.mark.parametrize('listing,expected_confirmed,expected_missing', [
    ({'status': 200, 'data': '', 'listingVerified': True}, True, False),
    ({'status': 200, 'data': ''}, False, True),
    ({'status': 200, 'data': 'unreadable', 'listingVerified': True}, False, True),
    ({'status': 502, 'error': 'Extension not connected'}, False, False),
    ({'status': 500, 'data': '', 'listingVerified': True}, False, False),
])
async def test_flow_adapter_marks_repeated_media_not_found_but_not_transport_errors(
        monkeypatch, listing, expected_confirmed, expected_missing):
    flow = FlowClient()
    operation_id, project = str(uuid4()), str(uuid4())
    complaint = [None] * 8 + [[fb.OUTCOME_COMPLAINT, [None, 'Media not found.']]]
    receipt = [None, 50, [[operation_id, project, None, None, None, complaint]]]

    async def send(_, params, **kwargs):
        if params['rpcid'] == fb.RPC_OPERATION:
            return {'status': 200, 'data': json.dumps([['wrb.fr', fb.RPC_OPERATION, json.dumps(receipt)]])}
        assert params['rpcid'] == fb.RPC_PROJECT_MEDIA
        return listing

    monkeypatch.setattr(flow, '_send', send)
    result = await flow.check_video_status([{'operation': {'name': operation_id}}], project_id=project)
    operation = result['data']['operations'][0]
    assert bool(operation.get('confirmed_media_missing')) is expected_confirmed
    assert bool(operation.get('media_not_found')) is expected_missing


@pytest.mark.parametrize('enabled,proof,prequeued', [
    (True, 'verified', True), (True, 'verified', False),
    (False, 'verified', True), (True, 'legacy', True),
    (True, 'legacy_listing_error', True), (True, 'legacy_other_error', True),
    (True, 'interrupted', True), (True, 'timeout', True),
    (True, 'other_operation', True), (True, 'too_young', True),
])
async def test_unknown_retry_requires_consecutive_media_not_found(phased, database, monkeypatch, tmp_path,
                                                                  clock, enabled, proof, prequeued):
    _, flow, _, batch = await setup_clips(phased, monkeypatch)
    group = (await videos.review(batch['id']))['groups'][0]
    job_id, clip = group['job_id'], group['clips'][0]
    await videos.change(batch['id'], job_id, clip['clip_id'], None, regenerate=True)
    job = await production.get_job(job_id)
    old_rid = job['clips'][0]['current_request_id']
    assert await workflow.claim_generation(old_rid)
    await database.execute('UPDATE production_attempt SET submitted_at=? WHERE request_id=?',
                           (crud._now(), old_rid))
    await database.commit()
    op = str(uuid4())
    await crud.update_request(old_rid, request_id=op, status='FAILED', error_message=workflow.HOLD)
    old = next(a for a in job['attempts'] if a['request_id'] == old_rid)
    if prequeued:
        # Reproduce legacy Auto Retry: replacement was queued before retiring its predecessor.
        await videos.change(batch['id'], job_id, clip['clip_id'], None, regenerate=True)
        replacement = (await production.get_job(job_id))['clips'][0]['current_request_id']
        await database.execute('UPDATE production_attempt SET auto_retry=1 WHERE request_id=?', (replacement,))
        await database.commit()
    else:
        replacement = None

    monkeypatch.setattr(evidence, 'ROOT', tmp_path / 'evidence')
    token = evidence._context.set(dict(job_id=job_id, generation_request_id=old_rid,
                                      attempt_id=old['id'], operation_id=op))
    try:
        for _ in range(2):
            if proof in ('legacy', 'legacy_listing_error', 'legacy_other_error'):
                evidence.write('video_poll_start', operation_id=op)
                evidence.write('rpc_result', rpc='jwpduf', operation_id=op,
                               application_error_category=('TIMEOUT' if proof == 'legacy_other_error'
                                                           else 'MEDIA_NOT_FOUND'))
                evidence.write('rpc_result', rpc='Zzl0ze', operation_id=op,
                               http_status=502 if proof == 'legacy_listing_error' else 200,
                               classification=('TRANSPORT_ERROR' if proof == 'legacy_listing_error'
                                               else 'LISTING_UNRESOLVED'))
                evidence.write('video_poll_result', classification='POLL_UNCONFIRMED', operation_id=op)
            else:
                evidence.write('video_poll_start', operation_id=op)
                evidence.write('video_poll_result', classification='VERIFIED_MEDIA_MISSING',
                               operation_id=str(uuid4()) if proof == 'other_operation' else op)
        if proof == 'interrupted':
            evidence.write('video_poll_start', operation_id=op)
        elif proof == 'timeout':
            evidence.write('video_poll_start', operation_id=op)
            evidence.write('video_poll_result', classification='POLL_UNCONFIRMED', operation_id=op)
        evidence.write('worker_result', classification='OUTCOME_UNKNOWN', operation_id=op)
    finally:
        evidence._context.reset(token)
    await retry.save_config(batch['id'], video_enabled=enabled,
                            video_abandon_after_seconds=3600 if proof == 'too_young' else 120)
    clock.advance(121)
    if replacement:
        assert not await workflow.claim_generation(replacement)
    retry.reset_pacing()
    await retry.scan(force=True)
    job = await production.get_job(job_id)
    retired = next(a for a in job['attempts'] if a['request_id'] == old_rid)
    if enabled and proof == 'too_young':
        assert retired['abandoned_at'] is None
        assert (await crud.get_request(old_rid))['error_message'] == workflow.HOLD
        clock.advance(3601)
        retry.reset_pacing()
        await retry.scan(force=True)
        job = await production.get_job(job_id)
        retired = next(a for a in job['attempts'] if a['request_id'] == old_rid)

    if not (enabled and proof in ('verified', 'legacy', 'too_young')):
        assert retired['abandoned_at'] is None
        assert (await crud.get_request(old_rid))['error_message'] == workflow.HOLD
        if replacement:
            assert not await workflow.claim_generation(replacement)
        return

    from agent.db.production_video_abandon import UNKNOWN_REASON
    assert retired['abandon_reason'] == UNKNOWN_REASON and retired['external_operation_id'] == op
    current = job['clips'][0]['current_request_id']
    assert current != old_rid
    if replacement:
        assert current == replacement
    assert not await workflow.claim_generation(current, active_request_ids={old_rid})
    assert not await workflow.claim_generation(old_rid)
    async def submit(**kwargs):
        rows = await production._rows(database, '''SELECT r.id FROM request r
            JOIN production_attempt a ON a.request_id=r.id WHERE a.clip_id=? AND r.status='PROCESSING' ''',
                                      (clip['clip_id'],))
        assert [row['id'] for row in rows] == [current]
        return {'error': 'Operation failed'}

    send = AsyncMock(side_effect=submit)
    monkeypatch.setattr(flow, 'generate_video', send)
    worker = processor.WorkerController()
    worker._rate_limiter = processor.APIRateLimiter(5, 0)
    worker._active_ids.add(current)
    await worker._run_one(await crud.get_request(current))
    send.assert_awaited_once()
    assert worker.active_count == 0


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime.now(timezone.utc).replace(microsecond=0)

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz else cls.current.replace(tzinfo=None)

        @classmethod
        def advance(cls, seconds):
            cls.current += timedelta(seconds=seconds)

    monkeypatch.setattr(retry, 'datetime', Clock)
    monkeypatch.setattr(crud, '_now', lambda: Clock.current.strftime('%Y-%m-%dT%H:%M:%SZ'))
    return Clock

@pytest.mark.parametrize('prequeued', [False, True])
async def test_operator_confirmation_is_idempotent_and_reuses_retry_gates(phased, database, monkeypatch, prequeued):
    from agent.db import production_phased_pause as pause
    from tests.unit.test_production_phased import materialized, generate_all_images
    from tests.unit.test_production_phased_clips import advance

    client, flow, runner = phased
    batch = await materialized(client, 2, clip_prompts=['Lost', 'Running', 'Has video'])
    batch_id = batch['id']
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await runner.tick()  # Persist clip requests without running the fake worker.
    job = await production.get_job(batch['jobs'][0]['id'])
    lost, running, with_video = job['clips']
    old_rid = lost['current_request_id']
    operation_id = str(uuid4())
    await crud.update_request(old_rid, request_id=operation_id, status='FAILED', error_message=workflow.HOLD)
    await crud.update_request(running['current_request_id'], status='PROCESSING', error_message=workflow.HOLD)
    await crud.update_request(with_video['current_request_id'], status='FAILED', error_message=workflow.HOLD,
                              media_id=str(uuid4()))
    protected = (await production.get_job(batch['jobs'][1]['id']))['clips']
    selected = protected[0]
    selected_rid = selected['current_request_id']
    await crud.update_request(selected_rid, status='FAILED', error_message=workflow.HOLD)
    bystander = protected[1]['current_request_id']
    await crud.update_request(bystander, status='FAILED', error_message=workflow.HOLD)
    image_rid = next(a['request_id'] for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE')
    await crud.update_request(image_rid, status='FAILED', error_message=workflow.HOLD)
    await database.execute("UPDATE production_attempt SET status='FAILED' WHERE request_id IN (?,?,?,?,?)",
                           (old_rid, with_video['current_request_id'], selected_rid, bystander, image_rid))
    await database.execute('UPDATE production_clip SET output_asset_id=? WHERE id=?',
                           (next(a['output_asset_id'] for a in (await production.get_job(selected['job_id']))['attempts']
                                 if a['request_id'] == selected_rid), selected['id']))
    await database.commit()
    if prequeued:
        await videos.change(batch_id, job['id'], lost['id'], None, regenerate=True)
        queued = (await production.get_job(job['id']))['clips'][0]['current_request_id']
        await database.execute('UPDATE production_attempt SET auto_retry=1 WHERE request_id=?', (queued,))
        await database.commit()
    else:
        queued = old_rid
    await pause.save_state(batch_id, video_paused=True)
    await retry.save_config(batch_id, video_enabled=True, max_attempts=1)
    send = AsyncMock(return_value={'error': 'Operation failed'})
    monkeypatch.setattr(flow, 'generate_video', send)

    base = f'/api/production/input-batches/{batch_id}/phased/videos'
    assert set((await client.get(base)).json()['unknown_video_request_ids']) == {old_rid, bystander}
    excluded = [running['current_request_id'], with_video['current_request_id'], selected_rid, image_rid, str(uuid4())]
    body = {'confirm': True, 'request_ids': [old_rid, old_rid, *excluded]}
    assert (await client.post(f'{base}/confirm-lost', json={**body, 'confirm': False})).status_code == 422
    results = await asyncio.gather(*(client.post(f'{base}/confirm-lost', json=body) for _ in range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert sorted(len(r.json()['abandoned']) for r in results) == [0, 1]
    assert {tuple(r.json()['abandoned']) for r in results} == {(), (old_rid,)}
    assert (await client.get(base)).json()['unknown_video_request_ids'] == [bystander]
    for rid in [*excluded[:-1], bystander]:
        assert (await crud.get_request(rid))['error_message'] == workflow.HOLD
    from agent.db.production_video_abandon import OPERATOR_REASON
    after = await production.get_job(job['id'])
    old = next(a for a in after['attempts'] if a['request_id'] == old_rid)
    assert old['external_operation_id'] == operation_id and old['abandon_reason'] == OPERATOR_REASON
    assert old['abandoned_at'] and old['abandon_after_seconds'] is None
    assert after['clips'][0]['current_request_id'] == queued
    retry.reset_pacing()
    await retry.scan(force=True)
    assert not await workflow.claim_generation(queued)
    send.assert_not_awaited()

    await pause.save_state(batch_id, video_paused=False)
    await retry.scan(force=True)
    after = await production.get_job(job['id'])
    current = after['clips'][0]['current_request_id']
    assert (current == queued) == prequeued
    assert sum(a['auto_retry'] for a in after['attempts'] if a['clip_id'] == lost['id']) == 1
    assert not await workflow.claim_generation(current, active_request_ids={old_rid})
    assert not await workflow.claim_generation(old_rid)
    await processor._process_one(await crud.get_request(current), {}, {})
    send.assert_awaited_once()
    retry.reset_pacing()
    await retry.scan(force=True)
    assert (await production.get_job(job['id']))['clips'][0]['current_request_id'] == current
