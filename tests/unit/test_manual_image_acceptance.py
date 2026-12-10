"""Real SQLite/HTTP/worker, no live Flow or Production database."""
import asyncio
import importlib
import os
import subprocess
import sys
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import httpx

from agent.db import crud, production, production_auto_retry, production_phased, production_workflow as workflow
from agent.services import manual_image_acceptance as mode, vids_adapter
from agent.worker import processor
from tests.unit.test_production_phased import (
    phased, client, database, materialized, generate_all_images, review,
)


@pytest.fixture(autouse=True)
def isolated_mode(monkeypatch):
    monkeypatch.setattr(mode, 'ENABLED', False)
    mode.reset_session()
    yield
    mode.reset_session()


async def unknown_fixture(phased, database):
    client, flow, runner = phased
    batch = await materialized(client, 1)
    await generate_all_images(runner, batch)
    item = (await review(client, batch))['items'][0]
    job = await production.get_job(item['job_id'])
    old = next(a for a in job['attempts'] if a['stage'] == 'GENERATING_IMAGE')
    await database.execute("UPDATE request SET status='FAILED',media_id=NULL,output_url=NULL,error_message=? WHERE id=?",
                           (workflow.HOLD, old['request_id']))
    await database.execute("UPDATE production_attempt SET status='FAILED',canonical_at=NULL WHERE id=?", (old['id'],))
    await database.execute("UPDATE production_asset SET status='FAILED',flow_media_id=NULL WHERE id=?", (old['output_asset_id'],))
    await database.execute("UPDATE production_job SET generated_image_asset_id=NULL,approved_image_asset_id=NULL,status='FAILED' WHERE id=?", (job['id'],))
    # Old work must neither run nor be rewritten by acceptance startup.
    stale = await crud.insert_request(database, 'REGENERATE_IMAGE', project_id=job['flowkit_project_id'],
                                      scene_id=job['clips'][0]['flowkit_scene_id'])
    video = await crud.insert_request(database, 'GENERATE_VIDEO', project_id=job['flowkit_project_id'],
                                      scene_id=job['clips'][0]['flowkit_scene_id'])
    await database.execute("UPDATE request SET status='PROCESSING' WHERE id=?", (video,))
    await database.commit()
    await production_auto_retry.save_config(batch['id'], image_enabled=True, video_enabled=True)
    return batch, job, old, stale, video


async def snapshot(db):
    return {table: [tuple(r) for r in await (await db.execute(f'SELECT * FROM {table} ORDER BY rowid')).fetchall()]
            for table in ('request', 'production_attempt', 'production_auto_retry', 'production_batch', 'production_job')}


async def retry(client, batch, job, accept=True):
    item = (await review(client, batch))['items'][0]
    return await client.post(f"/api/production/input-batches/{batch['id']}/phased/jobs/{job['id']}/image/regenerate",
                             json={'expected_asset_id': item['current_asset_id'], 'accept_unknown': accept})


def test_flag_is_exact_opt_in_and_process_fixed():
    for value, expected in [(None, 'False'), ('0', 'False'), ('true', 'False'), ('1', 'True')]:
        env = dict(os.environ)
        env.pop('FLOWKIT_MANUAL_IMAGE_ACCEPTANCE', None)
        if value is not None:
            env['FLOWKIT_MANUAL_IMAGE_ACCEPTANCE'] = value
        result = subprocess.check_output([sys.executable, '-B', '-c',
            "from agent.services.manual_image_acceptance import ENABLED; print(ENABLED)"], env=env, text=True)
        assert result.strip() == expected


