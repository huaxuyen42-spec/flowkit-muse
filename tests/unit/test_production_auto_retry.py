"""Auto Retry for phased image/video management: config persistence, eligibility,
UNKNOWN aging, pacing and reuse of the manual regenerate paths. No live Flow."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from agent.db import crud, production, schema
from agent.db import production_auto_retry as auto_retry
from agent.db import production_phased as images
from agent.db import production_phased_video as videos
from agent.db import production_workflow as workflow
from agent.services.flow_client import FlowClient
from tests.unit.test_production_phased import (  # noqa: F401
    client, database, phased, materialized, generate_all_images, all_requests)
from tests.unit.test_production_input import _settle
from tests.unit.test_production_phased_pause import IMAGE_MODES


async def _enabled_video(batch_id, **overrides):
    values = dict(video_enabled=True, max_attempts=5, interval_seconds=30)
    values.update(overrides)
    return await auto_retry.save_config(batch_id, **values)


async def test_config_defaults_validation_and_restart_persistence(phased):
    client, flow, runner = phased
    batch = await materialized(client, 1)
    base = f"/api/production/input-batches/{batch['id']}/phased/auto-retry"
    got = (await client.get(base)).json()
    assert got == {'batch_id': batch['id'], 'image_enabled': False, 'video_enabled': False,
                   'max_attempts': 5, 'interval_seconds': 30}
    saved = (await client.put(base, json={'image_enabled': True, 'video_enabled': False,
                                          'max_attempts': 3, 'interval_seconds': 45})).json()
    assert saved['image_enabled'] is True and saved['max_attempts'] == 3 and saved['interval_seconds'] == 45
    body = {'image_enabled': True, 'video_enabled': False, 'max_attempts': 3, 'interval_seconds': 45}
    assert (await client.put(base, json=body)).status_code == 200
    assert (await client.put(base, json={**body, 'max_attempts': 0})).status_code == 422
    assert (await client.put(base, json={**body, 'interval_seconds': 1})).status_code == 422
    assert (await client.get('/api/production/input-batches/00000000-0000-4000-8000-000000000000/phased/auto-retry')).status_code == 404
    await schema.close_db()  # simulated backend restart: the row must survive
    kept = (await client.get(base)).json()
    assert kept['image_enabled'] is True and kept['max_attempts'] == 3 and kept['interval_seconds'] == 45


async def test_video_auto_retry_success_stops_and_keeps_history(phased, monkeypatch):
    client, flow, runner, batch = await setup_clips(phased, monkeypatch)
    state = await videos.review(batch['id'])
    group = state['groups'][0]
    clip = group['clips'][0]
    selected_before = clip['selected_asset_id']
    original = flow.generate_video

    async def fail(**kw):
        return {'error': 'Operation failed'}
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    monkeypatch.setattr(flow, 'generate_video', fail)
    await _settle(runner, batch['jobs'])
    failed = next(c for g in (await videos.review(batch['id']))['groups'] for c in g['clips'] if c['clip_id'] == clip['clip_id'])
    assert failed['status'] == 'FAILED' and failed['selected_asset_id'] == selected_before

    await _enabled_video(batch['id'])
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job(group['job_id'])
    attempts = [a for a in job['attempts'] if a['clip_id'] == clip['clip_id']]
    assert [a['auto_retry'] for a in attempts] == [0, 0, 1]

    # Pacing: another allowed scan within the interval submits nothing more.
    auto_retry._last_scan = 0.0
    await auto_retry.scan()
    assert len([a for a in (await production.get_job(group['job_id']))['attempts']
                if a['clip_id'] == clip['clip_id'] and a['auto_retry']]) == 1

    # The auto attempt is an ordinary queued request: the worker settles it.
    monkeypatch.setattr(flow, 'generate_video', original)
    await _settle(runner, batch['jobs'])
    after = next(c for g in (await videos.review(batch['id']))['groups'] for c in g['clips'] if c['clip_id'] == clip['clip_id'])
    assert after['status'] == 'READY' and after['auto_count'] == 1
    assert after['selected_asset_id'] and after['selected_asset_id'] != selected_before

    # Success stops Auto Retry even with pacing bypassed.
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert len([a for a in (await production.get_job(group['job_id']))['attempts']
                if a['clip_id'] == clip['clip_id'] and a['auto_retry']]) == 1
    # The failed manual version and the original selection survive as history.
    assert len(after['versions']) == 3
    assert after['versions'][0]['status'] == 'READY' and after['versions'][1]['status'] == 'FAILED'


async def test_video_auto_retry_exhausts_at_max_without_overwriting(phased, monkeypatch):
    client, flow, runner, batch = await setup_clips(phased, monkeypatch)
    state = await videos.review(batch['id'])
    group = state['groups'][0]
    clip = group['clips'][0]
    selected_before = clip['selected_asset_id']

    async def fail(**kw):
        return {'error': 'Operation failed'}
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    monkeypatch.setattr(flow, 'generate_video', fail)
    await _settle(runner, batch['jobs'])

    await _enabled_video(batch['id'], max_attempts=2)
    for _ in range(2):
        auto_retry.reset_pacing()
        await auto_retry.scan(force=True)
        await _settle(runner, batch['jobs'])
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job(group['job_id'])
    assert len([a for a in job['attempts'] if a['clip_id'] == clip['clip_id'] and a['auto_retry']]) == 2
    exhausted = next(c for g in (await videos.review(batch['id']))['groups'] for c in g['clips'] if c['clip_id'] == clip['clip_id'])
    assert exhausted['auto_count'] == 2 and exhausted['status'] == 'FAILED'
    assert exhausted['selected_asset_id'] == selected_before  # never overwritten


async def test_video_auto_retry_off_or_active_request_blocks(phased, monkeypatch):
    client, flow, runner, batch = await setup_clips(phased, monkeypatch)
    state = await videos.review(batch['id'])
    group = state['groups'][0]
    clip = group['clips'][0]
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)

    # Toggle stays OFF: nothing is submitted even though a request is unfinished.
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert not [a for a in (await production.get_job(group['job_id']))['attempts'] if a.get('auto_retry')]

    # ON now, but the clip still has an active (pending) request: no duplicate.
    await _enabled_video(batch['id'])
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert not [a for a in (await production.get_job(group['job_id']))['attempts'] if a.get('auto_retry')]

    # The pending request settles successfully: a successful clip is never retried.
    await _settle(runner, batch['jobs'])
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert not [a for a in (await production.get_job(group['job_id']))['attempts'] if a.get('auto_retry')]


async def test_unknown_never_auto_retries_without_reconciliation(phased, database, monkeypatch):
    """§2: age is not evidence. An open/unresolved send blocks Auto Retry until
    its own result (or an explicit hold decision) settles the slot."""
    client, flow, runner, batch = await setup_clips(phased, monkeypatch)
    state = await videos.review(batch['id'])
    group = state['groups'][0]
    clip = group['clips'][0]
    await videos.change(batch['id'], group['job_id'], clip['clip_id'], clip['selected_asset_id'], regenerate=True)
    req = next(r for r in await all_requests(batch['jobs']) if r['status'] == 'PENDING')
    # Simulate an UNKNOWN result: dispatched, then held in verification.
    await crud.update_request(req['id'], status='PROCESSING', error_message=workflow.VERIFYING)
    now = datetime.now(timezone.utc)
    await database.execute('UPDATE production_attempt SET dispatched_at=? WHERE request_id=?',
                           (now.isoformat(), req['id']))
    await database.commit()
    await _enabled_video(batch['id'])

    # Young UNKNOWN (<120s since dispatch): no retry.
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert not [a for a in (await production.get_job(group['job_id']))['attempts'] if a.get('auto_retry')]

    # Aged UNKNOWN (dispatched 130s ago) is still unproven: no retry either.
    await database.execute('UPDATE production_attempt SET dispatched_at=? WHERE request_id=?',
                           ((now - timedelta(seconds=130)).isoformat(), req['id']))
    await database.commit()
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert not [a for a in (await production.get_job(group['job_id']))['attempts'] if a.get('auto_retry')]
    assert (await crud.get_request(req['id']))['error_message'] == workflow.VERIFYING

    # Its own late result settles the slot; Auto Retry still never duplicates it.
    assert await workflow.generation_success(req['id'], '20000000-0000-4000-8000-000000000099',
                                             'https://example.com/late') is True
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert not [a for a in (await production.get_job(group['job_id']))['attempts'] if a.get('auto_retry')]


async def test_image_auto_retry_reuses_gates_and_keeps_versions(phased, monkeypatch):
    client, flow, runner = phased
    monkeypatch.setattr(FlowClient, 'connected', property(lambda self: True))
    batch = await materialized(client, 1)
    await generate_all_images(runner, batch)
    job_id = batch['jobs'][0]['id']
    review = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()
    entry = review['items'][0]
    assert entry['image_state'] == 'READY'
    ready_asset = entry['selected_asset_id']

    # A failed new version: the manual image regenerate path with a failing flow.
    # 'Operation failed' is the production definitive-failure wording; anything
    # else falls into bounded verification instead of a terminal FAILED.
    original = flow.generate_images

    async def fail(**kw):
        return {'error': 'Operation failed'}
    await images.regenerate_image(batch['id'], job_id, entry['current_asset_id'])
    monkeypatch.setattr(flow, 'generate_images', fail)
    await _settle(runner, batch['jobs'])
    await runner.tick()
    monkeypatch.setattr(flow, 'generate_images', original)
    failed_review = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()
    failed_entry = failed_review['items'][0]
    assert failed_entry['image_state'] == 'FAILED'
    assert failed_entry['versions'][0]['status'] == 'READY' and failed_entry['versions'][0]['asset_id'] == ready_asset

    await auto_retry.save_config(batch['id'], image_enabled=True)
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    job = await production.get_job(job_id)
    assert [a['auto_retry'] for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'] == [0, 0, 1]
    await _settle(runner, batch['jobs'])
    recovered = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert recovered['image_state'] == 'READY' and recovered['auto_count'] == 1
    assert recovered['versions'][0]['status'] == 'READY'  # the original READY version survives

    # Once clips have started, the frozen-image gate keeps refusing auto retries.
    from tests.unit.test_production_phased_clips import advance
    await advance(client, batch)
    monkeypatch.setattr(flow, 'generate_images', fail)
    async def fail_video(**kw):
        return {'error': 'Operation failed'}
    monkeypatch.setattr(flow, 'generate_video', fail_video)
    # Force a failing latest image version is impossible after advance (gate);
    # instead assert the gate itself keeps the item ineligible.
    async with schema._db_lock:
        db = await schema.get_db()
        job_now = await production._get_job(db, job_id)
        versions = await images._image_versions(db, job_now)
        block = images._regenerate_block(job_now, versions, None)
    assert block  # clips started: image regeneration stays refused
    assert not auto_retry.item_eligible(versions, 5, block_reason=block)


async def setup_clips(phased, monkeypatch):
    """Clips-ready batch: images generated, advanced to the clip phase, settled."""
    from agent.sdk.services import operations
    monkeypatch.setattr(operations, 'VIDEO_POLL_INTERVAL', 0)

    async def live_target(self, project_id, persisted=None):
        return dict(project_id=project_id, account_path='/u/2', tab_id=99,
                    connection_id='bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee')
    monkeypatch.setattr(FlowClient, 'manual_regenerate_target', live_target)
    client, flow, runner = phased
    from tests.unit.test_production_phased_clips import advance
    batch = await materialized(client, 2, clip_prompts=['A', 'B', 'C'])
    await generate_all_images(runner, batch)
    await advance(client, batch)
    await _settle(runner, batch['jobs'])
    return client, flow, runner, batch


async def test_real_flow_error_classification_feeds_auto_retry(phased, database, monkeypatch):
    """The REAL production failure routing (processor sends owned requests to
    workflow.generation_failure) classifies Google Flow errors so Auto Retry can
    act: an unmatched error like 'Image generation failed' fails closed with the
    HOLD marker (UNKNOWN version, blocked from a duplicate send), the definitive
    'Operation failed' fails immediately and is retryable, and captcha stays with
    the internal wait (never retried by Auto Retry)."""
    client, flow, runner = phased
    monkeypatch.setattr(FlowClient, 'connected', property(lambda self: True))
    batch = await materialized(client, 2)
    await generate_all_images(runner, batch)

    async def versions_of(job_id):
        async with schema._db_lock:
            db = await schema.get_db()
            return await images._image_versions(db, await production._get_job(db, job_id))

    # 1) Real unmatched Google error → fails closed HOLD → UNKNOWN → 120s window.
    stuck_job = batch['jobs'][0]['id']
    entry = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    await images.regenerate_image(batch['id'], stuck_job, entry['current_asset_id'])
    attempt = [a for a in (await production.get_job(stuck_job))['attempts']
               if a['stage'] == 'GENERATING_IMAGE'][-1]
    await workflow.generation_failure(attempt['request_id'], {'error': 'Image generation failed'})
    req = await crud.get_request(attempt['request_id'])
    assert req['status'] == 'FAILED' and req['error_message'].startswith(workflow.HOLD)
    versions = await versions_of(stuck_job)
    assert versions[-1]['status'] == 'UNKNOWN'
    assert not auto_retry.item_eligible(versions, 5)  # no dispatch evidence yet: wait
    now = datetime.now(timezone.utc)
    await database.execute('UPDATE production_attempt SET dispatched_at=? WHERE request_id=?',
                           ((now - timedelta(seconds=130)).isoformat(), attempt['request_id']))
    await database.commit()
    versions = await versions_of(stuck_job)
    await auto_retry.save_config(batch['id'], image_enabled=True)
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    # Aged but still unresolved: the guard refuses a duplicate paid render.
    assert [a['auto_retry'] for a in (await production.get_job(stuck_job))['attempts']
            if a['stage'] == 'GENERATING_IMAGE'] == [0, 0]

    # 2) Definitive 'Operation failed' → terminal FAILED without HOLD → retryable
    #    immediately (no 120s wait for a proven failure).
    ok_job = batch['jobs'][1]['id']
    entry2 = next(i for i in (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items']
                  if i['job_id'] == ok_job)
    await images.regenerate_image(batch['id'], ok_job, entry2['current_asset_id'])
    attempt2 = [a for a in (await production.get_job(ok_job))['attempts']
                if a['stage'] == 'GENERATING_IMAGE'][-1]
    await workflow.generation_failure(attempt2['request_id'], {'error': 'Operation failed'})
    req2 = await crud.get_request(attempt2['request_id'])
    assert req2['status'] == 'FAILED' and not req2['error_message'].startswith(workflow.HOLD)
    versions2 = await versions_of(ok_job)
    assert versions2[-1]['status'] == 'FAILED' and auto_retry.item_eligible(versions2, 5)

    # 3) Captcha stays with the internal connection wait: the request is PENDING,
    #    the version is GENERATING and Auto Retry must not touch it.
    attempt3 = [a for a in (await production.get_job(ok_job))['attempts']
                if a['stage'] == 'GENERATING_IMAGE'][-1]
    await database.execute('UPDATE production_attempt SET status=\'PROCESSING\', dispatched_at=? WHERE id=?',
                           (now.isoformat(), attempt3['id']))
    await database.commit()
    await workflow.generation_failure(attempt3['request_id'], {'error': 'captcha_failed before send'})
    req3 = await crud.get_request(attempt3['request_id'])
    assert req3['status'] == 'PENDING'
    versions3 = await versions_of(ok_job)
    assert versions3[-1]['status'] == 'GENERATING' and not auto_retry.item_eligible(versions3, 5)


async def test_unresolved_attempt_blocks_next_manual_version_until_reconciled(phased, monkeypatch):
    """Production incident (batch ee1b03c2): a failed image regeneration whose
    attempt row was never consumed left the attempt open. §2 now holds the slot
    instead of re-sending (no duplicate paid render); the operator's own result
    reconciliation settles it, and only then may a new version be queued."""
    client, flow, runner = phased
    monkeypatch.setattr(FlowClient, 'connected', property(lambda self: True))
    batch = await materialized(client, 1)
    await generate_all_images(runner, batch)
    job_id = batch['jobs'][0]['id']
    entry = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    ready_asset = entry['selected_asset_id']

    # Click 1: the new version's request fails with an unproven outcome (HOLD)
    # and NOTHING consumes the attempt row — the incident shape.
    await images.regenerate_image(batch['id'], job_id, entry['current_asset_id'])
    attempt2 = [a for a in (await production.get_job(job_id))['attempts']
                if a['stage'] == 'GENERATING_IMAGE'][-1]
    await workflow.generation_failure(attempt2['request_id'], {'error': 'Image generation failed'})
    job = await production.get_job(job_id)
    assert [a['status'] for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'] == ['COMPLETED', 'PENDING']
    stuck = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert stuck['versions'][-1]['status'] == 'UNKNOWN'  # what the operator saw

    # Click 2 is refused: no second paid render while the first outcome is unknown.
    with pytest.raises(images.PhasedError, match='chưa được xác định'):
        await images.regenerate_image(batch['id'], job_id, stuck['current_asset_id'])
    job = await production.get_job(job_id)
    assert [a['status'] for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'] == ['COMPLETED', 'PENDING']

    # The old send's own result lands: it settles the slot and the READY version
    # becomes the selection; the original version survives as history.
    assert await workflow.generation_success(attempt2['request_id'],
                                             '20000000-0000-4000-8000-000000000099',
                                             'https://example.com/recovered') is True
    final = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    assert [v['status'] for v in final['versions']] == ['READY', 'READY']
    assert final['image_state'] == 'READY' and final['selected_asset_id'] != ready_asset

    # Proven outcome → the next explicit version is allowed again.
    await images.regenerate_image(batch['id'], job_id, final['current_asset_id'])
    job = await production.get_job(job_id)
    assert [a['status'] for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1] == 'PENDING'


def test_aged_unknown_then_later_quota_is_never_auto_retried():
    # §2: the newer quota row is a definitive non-render, but the earlier send is
    # still unproven; Auto Retry must not answer it with another paid render.
    old = {"status": "UNKNOWN",
           "_attempt": {"attempt_number": 1, "dispatched_at": "2026-01-01T00:00:00Z"},
           "_request": {"error_message": "PRODUCTION_OUTCOME_UNKNOWN"}}
    new = {"status": "FAILED",
           "_attempt": {"attempt_number": 2, "dispatched_at": "2026-01-01T00:10:00Z"},
           "_request": {"error_message":
                        "PRODUCTION_QUOTA_REJECTED: PUBLIC_ERROR_USER_QUOTA_REACHED"}}
    assert not auto_retry.item_eligible([old, new], 5)


async def test_image_regenerate_routes_current_connection_and_dispatches(phased, database, monkeypatch):
    """Incident (batch ee1b03c2): after an extension reconnect the job's frozen
    flow_target points at a dead connection, and REGENERATE_IMAGE used to fall
    back to it — FLOW_TARGET_CONNECTION_MISMATCH before any RPC, then a silent
    HOLD. The click now pins the CURRENT runtime target on its candidate asset
    (the manual-video mechanism), _process_one routes image attempts through it,
    and a missing Flow tab refuses the click cleanly."""
    from agent.worker import processor
    client, flow, runner = phased
    fresh = dict(account_path='/u/2', tab_id=77,
                 connection_id='dddddddd-dddd-4eee-8fff-000000000001')

    async def fresh_target(self, project_id, persisted=None):
        return {**fresh, 'project_id': project_id}
    monkeypatch.setattr(FlowClient, 'manual_regenerate_target', fresh_target)
    batch = await materialized(client, 1)
    await generate_all_images(runner, batch)
    job_id = batch['jobs'][0]['id']
    # A dead frozen binding, as any extension reconnect leaves behind.
    stale = {**fresh, 'project_id': '11111111-1111-4111-8111-111111111111',
             'connection_id': 'dddddddd-dddd-4eee-8fff-00000000000d', 'tab_id': 1}
    await database.execute('UPDATE production_job SET flow_target=? WHERE id=?', (json.dumps(stale), job_id))
    await database.commit()
    entry = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    before = len(flow.images)

    # Click accepted; the candidate asset pins the CURRENT runtime target.
    await images.regenerate_image(batch['id'], job_id, entry['current_asset_id'])
    job = await production.get_job(job_id)
    attempt = [a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE'][-1]
    asset = next(a for a in job['assets'] if a['id'] == attempt['output_asset_id'])
    assert asset['metadata']['manual_regenerate_target']['connection_id'] == fresh['connection_id']
    rid = attempt['request_id']

    # The real worker path (writer leases → binding resolution → dispatch) runs
    # the request through to the transport even though the job binding is dead.
    await processor._process_one(await crud.get_request(rid))
    assert (await crud.get_request(rid))['status'] == 'COMPLETED'
    assert len(flow.images) == before + 1  # the generation RPC really happened

    # No valid Flow tab: the click refuses with the operator-visible reason and
    # creates no request/attempt.
    async def unavailable(self, project_id, persisted=None):
        raise ValueError('FLOW_TARGET_UNAVAILABLE: no eligible Flow tab')
    monkeypatch.setattr(FlowClient, 'manual_regenerate_target', unavailable)
    review = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    count_before = len([a for a in (await production.get_job(job_id))['attempts']
                        if a['stage'] == 'GENERATING_IMAGE'])
    with pytest.raises(images.PhasedError, match='FLOW_TARGET_UNAVAILABLE'):
        await images.regenerate_image(batch['id'], job_id, review['current_asset_id'])
    assert len([a for a in (await production.get_job(job_id))['attempts']
                if a['stage'] == 'GENERATING_IMAGE']) == count_before


async def test_queued_original_video_routes_fresh_connection_when_binding_dead(phased, database, monkeypatch):
    """Incident (batch ee1b03c2, 15:02Z): ORIGINAL queued GENERATE_VIDEO requests
    carried no per-request target, fell back to the job's frozen flow_target and
    were rejected instantly with FLOW_TARGET_CONNECTION_MISMATCH (before any
    RPC) after extension reconnects. A dead binding for the SAME project now
    resolves the current unique verified tab and adopts it onto the job; a
    binding recorded for ANOTHER project is held (never silently re-routed)."""
    from agent.worker import processor
    from tests.unit.test_production_phased_clips import advance
    client, flow, runner = phased
    batch = await materialized(client, 1, clip_prompts=['A'])
    await generate_all_images(runner, batch)
    job_id = batch['jobs'][0]['id']
    live = dict(flow.tabs[0]['binding'])
    # The persisted pair died with an extension reconnect: same project/account,
    # but the connection and tab no longer exist.
    stale = {**live, 'connection_id': 'dddddddd-dddd-4eee-8fff-00000000dead', 'tab_id': 1}
    await database.execute('UPDATE production_job SET flow_target=? WHERE id=?', (json.dumps(stale), job_id))
    await database.commit()
    await advance(client, batch)
    # Queue the ORIGINAL clip generation exactly as the reconciler does
    # (without dispatching it through the test orchestrator).
    async with workflow.transaction() as db:
        job = await production._get_job(db, job_id)
        clip = next(c for c in job['clips'] if c.get('flowkit_scene_id'))
        await workflow._queue(db, job, clip, 'GENERATING_CLIPS')
    job = await production.get_job(job_id)
    attempt = next(a for a in job['attempts'] if a['stage'] == 'GENERATING_CLIPS')
    rid = attempt['request_id']
    before = len(flow.videos)

    # The real worker path: dead job binding → verified same-project tab → RPC.
    await processor._process_one(await crud.get_request(rid))
    assert (await crud.get_request(rid))['status'] == 'COMPLETED'
    assert len(flow.videos) == before + 1  # the video RPC really happened
    # The verified tab is adopted onto the job (Production binding contract).
    row = await (await database.execute('SELECT flow_target FROM production_job WHERE id=?', (job_id,))).fetchone()
    assert json.loads(row['flow_target']) == live


@pytest.mark.parametrize('mode', IMAGE_MODES)
async def test_real_flow_error_classification_feeds_auto_retry(phased, database, monkeypatch, mode):
    """The REAL production failure routing (processor sends owned requests to
    workflow.generation_failure) classifies Google Flow errors so Auto Retry can
    act: an unmatched error like 'Image generation failed' fails closed with the
    HOLD marker (UNKNOWN version, retryable only after the deadline), the definitive
    'Operation failed' fails immediately and is retryable, and captcha stays with
    the internal wait (never retried by Auto Retry)."""
    client, flow, runner = phased
    monkeypatch.setattr(FlowClient, 'connected', property(lambda self: True))
    batch = await materialized(client, 2, **mode)
    await generate_all_images(runner, batch)

    async def versions_of(job_id):
        async with schema._db_lock:
            db = await schema.get_db()
            return await images._image_versions(db, await production._get_job(db, job_id))

    # 1) Real unmatched Google error → fails closed HOLD → UNKNOWN → 120s window.
    stuck_job = batch['jobs'][0]['id']
    entry = (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items'][0]
    await images.regenerate_image(batch['id'], stuck_job, entry['current_asset_id'])
    attempt = [a for a in (await production.get_job(stuck_job))['attempts']
               if a['stage'] == 'GENERATING_IMAGE'][-1]
    await workflow.generation_failure(attempt['request_id'], {'error': 'Image generation failed'})
    req = await crud.get_request(attempt['request_id'])
    assert req['status'] == 'FAILED' and req['error_message'].startswith(workflow.HOLD)
    versions = await versions_of(stuck_job)
    assert versions[-1]['status'] == 'UNKNOWN'
    assert not auto_retry.item_eligible(versions, 5)  # no dispatch evidence yet: wait
    await auto_retry.save_config(batch['id'], image_enabled=True)
    auto_retry.reset_pacing()
    await auto_retry.scan(force=True)
    assert [a['auto_retry'] for a in (await production.get_job(stuck_job))['attempts']
            if a['stage'] == 'GENERATING_IMAGE'] == [0, 0]
    now = datetime.now(timezone.utc)
    await database.execute('UPDATE production_attempt SET dispatched_at=? WHERE request_id=?',
                           ((now - timedelta(seconds=130)).isoformat(), attempt['request_id']))
    await database.commit()
    await auto_retry.scan(force=True)
    attempts = [a for a in (await production.get_job(stuck_job))['attempts']
                if a['stage'] == 'GENERATING_IMAGE']
    assert [a['auto_retry'] for a in attempts] == [0, 0, 1]
    assert attempts[-2]['superseded_by_attempt_id'] == attempts[-1]['id']
    assert (await crud.get_request(attempt['request_id']))['error_message'] == workflow.HOLD

    # 2) Definitive 'Operation failed' → terminal FAILED without HOLD → retryable
    #    immediately (no 120s wait for a proven failure).
    ok_job = batch['jobs'][1]['id']
    entry2 = next(i for i in (await client.get(f"/api/production/input-batches/{batch['id']}/phased/review")).json()['items']
                  if i['job_id'] == ok_job)
    await images.regenerate_image(batch['id'], ok_job, entry2['current_asset_id'])
    attempt2 = [a for a in (await production.get_job(ok_job))['attempts']
                if a['stage'] == 'GENERATING_IMAGE'][-1]
    await workflow.generation_failure(attempt2['request_id'], {'error': 'Operation failed'})
    req2 = await crud.get_request(attempt2['request_id'])
    assert req2['status'] == 'FAILED' and not req2['error_message'].startswith(workflow.HOLD)
    versions2 = await versions_of(ok_job)
    assert versions2[-1]['status'] == 'FAILED' and auto_retry.item_eligible(versions2, 5)

    # 3) Captcha stays with the internal connection wait: the request is PENDING,
    #    the version is GENERATING and Auto Retry must not touch it.
    attempt3 = [a for a in (await production.get_job(ok_job))['attempts']
                if a['stage'] == 'GENERATING_IMAGE'][-1]
    await database.execute('UPDATE production_attempt SET status=\'PROCESSING\', dispatched_at=? WHERE id=?',
                           (now.isoformat(), attempt3['id']))
    await database.commit()
    await workflow.generation_failure(attempt3['request_id'], {'error': 'captcha_failed before send'})
    req3 = await crud.get_request(attempt3['request_id'])
    assert req3['status'] == 'PENDING'
    versions3 = await versions_of(ok_job)
    assert versions3[-1]['status'] == 'GENERATING' and not auto_retry.item_eligible(versions3, 5)