async def test_lifespan_and_worker_hold_all_old_work(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    import agent.main as main
    monkeypatch.setattr(mode, 'ENABLED', True)
    before = await snapshot(database)
    controller = processor.WorkerController()
    monkeypatch.setattr(main, 'get_worker_controller', lambda: controller)
    monkeypatch.setattr(main, 'close_db', AsyncMock())
    production_start = AsyncMock(side_effect=AssertionError('orchestrator ran'))
    recovery = AsyncMock(side_effect=AssertionError('batch recovery ran'))
    auto_scan = AsyncMock(side_effect=AssertionError('auto scan ran'))
    vids_start = AsyncMock(side_effect=AssertionError('Vids background poller ran'))
    monkeypatch.setattr('agent.services.vids_background.VidsBackgroundPoller.start', vids_start)
    monkeypatch.setattr(main.ProductionOrchestrator, 'start', production_start)
    monkeypatch.setattr('agent.db.production_batch.recover_batches', recovery)
    monkeypatch.setattr(production_auto_retry, 'scan', auto_scan)
    ws_started, scanned = asyncio.Event(), asyncio.Event()

    async def fake_ws():
        ws_started.set()
        await asyncio.Future()

    original = crud.list_actionable_requests

    async def observe_queue(**kwargs):
        rows = await original(**kwargs)
        assert rows == []
        scanned.set()
        return rows

    monkeypatch.setattr(main, 'run_ws_server', fake_ws)
    monkeypatch.setattr(crud, 'list_actionable_requests', observe_queue)
    async with main.lifespan(main.app):
        await asyncio.wait_for(ws_started.wait(), 2)
        await asyncio.wait_for(scanned.wait(), 2)
        assert (await main.health())['manual_image_acceptance'] is True
        assert await workflow.claim_generation(stale) is False
        assert await workflow.claim_generation(video) is False
        assert await snapshot(database) == before
    production_start.assert_not_called()
    recovery.assert_not_called()
    auto_scan.assert_not_called()
    vids_start.assert_not_called()
    assert len(phased[1].images) == 1 and not phased[1].videos


async def test_confirmed_retry_dispatches_once_and_late_result_stays_historical(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    client, flow, runner = phased
    monkeypatch.setattr(mode, 'ENABLED', True)
    settings = (await snapshot(database))['production_auto_retry']
    before = await snapshot(database)
    assert (await retry(client, batch, job, False)).status_code == 409
    assert await snapshot(database) == before
    item = (await review(client, batch))['items'][0]
    body = {'expected_asset_id': item['current_asset_id'], 'accept_unknown': True}
    url = f"/api/production/input-batches/{batch['id']}/phased/jobs/{job['id']}/image/regenerate"
    responses = await asyncio.gather(client.post(url, json=body), client.post(url, json=body))
    assert sorted(r.status_code for r in responses) == [202, 409]
    queued = await crud.list_actionable_requests(limit=1)
    assert len(queued) == 1 and queued[0]['id'] not in (stale, video)
    new = (await production.get_job(job['id']))['attempts'][-1]
    assert new['id'] == mode._grants[queued[0]['id']]
    # Unprovenanced direct worker calls also hold without modifying history.
    for rid in (stale, video):
        await processor._process_one(await crud.get_request(rid))
        with pytest.raises(RuntimeError, match='no manual image acceptance permission'):
            await processor._dispatch(await crud.get_request(rid), 'HORIZONTAL')
    await asyncio.gather(processor._process_one(queued[0]), processor._process_one(queued[0]))
    assert len(flow.images) == 2 and not flow.videos
    assert not mode._grants
    assert (await crud.get_request(queued[0]['id']))['status'] == 'COMPLETED'
    assert await workflow.generation_success(old['request_id'], str(uuid4()), 'https://example.com/late.png') is False
    state = (await review(client, batch))['items'][0]
    assert state['selected_asset_id'] == new['output_asset_id']
    assert (await snapshot(database))['production_auto_retry'] == settings
    assert await crud.list_actionable_requests() == []


async def test_restart_drops_grants_and_normal_mode_keeps_queue(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    monkeypatch.setattr(mode, 'ENABLED', True)
    assert (await retry(phased[0], batch, job)).status_code == 202
    req = (await crud.list_actionable_requests())[0]
    before = await snapshot(database)
    # Module reload represents the fresh interpreter: no durable grants exist.
    monkeypatch.setenv('FLOWKIT_MANUAL_IMAGE_ACCEPTANCE', '1')
    importlib.reload(mode)
    assert not mode._grants
    assert await crud.list_actionable_requests() == []
    await processor._process_one(req)
    assert await snapshot(database) == before
    monkeypatch.setattr(mode, 'ENABLED', False)
    assert req['id'] in {r['id'] for r in await crud.list_actionable_requests(limit=100)}
    assert await snapshot(database) == before


async def test_no_grant_on_rollback_and_no_video_or_auto_provenance(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    monkeypatch.setattr(mode, 'ENABLED', True)
    before = await snapshot(database)
    original = production_phased._review
    monkeypatch.setattr(production_phased, '_review', AsyncMock(side_effect=RuntimeError('rollback')))
    item = (await original(database, batch['id']))['items'][0]
    with pytest.raises(RuntimeError, match='rollback'):
        await production_phased.regenerate_image(batch['id'], job['id'], item['current_asset_id'], accept_unknown=True)
    assert not mode._grants and await snapshot(database) == before
    monkeypatch.setattr(production_phased, '_review', original)
    assert (await retry(phased[0], batch, job)).status_code == 202
    req = (await crud.list_actionable_requests())[0]
    attempt_id = mode._grants[req['id']]
    await database.execute('UPDATE production_attempt SET auto_retry=1 WHERE id=?', (attempt_id,))
    await database.commit()
    assert await mode.allowed(database, req) is False
    mode.grant(video, attempt_id)
    assert await mode.allowed(database, await crud.get_request(video)) is False
    with pytest.raises(RuntimeError, match='Vids dispatch is disabled'):
        await vids_adapter.start_scheduler_scope(['pending-task'])
    with pytest.raises(RuntimeError, match='Vids dispatch is disabled'):
        await vids_adapter.submit_clip_task(attempt_id='x', job_id='x', prompt='x', profile_id='x',
            model='x', aspect_ratio='x', duration_sec=8, input_asset_id='x')


async def test_uncertain_dispatch_cannot_reuse_permission(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    monkeypatch.setattr(mode, 'ENABLED', True)
    assert (await retry(phased[0], batch, job)).status_code == 202
    req = (await crud.list_actionable_requests())[0]
    calls = []

    async def uncertain(**kwargs):
        calls.append(kwargs)
        raise TimeoutError('external outcome unknown')

    monkeypatch.setattr(phased[1], 'generate_images', uncertain)
    await processor._process_one(req)
    assert len(calls) == 1 and not mode._grants
    await processor._process_one(req)
    assert len(calls) == 1
    assert await crud.list_actionable_requests() == []


async def test_manual_target_refusal_does_not_grant_or_change_history(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    monkeypatch.setattr(mode, 'ENABLED', True)
    before = await snapshot(database)
    monkeypatch.setattr('agent.services.flow_client.FlowClient.manual_regenerate_target',
                        AsyncMock(side_effect=ValueError('FLOW_TARGET_NOT_FOUND')))
    assert (await retry(phased[0], batch, job)).status_code == 409
    assert not mode._grants and await snapshot(database) == before


async def test_normal_lifespan_keeps_existing_producers(database, monkeypatch):
    import agent.main as main
    from agent.db import production_batch
    events = {key: asyncio.Event() for key in ('worker', 'orchestrator', 'recovery', 'ws', 'vids')}

    def task(key):
        async def run(*args):
            events[key].set()
            await asyncio.Future()
        return run

    controller = processor.WorkerController()
    monkeypatch.setattr(main, 'init_db', AsyncMock())
    monkeypatch.setattr(main, 'close_db', AsyncMock())
    monkeypatch.setattr(main, 'get_worker_controller', lambda: controller)
    monkeypatch.setattr(controller, 'start', task('worker'))
    monkeypatch.setattr(main, 'run_ws_server', task('ws'))
    monkeypatch.setattr(main.ProductionOrchestrator, 'start', task('orchestrator'))
    monkeypatch.setattr(production_batch, 'recover_batches', task('recovery'))
    monkeypatch.setattr('agent.services.vids_background.VidsBackgroundPoller.start', task('vids'))
    async with main.lifespan(main.app):
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in events.values())), 2)
        assert (await main.health())['manual_image_acceptance'] is False


async def test_worker_runs_new_manual_request_without_old_queue_starvation(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    monkeypatch.setattr(mode, 'ENABLED', True)
    assert (await retry(phased[0], batch, job)).status_code == 202
    req = (await crud.list_actionable_requests())[0]
    controller = processor.WorkerController()
    controller._rate_limiter = processor.APIRateLimiter(1, 0)
    monkeypatch.setattr(processor, 'POLL_INTERVAL', 0.01)
    cleanup = AsyncMock(side_effect=AssertionError('old queue recovery ran'))
    scan = AsyncMock(side_effect=AssertionError('auto retry ran'))
    monkeypatch.setattr(controller, '_cleanup_stale_processing', cleanup)
    monkeypatch.setattr(production_auto_retry, 'scan', scan)
    done = asyncio.Event()
    original = controller._run_one

    async def complete(request):
        await original(request)
        controller.request_shutdown()
        done.set()

    monkeypatch.setattr(controller, '_run_one', complete)
    await asyncio.wait_for(controller.start(), 2)
    await asyncio.wait_for(done.wait(), 2)
    assert (await crud.get_request(req['id']))['status'] == 'COMPLETED'
    assert (await crud.get_request(stale))['status'] == 'PENDING'
    assert (await crud.get_request(video))['status'] == 'PROCESSING'
    assert len(phased[1].images) == 2 and not phased[1].videos
    cleanup.assert_not_called()
    scan.assert_not_called()


async def test_acceptance_api_blocks_bypass_endpoints_but_keeps_manual_retry(phased, database, monkeypatch):
    batch, job, old, stale, video = await unknown_fixture(phased, database)
    import agent.main as main
    monkeypatch.setattr(mode, 'ENABLED', True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as api:
        before = await snapshot(database)
        for path in ('/api/flow/generate-image', '/api/flow/generate-video', '/api/requests/batch',
                     f"/api/production/jobs/{job['id']}/run"):
            assert (await api.post(path, json={})).status_code == 423
        assert await snapshot(database) == before
        assert (await api.get('/health')).status_code == 200
        assert (await retry(api, batch, job, False)).status_code == 409
        assert await snapshot(database) == before
        assert (await retry(api, batch, job, True)).status_code == 202
        monkeypatch.setattr(mode, 'ENABLED', False)
        assert (await api.post('/api/requests/batch', json={})).status_code != 423
